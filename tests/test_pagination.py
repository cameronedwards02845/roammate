"""FR-AD-006: infinite scroll on the home feed and browse (app/pagination.py).

Pages are keyset pages on (created_at, id), so the key property is that
following the cursors visits every activity that existed when scrolling
began exactly once, however many are created meanwhile.
"""

import base64
import datetime
import re
from datetime import timedelta

import pytest

from app import db, model
from app.activities import ActivityService
from app.main import BROWSE_PAGE_SIZE, LATEST_ON_HOME
from app.pagination import CursorPaginator, InvalidCursor

from .conftest import complete_profile_form

SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)
BASE = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)


@pytest.fixture
def me(client):
    client.post("/auth/signup2", data=complete_profile_form())
    return db.session.execute(
        db.select(model.User).where(model.User.auth_provider_id == "user_clerk_1")
    ).scalar_one()


@pytest.fixture
def peer(me):
    peer = model.User(
        auth_provider_id="user_clerk_2", email="peer@case.edu",
        first_name="Grace", last_name="Hopper", email_verified=True,
        gender="Woman", school_year="Senior", university_id=me.university_id,
        birthday=datetime.date(2000, 1, 1),
    )
    db.session.add(peer)
    db.session.commit()
    return peer


@pytest.fixture
def make(peer):
    """make(n, start=0, same_time=False): n activities by peer, titled
    "Trip 000".., created one minute apart (or all at once)."""
    def _make(n, start=0, same_time=False):
        made = []
        for i in range(start, start + n):
            errors, activity = ActivityService.create(peer, {
                "title": f"Trip {i:03}", "description": "Out.", "meeting_point": "Thwing",
                "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
                "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
                "max_attendees": 6,
            })
            assert errors == []
            activity.created_at = BASE + (timedelta(0) if same_time else timedelta(minutes=i))
            made.append(activity)
        db.session.commit()
        return made
    return _make


def titles(html):
    """Card titles in a page's paged grid, or in a partial page's cards. The
    home page has other sections of cards above the paged one."""
    if "data-infinite" in html:
        html = html.split("data-infinite", 1)[1].split("</section>", 1)[0]
    return re.findall(r'class="card-link"[^>]*>(Trip \d{3})</a>', html)


def scroll(client, url, before_each_page=None):
    """Every title shown by following the cursors from `url` to the end, as
    the script does: the full page first, then partial=1 pages."""
    page = client.get(url)
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    seen = titles(html)
    link = re.search(r'href="([^"]+)" data-load-more', html)
    next_url = link and link.group(1).replace("&amp;", "&")
    while next_url:
        if before_each_page:
            before_each_page()
        body = client.get(next_url + "&partial=1").get_json()
        seen += titles(body["html"])
        next_url = body["next"]
    return seen


@pytest.mark.parametrize("url, size", [("/browse_activities", BROWSE_PAGE_SIZE)])
def test_scrolling_shows_everything_once_newest_first(client, me, make, url, size):
    make(size * 2 + 3)
    first = client.get(url).get_data(as_text=True)
    assert len(titles(first)) == size
    assert scroll(client, url) == [f"Trip {i:03}" for i in reversed(range(size * 2 + 3))]


@pytest.mark.parametrize("url", ["/browse_activities"])
def test_activities_created_mid_scroll_cause_no_duplicates_or_gaps(client, me, make, url):
    make(60)
    created = iter(range(100, 200))

    def someone_posts():
        make(3, start=next(created))
        make(1, start=next(created))   # created_at 100+ minutes: newer than all

    seen = scroll(client, url, before_each_page=someone_posts)

    assert seen == [f"Trip {i:03}" for i in reversed(range(60))]


def test_equal_created_at_is_ordered_by_id_without_gaps(client, me, make):
    make(BROWSE_PAGE_SIZE * 2 + 5, same_time=True)
    seen = scroll(client, "/browse_activities")
    assert len(seen) == len(set(seen)) == BROWSE_PAGE_SIZE * 2 + 5


def test_the_next_page_keeps_the_filters(client, me, make):
    make(BROWSE_PAGE_SIZE + 1)
    today = datetime.date.today().isoformat()
    html = client.get(f"/browse_activities?start_date={today}&min_year=Junior").get_data(
        as_text=True)
    assert "data-load-more" not in html               # the year filter matches none

    html = client.get(f"/browse_activities?start_date={today}").get_data(as_text=True)
    (href,) = re.findall(r'href="([^"]+)" data-load-more', html)
    assert f"start_date={today}" in href and "cursor=" in href and "partial" not in href
    second = client.get(href.replace("&amp;", "&") + "&partial=1").get_json()
    assert len(titles(second["html"])) == 1


def test_the_last_page_has_no_next(client, me, make):
    make(3)
    html = client.get("/browse_activities").get_data(as_text=True)
    assert "data-load-more" not in html
    body = client.get("/browse_activities?partial=1").get_json()
    assert body["next"] is None and len(titles(body["html"])) == 3


@pytest.mark.parametrize("cursor", [
    "not-a-cursor", "!!!",
    base64.urlsafe_b64encode(b"yesterday|x").decode(),     # well-formed, bad date
])
def test_a_bad_cursor_is_a_400(client, me, cursor):
    assert client.get("/browse_activities", query_string={"cursor": cursor}).status_code == 400


def test_cursors_round_trip():
    row = type("Row", (), {"created_at": BASE, "id": "3f2a"})
    assert CursorPaginator.decode(CursorPaginator.encode(row)) == (BASE, "3f2a")
    with pytest.raises(InvalidCursor):
        CursorPaginator.decode("bm8tc2VwYXJhdG9y")             # "no-separator"


def test_hidden_clashes_can_leave_a_page_short_but_scrolling_continues(client, me, make,
                                                                      monkeypatch):
    from app import main
    make(BROWSE_PAGE_SIZE * 2)
    # Everything on the first page clashes with something.
    first_page = {a.title for a in db.session.execute(
        db.select(model.Activity).order_by(model.Activity.created_at.desc())
        .limit(BROWSE_PAGE_SIZE)).scalars()}
    monkeypatch.setattr(main, "_conflicts_for", lambda activities: {
        a.id: "Something" for a in activities if a.title in first_page})

    seen = scroll(client, "/browse_activities?hide_conflicts=1")

    assert len(seen) == BROWSE_PAGE_SIZE and not set(seen) & first_page


def test_the_home_page_shows_one_row_of_the_newest_and_links_to_browse(client, me, make):
    make(LATEST_ON_HOME + 5)
    html = client.get("/").get_data(as_text=True)

    shown = titles(html.split("one-row", 1)[1].split("</section>", 1)[0])
    assert shown == [f"Trip {i:03}" for i in reversed(range(5, LATEST_ON_HOME + 5))]
    section = html.split("one-row", 1)[1].split("</section>", 1)[0]
    assert "See everything you can join" in section          # after the row
    assert "data-load-more" not in html and "partial" not in html
