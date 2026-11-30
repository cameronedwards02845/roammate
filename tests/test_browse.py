"""FR-AD-002 browse: only what the viewer could join, and a school-year filter.

The SQL that browse filters with (participation.joinable_by) restates
EligibilityChecker's rules, so the main test here builds a grid of activities
and viewers and checks the two agree on every pair.
"""

import datetime
import itertools
from datetime import timedelta

import pytest

from app import db, model
from app.activities import ActivityService, MembershipManager
from app.activity_rules import ATTENDEE
from app.participation import _eligibility, joinable_by

from .conftest import complete_profile_form

SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)


@pytest.fixture
def me(client):
    client.post("/auth/signup2", data=complete_profile_form())   # 22, Junior, Woman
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
def make_activity(peer):
    def _make(title="Lake trip", **overrides):
        fields = {
            "title": title, "description": "A day at the lake.",
            "meeting_point": "Thwing Center",
            "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
            "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
            "max_attendees": 6, **overrides,
        }
        errors, activity = ActivityService.create(peer, fields)
        assert errors == [], errors
        return activity
    return _make


def _ago(days=0, hours=0):
    """A wall-clock time that long before now, as activities store times."""
    return datetime.datetime.now() - timedelta(days=days, hours=hours)


def browsed(client, **params):
    page = client.get("/browse_activities", query_string=params)
    assert page.status_code == 200
    return page.get_data(as_text=True)


# --- the filter agrees with EligibilityChecker ---------------------------------

AGES = [(None, None), (18, None), (None, 20), (21, 23), (30, 40)]
YEARS = [(None, None), ("Senior", None), (None, "Sophomore"), ("Junior", "Junior"),
         ("First year", "Graduate")]
GENDERS = [None, "Woman", "Man,Non-binary", "Prefer not to say,Woman"]

VIEWERS = {
    "junior woman, 22": {},
    "graduate man, 35": {"school_year": "Graduate", "gender": "Man",
                         "birthday": datetime.date.today().replace(year=1990)},
    "first-year, 18, no gender": {"school_year": "First year", "gender": None,
                                  "birthday": datetime.date.today().replace(
                                      year=datetime.date.today().year - 18)},
    "no school year or birthday": {"school_year": None, "birthday": None},
}


@pytest.mark.parametrize("viewer", VIEWERS, ids=list(VIEWERS))
def test_browse_matches_the_eligibility_checker(me, make_activity, viewer):
    activities = []
    for (min_age, max_age), (min_year, max_year), genders in itertools.product(
            AGES, YEARS, GENDERS):
        activities.append(make_activity(
            min_age=min_age, max_age=max_age, min_year=min_year, max_year=max_year,
            allowed_genders=genders))

    # Status, capacity and membership, each on an otherwise open activity.
    make_activity(title="closed").status = model.STATUS_CLOSED
    make_activity(title="approval").status = model.STATUS_APPROVAL_REQUIRED
    make_activity(title="full", max_attendees=1)
    member_of = make_activity(title="already in")
    MembershipManager.add(member_of, me.id, ATTENDEE)
    ended = make_activity(title="ended")
    ended.start_at, ended.end_at = _ago(days=2), _ago(days=2, hours=-2)
    underway = make_activity(title="under way")
    underway.start_at, underway.end_at = _ago(hours=1), _ago(hours=-1)
    db.session.commit()

    for column, value in VIEWERS[viewer].items():
        setattr(me, column, value)
    db.session.commit()

    everything = db.session.execute(db.select(model.Activity)).scalars().all()
    expected = {a.id for a in everything if not _eligibility(a, me)}
    found = set(db.session.execute(
        db.select(model.Activity.id).where(*joinable_by(me))).scalars())

    assert found == expected
    assert 0 < len(expected) < len(everything)            # the grid discriminates


# --- what the page shows ---------------------------------------------------------

def test_activities_the_viewer_cannot_join_are_not_listed(client, me, make_activity):
    make_activity(title="Open to all")
    make_activity(title="Seniors only", min_year="Senior")
    make_activity(title="Men only", allowed_genders="Man")
    make_activity(title="Over 30s", min_age=30)

    page = browsed(client)

    assert "Open to all" in page
    for hidden in ("Seniors only", "Men only", "Over 30s"):
        assert hidden not in page


def test_a_viewer_does_not_browse_activities_they_are_already_in(client, me, make_activity):
    mine = make_activity(title="Already going")
    MembershipManager.add(mine, me.id, ATTENDEE)
    db.session.commit()
    assert "Already going" not in browsed(client)


def test_the_school_year_filter(client, me, make_activity):
    make_activity(title="Everyone")
    make_activity(title="Juniors", min_year="Junior", max_year="Junior")
    make_activity(title="Juniors up", min_year="Junior")
    make_activity(title="Up to juniors", max_year="Junior")
    make_activity(title="Sophomore to senior", min_year="Sophomore", max_year="Senior")

    def titles(**params):
        page = browsed(client, **params)
        return {t for t in ("Everyone", "Juniors", "Juniors up", "Up to juniors",
                            "Sophomore to senior") if f">{t}</a></h4>" in page}

    assert titles() == {"Everyone", "Juniors", "Juniors up", "Up to juniors",
                        "Sophomore to senior"}
    assert titles(min_year="Junior", max_year="Junior") == {"Juniors"}
    assert titles(min_year="Junior") == {"Juniors", "Juniors up"}
    assert titles(max_year="Senior") == {"Juniors", "Up to juniors", "Sophomore to senior"}
    assert titles(min_year="Sophomore", max_year="Senior") == {"Juniors", "Sophomore to senior"}
    # The full range, or nonsense, filters nothing.
    assert len(titles(min_year="First year", max_year="Graduate")) == 5
    assert len(titles(min_year="Fifth year")) == 5


def test_the_year_selects_keep_their_value(client, me):
    page = browsed(client, min_year="Junior")
    assert '<option value="Junior" selected>' in page


# --- ended activities ---------------------------------------------------------------

def test_an_ended_activity_is_not_listed_but_one_under_way_is(client, me, make_activity):
    ended = make_activity(title="Last weekend hike")
    ended.start_at, ended.end_at = _ago(days=7), _ago(days=7, hours=-3)
    underway = make_activity(title="Pickup game right now")
    underway.start_at, underway.end_at = _ago(hours=1), _ago(hours=-2)
    make_activity(title="Next week trip")
    db.session.commit()

    for page in (browsed(client), client.get("/").get_data(as_text=True)):
        assert "Last weekend hike" not in page
        assert "Pickup game right now" in page and "Next week trip" in page


def test_an_ended_activity_cannot_be_joined(client, me, make_activity):
    ended = make_activity(title="Over")
    ended.start_at, ended.end_at = _ago(days=1), _ago(days=1, hours=-2)
    db.session.commit()

    client.post(f"/activity/{ended.id}/join")

    assert db.session.get(model.ActivityMembership, (ended.id, me.id)) is None
    assert "This activity has already ended." in client.get(
        f"/activity/{ended.id}").get_data(as_text=True)


def test_the_ended_rule_itself():
    from app.activity_rules import OPEN, EligibilityChecker
    now = datetime.datetime(2030, 1, 1, 12, 0)
    assert "This activity has already ended." in EligibilityChecker.check(
        OPEN, ends_at=now, now=now)
    assert EligibilityChecker.check(OPEN, ends_at=now + timedelta(minutes=1), now=now) == []
    assert EligibilityChecker.check(OPEN) == []            # no times given: no opinion
