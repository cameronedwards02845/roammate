"""EXT-CAL-001 to 003: activity calendars, calendar feeds and clash flags.

The signed-in user is the conftest identity, user_clerk_1 ("me").
"""

import datetime
import json
from datetime import timedelta

import pytest

from app import db, model
from app.activities import ActivityService, MembershipManager
from app.activity_rules import ADMIN, ATTENDEE, EDITOR, RolePolicy
from app.scheduling import CalendarFeed, CalendarService, ConflictChecker

from .conftest import complete_profile_form

# Far enough ahead to be safely in the future whatever time the suite runs.
SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)


def fmt(moment):
    return moment.strftime("%Y-%m-%dT%H:%M")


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
def make_activity(me):
    def _make(admin=None, start=SOON, hours=2, **overrides):
        fields = {
            "title": "Lake trip",
            "description": "A day at the lake.",
            "meeting_point": "Thwing Center",
            "start_at": fmt(start),
            "end_at": fmt(start + timedelta(hours=hours)),
            "max_attendees": 6,
            **overrides,
        }
        errors, activity = ActivityService.create(admin or me, fields)
        assert errors == []
        return activity
    return _make


def join(activity, user, role=ATTENDEE):
    MembershipManager.add(activity, user.id, role)
    db.session.commit()


def add_event(client, activity, title="Packing meetup", start=None, hours=1, **extra):
    start = start or SOON - timedelta(days=2)
    return client.post(f"/activity/{activity.id}/calendar/events", data={
        "title": title, "start_at": fmt(start),
        "end_at": fmt(start + timedelta(hours=hours)), **extra})


# --- EXT-CAL-001 the activity calendar ----------------------------------------

def test_the_admin_adds_a_planning_event(client, me, make_activity):
    activity = make_activity()
    response = add_event(client, activity, notes="Bring a tent")

    assert response.status_code == 302
    assert "#calendar" in response.headers["Location"]
    event = db.session.execute(db.select(model.CalendarEvent)).scalar_one()
    assert (event.title, event.notes, event.created_by) == ("Packing meetup", "Bring a tent", me.id)

    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert 'id="calendar"' in page
    assert "Packing meetup" in page
    assert "Bring a tent" in page


def test_an_attendee_cannot_add_events(client, me, peer, make_activity):
    activity = make_activity(admin=peer)
    join(activity, me)

    add_event(client, activity)

    assert db.session.execute(db.select(model.CalendarEvent)).first() is None
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert "permission" in page
    assert "Add a planning event" not in page        # the form is hidden too


def test_editors_may_schedule_and_attendees_may_not():
    assert RolePolicy.can(ADMIN, "schedule_event")
    assert RolePolicy.can(EDITOR, "schedule_event")
    assert not RolePolicy.can(ATTENDEE, "schedule_event")


@pytest.mark.parametrize("title, start_offset, hours, message", [
    ("", timedelta(days=1), 1, "Give the event a title."),
    ("Meetup", timedelta(days=1), -1, "The event has to end after it starts."),
    ("Meetup", timedelta(days=1), 24 * 15, "at most 14 days"),
    ("Meetup", timedelta(days=-3), 1, "already be over"),
])
def test_planning_events_are_validated(client, make_activity, title, start_offset, hours, message):
    activity = make_activity()
    start = datetime.datetime.now().replace(second=0, microsecond=0) + start_offset
    response = add_event(client, activity, title=title, start=start, hours=hours)

    assert db.session.execute(db.select(model.CalendarEvent)).first() is None
    # What was typed comes back, so the form is not emptied.
    assert "new_start=" in response.headers["Location"]
    page = client.get(response.headers["Location"]).get_data(as_text=True)
    assert message in page


def test_a_cancelled_activitys_calendar_is_read_only(client, me, make_activity):
    activity = make_activity()
    ActivityService.change_status(activity.id, me, "CANCELLED")

    add_event(client, activity)

    assert db.session.execute(db.select(model.CalendarEvent)).first() is None


def test_another_universitys_activity_is_a_404(client, me):
    other_university = db.session.execute(
        db.select(model.University).where(model.University.id != me.university_id).limit(1)
    ).scalar_one()
    outsider = model.User(
        auth_provider_id="outsider", email="out@elsewhere.edu", first_name="O",
        last_name="Utsider", university_id=other_university.id,
        birthday=datetime.date(2000, 1, 1), gender="Man", school_year="Junior")
    db.session.add(outsider)
    db.session.commit()
    errors, activity = ActivityService.create(outsider, {
        "title": "Elsewhere", "description": "x", "meeting_point": "y",
        "start_at": fmt(SOON), "end_at": fmt(SOON + timedelta(hours=1)), "max_attendees": 3})
    assert errors == []

    assert add_event(client, activity).status_code == 404


def test_non_members_do_not_see_the_calendar(client, me, peer, make_activity):
    activity = make_activity(admin=peer)
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert 'id="calendar"' not in page


def test_removing_an_event(client, make_activity):
    activity = make_activity()
    add_event(client, activity)
    event = db.session.execute(db.select(model.CalendarEvent)).scalar_one()

    client.post(f"/activity/{activity.id}/calendar/events/{event.id}/delete")

    assert db.session.execute(db.select(model.CalendarEvent)).first() is None


def test_an_event_of_another_activity_cannot_be_removed_through_this_one(client, make_activity):
    first, second = make_activity(), make_activity(title="Other")
    add_event(client, second)
    event = db.session.execute(db.select(model.CalendarEvent)).scalar_one()

    response = client.post(f"/activity/{first.id}/calendar/events/{event.id}/delete")

    assert response.status_code == 404
    assert db.session.get(model.CalendarEvent, event.id) is not None


def test_the_month_grid_places_the_main_event_and_planning_events(app, me, make_activity):
    start = datetime.datetime(2030, 3, 14, 18, 0)
    activity = make_activity(start=start)
    db.session.add(model.CalendarEvent(
        activity_id=activity.id, title="Overnight", created_by=me.id,
        start_at=datetime.datetime(2030, 3, 9, 22, 0), end_at=datetime.datetime(2030, 3, 10, 2, 0)))
    db.session.add(model.CalendarEvent(
        activity_id=activity.id, title="Till midnight", created_by=me.id,
        start_at=datetime.datetime(2030, 3, 20, 22, 0), end_at=datetime.datetime(2030, 3, 21, 0, 0)))
    db.session.commit()

    view = CalendarService.month(activity, today=datetime.date(2030, 3, 1))

    assert view.label == "March 2030"            # defaults to the activity's month
    assert (view.previous, view.next) == ("2030-02", "2030-04")
    days = {day.date: [item.title for item in day.items] for week in view.weeks for day in week}
    assert days[datetime.date(2030, 3, 14)] == ["Lake trip"]
    assert days[datetime.date(2030, 3, 9)] == ["Overnight"]
    assert days[datetime.date(2030, 3, 10)] == ["Overnight"]
    assert days[datetime.date(2030, 3, 20)] == ["Till midnight"]
    assert days[datetime.date(2030, 3, 21)] == []
    assert view.weeks[0][0].date.weekday() == 6  # Sunday first


def test_the_month_can_be_chosen_and_nonsense_falls_back(app, make_activity):
    activity = make_activity(start=datetime.datetime(2030, 3, 14, 18, 0))
    assert CalendarService.month(activity, "2030-12").label == "December 2030"
    assert CalendarService.month(activity, "2030-12").next == "2031-01"
    assert CalendarService.month(activity, "garbage").label == "March 2030"
    assert CalendarService.month(activity, "2030-13").label == "March 2030"


# --- EXT-CAL-002 the subscription feed ----------------------------------------

def feed_path(url):
    """The path part of an absolute feed URL, for the test client."""
    return "/" + url.split("://", 1)[1].split("/", 1)[1]


def feed_url(app, user):
    # Building an absolute URL needs a request; outside a route there is none.
    with app.test_request_context():
        return CalendarFeed.url(user)


def feed_body(app, user):
    with app.test_request_context():
        return CalendarFeed.for_user(user)


def signed_out(app):
    """Calendar apps fetch the feed with no session."""
    app.config["_SIGNED_IN"]["signed_in"] = False


def test_the_feed_is_off_until_asked_for(app, client, me):
    assert feed_url(app, me) is None
    page = client.get("/settings/calendar").get_data(as_text=True)
    assert "Create my calendar link" in page


def test_a_calendar_app_can_read_the_feed_without_a_session(app, client, me, make_activity):
    activity = make_activity()
    add_event(client, activity, title="Gear check", notes="Bring tents; and stoves")
    client.post("/settings/calendar", data={"action": "enable"})
    url = feed_url(app, me)

    signed_out(app)
    response = client.get(feed_path(url))

    assert response.status_code == 200
    assert response.mimetype == "text/calendar"
    body = response.get_data(as_text=True)
    assert body.startswith("BEGIN:VCALENDAR\r\n")
    assert f"UID:activity-{activity.id}@roammate" in body
    assert "SUMMARY:Lake trip" in body
    assert "SUMMARY:Gear check · Lake trip" in body
    assert "Bring tents\\; and stoves" in body          # escaped per RFC 5545


def test_the_settings_page_offers_subscribe_links(app, client, me):
    client.post("/settings/calendar", data={"action": "enable"})
    page = client.get("/settings/calendar").get_data(as_text=True)

    assert feed_url(app, me) in page
    assert "calendar.google.com/calendar/r?cid=webcal%3A%2F%2F" in page
    assert 'href="webcal://' in page
    # The test client's host is localhost, which Google cannot reach.
    assert "can't reach the link" in page


def test_a_wrong_token_is_a_404(app, client, me):
    client.post("/settings/calendar", data={"action": "enable"})
    signed_out(app)
    assert client.get(f"/calendar/{me.auth_provider_id}/{'0' * 32}.ics").status_code == 404
    assert client.get(f"/calendar/nobody/{'0' * 32}.ics").status_code == 404


def test_a_new_link_revokes_the_old_one(app, client, me):
    client.post("/settings/calendar", data={"action": "enable"})
    old = feed_url(app, me)
    client.post("/settings/calendar", data={"action": "reset"})
    new = feed_url(app, me)

    signed_out(app)
    assert old != new
    assert client.get(feed_path(old)).status_code == 404
    assert client.get(feed_path(new)).status_code == 200


def test_turning_the_feed_off_kills_the_link_for_good(app, client, me):
    client.post("/settings/calendar", data={"action": "enable"})
    old = feed_url(app, me)
    client.post("/settings/calendar", data={"action": "disable"})
    assert feed_url(app, me) is None
    # Turning it back on must not revive the URL that was turned off.
    client.post("/settings/calendar", data={"action": "enable"})

    signed_out(app)
    assert client.get(feed_path(old)).status_code == 404


def test_the_feed_holds_only_live_activities_youre_in(app, client, me, peer, make_activity):
    mine = make_activity(title="Mine")
    cancelled = make_activity(title="Called off")
    ActivityService.change_status(cancelled.id, me, "CANCELLED")
    make_activity(admin=peer, title="Not mine")
    long_ago = make_activity(title="Long ago")
    long_ago.start_at = datetime.datetime.now() - timedelta(days=60, hours=2)
    long_ago.end_at = datetime.datetime.now() - timedelta(days=60)
    db.session.commit()

    body = feed_body(app, me)

    assert "SUMMARY:Mine" in body
    assert "Called off" not in body
    assert "Not mine" not in body
    assert "Long ago" not in body
    assert mine.id in body


def test_times_are_sent_in_utc(app, me, make_activity):
    start = datetime.datetime(2030, 7, 4, 18, 0)               # EDT, UTC-4
    make_activity(start=start)
    assert "DTSTART:20300704T220000Z" in feed_body(app, me)


def test_export_includes_the_calendar_but_not_the_link(app, client, me, make_activity):
    activity = make_activity()
    add_event(client, activity, title="Gear check")
    client.post("/settings/calendar", data={"action": "enable"})

    payload = json.loads(client.get("/auth/export").data)

    assert payload["calendar"]["feed_enabled"] is True
    assert [e["title"] for e in payload["calendar"]["events_created"]] == ["Gear check"]
    assert feed_url(app, me).rsplit("/", 1)[1] not in json.dumps(payload)


# --- EXT-CAL-002 the one-off download -----------------------------------------

# --- planning-event locations -------------------------------------------------

def test_a_planning_event_has_its_own_location(client, me, make_activity):
    activity = make_activity()
    add_event(client, activity, title="Gear check", location="  Kusch House lounge ")

    event = db.session.execute(db.select(model.CalendarEvent)).scalar_one()
    assert event.location == "Kusch House lounge"
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert "Kusch House lounge" in page


def test_an_event_without_a_location_does_not_borrow_the_meeting_point(client, me,
                                                                       make_activity):
    activity = make_activity(start=datetime.datetime(2030, 3, 14, 18, 0))
    add_event(client, activity, title="Gear check",
              start=datetime.datetime(2030, 3, 10, 17, 0))

    assert db.session.execute(db.select(model.CalendarEvent.location)).scalar_one() is None
    body = panel(client, activity, "2030-03").get_data(as_text=True)
    assert 'data-where=""' in body
    ics = client.get(f"/activity/{activity.id}/calendar.ics").get_data(as_text=True)
    assert ics.count("LOCATION:") == 1                    # the main event's only


def test_the_feed_gives_each_event_its_own_location(client, me, make_activity):
    activity = make_activity()
    add_event(client, activity, title="Gear check", location="Kusch House lounge")

    ics = client.get(f"/activity/{activity.id}/calendar.ics").get_data(as_text=True)

    assert "LOCATION:Thwing Center" in ics
    assert "LOCATION:Kusch House lounge" in ics


def test_a_location_is_limited_to_300_characters(client, me, make_activity):
    activity = make_activity()
    response = add_event(client, activity, location="x" * 301)
    assert response.status_code == 302
    assert db.session.execute(db.select(model.CalendarEvent)).first() is None


def test_a_refused_event_keeps_its_location_in_the_form(client, me, make_activity):
    activity = make_activity()
    response = add_event(client, activity, title="", location="Kusch House lounge")
    assert "new_location=Kusch" in response.headers["Location"]
    page = client.get(response.headers["Location"]).get_data(as_text=True)
    assert 'value="Kusch House lounge"' in page


def test_members_download_the_activity_with_its_planning_events(client, me, make_activity):
    activity = make_activity()
    add_event(client, activity, title="Gear check")

    response = client.get(f"/activity/{activity.id}/calendar.ics")

    assert response.mimetype == "text/calendar"
    assert "attachment" in response.headers["Content-Disposition"]
    body = response.get_data(as_text=True)
    assert "SUMMARY:Lake trip" in body and "Gear check" in body


def test_non_members_download_only_the_main_event(client, me, peer, make_activity):
    activity = make_activity(admin=peer)
    db.session.add(model.CalendarEvent(
        activity_id=activity.id, title="Members only", created_by=peer.id,
        start_at=SOON - timedelta(days=1), end_at=SOON - timedelta(days=1, hours=-1)))
    db.session.commit()

    body = client.get(f"/activity/{activity.id}/calendar.ics").get_data(as_text=True)

    assert "SUMMARY:Lake trip" in body
    assert "Members only" not in body


def test_the_activity_page_links_to_both(client, me, make_activity):
    activity = make_activity()
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert f"/activity/{activity.id}/calendar.ics" in page
    assert "/settings/calendar" in page


# --- EXT-CAL-003 clashes with your other plans --------------------------------

def test_browse_flags_an_activity_that_clashes_with_one_youre_in(client, me, peer,
                                                                 make_activity):
    make_activity(title="My trip")                       # I'm the admin, so I'm in it
    make_activity(admin=peer, title="Overlapping hike", start=SOON + timedelta(hours=1))
    make_activity(admin=peer, title="Free day", start=SOON + timedelta(days=3))

    page = client.get("/browse_activities").get_data(as_text=True)

    # One flag, on the clashing card, linking to the activity it clashes with.
    assert page.count('class="conflict-flag"') == 1
    assert "Clashes with My trip" in page
    assert "Overlapping hike" in page and "Free day" in page


def test_browse_can_hide_clashes(client, me, peer, make_activity):
    make_activity(title="My trip")
    make_activity(admin=peer, title="Overlapping hike", start=SOON + timedelta(hours=1))
    make_activity(admin=peer, title="Free day", start=SOON + timedelta(days=3))

    page = client.get("/browse_activities?hide_conflicts=1").get_data(as_text=True)

    assert "Overlapping hike" not in page
    assert "Free day" in page


def test_planning_events_count_as_plans(client, me, peer, make_activity):
    mine = make_activity(title="My trip", start=SOON + timedelta(days=5))
    meetup = SOON - timedelta(days=2)
    add_event(client, mine, title="Gear check", start=meetup, hours=2)
    other = make_activity(admin=peer, title="Evening", start=meetup + timedelta(hours=1))

    (clash,) = ConflictChecker.for_user(me, [other]).values()
    assert clash.label == "“Gear check” (planning event in My trip)"
    assert (clash.kind, clash.activity_title) == ("event", "My trip")


def test_an_activity_never_clashes_with_itself_or_its_own_events(client, me, make_activity):
    activity = make_activity()
    add_event(client, activity, title="Overlap", start=SOON, hours=1)
    assert ConflictChecker.for_user(me, [activity]) == {}


def test_cancelled_activities_and_back_to_back_plans_do_not_clash(app, me, peer,
                                                                  make_activity):
    cancelled = make_activity(title="Called off")
    ActivityService.change_status(cancelled.id, me, "CANCELLED")
    make_activity(title="Morning", start=SOON - timedelta(hours=2), hours=2)
    other = make_activity(admin=peer, title="Evening")       # starts as Morning ends

    assert ConflictChecker.for_user(me, [other]) == {}


def test_the_home_and_activity_pages_flag_clashes(client, me, peer, make_activity):
    make_activity(title="My trip")
    other = make_activity(admin=peer, title="Overlapping hike", start=SOON + timedelta(hours=1))
    join(other, me)

    assert "Clashes with My trip" in client.get("/").get_data(as_text=True)
    assert "Clashes with My trip" in client.get(
        f"/activity/{other.id}").get_data(as_text=True)


# --- the live calendar (js/calendar.js) -----------------------------------------

def panel(client, activity, month):
    return client.get(f"/activity/{activity.id}/calendar/panel?month={month}")


def test_the_panel_can_be_fetched_on_its_own_for_any_month(client, me, make_activity):
    activity = make_activity(start=datetime.datetime(2030, 3, 14, 18, 0))
    response = panel(client, activity, "2030-04")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "<html" not in body                              # a fragment, not a page
    assert "April 2030" in body
    assert 'data-current-month="2030-04"' in body
    assert 'data-month="2030-03"' in body and 'data-month="2030-05"' in body


def test_the_feed_keeps_a_future_event_of_a_long_finished_activity(app, me, make_activity):
    """A planning event added after its activity is over (a reunion) must
    still reach a subscribed calendar; the old activity itself need not."""
    activity = make_activity(title="Study Session")
    long_ago = datetime.datetime.now() - timedelta(days=60)
    activity.start_at, activity.end_at = long_ago, long_ago + timedelta(hours=2)
    db.session.add(model.CalendarEvent(
        activity_id=activity.id, title="Reunion", created_by=me.id,
        start_at=SOON, end_at=SOON + timedelta(hours=1)))
    db.session.commit()

    with app.test_request_context():
        body = CalendarFeed.for_user(me)

    assert "SUMMARY:Reunion · Study Session" in body
    assert f"UID:activity-{activity.id}@roammate" not in body


def test_the_panel_is_for_members_only(client, me, peer, make_activity):
    theirs = make_activity(admin=peer)
    assert panel(client, theirs, "2030-01").status_code == 403


def test_events_carry_what_the_popup_shows(client, me, make_activity):
    activity = make_activity(start=datetime.datetime(2030, 3, 14, 18, 0))
    db.session.add(model.CalendarEvent(
        activity_id=activity.id, title="Gear check", created_by=me.id,
        notes='Bring <b>tents</b> & "stoves"', location="Kusch House lounge",
        start_at=datetime.datetime(2030, 3, 10, 17, 0),
        end_at=datetime.datetime(2030, 3, 10, 18, 30)))
    db.session.commit()

    body = panel(client, activity, "2030-03").get_data(as_text=True)

    assert 'data-title="Gear check"' in body
    assert 'data-when="Sun Mar 10 · 5:00 PM – 6:30 PM"' in body
    # The event's own place; the main event keeps the activity's.
    assert 'data-where="Kusch House lounge"' in body
    assert body.count('data-where="Thwing Center"') == 1
    assert f'data-by="Added by {me.name}"' in body
    # Escaped in the attribute; the script then shows it with textContent.
    assert 'data-notes="Bring &lt;b&gt;tents&lt;/b&gt; &amp; &#34;stoves&#34;"' in body
    assert "<b>tents</b>" not in body


def test_organizers_can_plan_and_remove_attendees_cannot(client, me, peer, make_activity):
    mine = make_activity(start=datetime.datetime(2030, 3, 14, 18, 0))
    theirs = make_activity(admin=peer, start=datetime.datetime(2030, 3, 14, 18, 0))
    join(theirs, me)
    for activity, creator in ((mine, me), (theirs, peer)):
        db.session.add(model.CalendarEvent(
            activity_id=activity.id, title="Meetup", created_by=creator.id,
            start_at=datetime.datetime(2030, 3, 10, 17, 0),
            end_at=datetime.datetime(2030, 3, 10, 18, 0)))
    db.session.commit()

    organizer = panel(client, mine, "2030-03").get_data(as_text=True)
    attendee = panel(client, theirs, "2030-03").get_data(as_text=True)

    assert "calendar-grid plannable" in organizer and "data-remove-url" in organizer
    assert "calendar-grid plannable" not in attendee and "data-remove-url" not in attendee
    assert 'id="calendar-dialog"' in client.get(f"/activity/{mine.id}").get_data(as_text=True)
    assert 'id="calendar-dialog"' not in client.get(f"/activity/{theirs.id}").get_data(as_text=True)


def test_adding_and_removing_answer_json_for_the_script(client, me, make_activity):
    activity = make_activity()
    start = SOON - timedelta(days=2)
    added = client.post(f"/activity/{activity.id}/calendar/events", headers={"Accept": "application/json"},
                        data={"title": "Gear check", "start_at": fmt(start),
                              "end_at": fmt(start + timedelta(hours=1))})
    assert added.status_code == 201
    assert added.get_json() == {"month": start.strftime("%Y-%m")}

    refused = client.post(f"/activity/{activity.id}/calendar/events", headers={"Accept": "application/json"},
                          data={"title": "", "start_at": fmt(start), "end_at": fmt(start)})
    assert refused.status_code == 400
    assert "Give the event a title." in refused.get_json()["errors"]

    event = db.session.execute(db.select(model.CalendarEvent)).scalar_one()
    removed = client.post(f"/activity/{activity.id}/calendar/events/{event.id}/delete",
                          headers={"Accept": "application/json"})
    assert removed.get_json() == {"ok": True}
    assert db.session.execute(db.select(model.CalendarEvent)).first() is None


def test_the_page_loads_the_calendar_script(client, me, make_activity):
    activity = make_activity()
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert "js/calendar.js" in page
    assert 'id="calendar-popover"' in page
    assert f'data-panel-url="/activity/{activity.id}/calendar/panel"' in page


def test_the_clash_flag_links_to_and_explains_what_it_clashes_with(client, me, peer,
                                                                  make_activity):
    mine = make_activity(title="My trip", start=SOON + timedelta(days=5))
    meetup = SOON + timedelta(days=1)
    add_event(client, mine, title="Gear check", start=meetup, hours=2)
    make_activity(admin=peer, title="Overlapping hike", start=meetup)

    page = client.get("/browse_activities").get_data(as_text=True)

    flag = page[page.index('class="conflict-flag"'):]
    flag = flag[:flag.index("</a>")]
    assert f'href="/activity/{mine.id}#calendar"' in page
    assert "Clashes with “Gear check” (planning event in My trip)" in flag
    assert "A planning event in <em>My trip</em>" in flag
    assert meetup.strftime("%a %b %d") in flag
    # The card is still one link to its own activity, beside the flag's.
    assert 'class="card-link"' in page
