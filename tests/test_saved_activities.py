"""FR-AD-005: saving activities for later.

The signed-in user is the conftest identity, user_clerk_1 ("me").
"""

import datetime
from datetime import timedelta

import pytest

from app import db, model
from app.activities import ActivityService, MembershipManager
from app.activity_rules import ATTENDEE
from app.saved import SavedActivityService

from .conftest import complete_profile_form

SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)


@pytest.fixture
def me(client):
    client.post("/auth/signup2", data=complete_profile_form())
    return db.session.execute(
        db.select(model.User).where(model.User.auth_provider_id == "user_clerk_1")
    ).scalar_one()


def make_user(n, university_id):
    user = model.User(
        auth_provider_id=f"user_clerk_{n}", email=f"peer{n}@case.edu",
        first_name="Grace", last_name="Hopper", email_verified=True,
        gender="Woman", school_year="Senior", university_id=university_id,
        birthday=datetime.date(2000, 1, 1),
    )
    db.session.add(user)
    db.session.commit()
    return user


def make_activity(creator, title="Lake trip"):
    errors, activity = ActivityService.create(creator, {
        "title": title, "description": "A day at the lake.",
        "meeting_point": "Thwing Center",
        "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
        "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
        "max_attendees": 6,
    })
    assert errors == [], errors
    return activity


@pytest.fixture
def peer(me):
    return make_user(2, me.university_id)


@pytest.fixture
def activity(peer):
    return make_activity(peer)


@pytest.fixture
def elsewhere(me):
    """An activity at another university."""
    other = db.session.execute(
        db.select(model.University).where(model.University.id != me.university_id).limit(1)
    ).scalar_one()
    return make_activity(make_user(3, other.id), "Elsewhere trip")


def saved_count():
    return db.session.execute(
        db.select(db.func.count()).select_from(model.SavedActivity)).scalar()


def test_saving_puts_it_on_the_dashboard(client, activity):
    heading = "<h3>Saved for later</h3>"
    assert heading not in client.get("/").get_data(as_text=True)
    assert client.post(f"/activity/{activity.id}/save").status_code == 302
    assert heading in client.get("/").get_data(as_text=True)


def test_saving_twice_keeps_one_row(client, activity):
    client.post(f"/activity/{activity.id}/save")
    assert client.post(f"/activity/{activity.id}/save").status_code == 302
    assert saved_count() == 1


def test_delete_unsaves_and_is_idempotent(client, activity):
    client.post(f"/activity/{activity.id}/save")
    assert client.delete(f"/activity/{activity.id}/save").status_code == 204
    assert saved_count() == 0
    assert client.delete(f"/activity/{activity.id}/save").status_code == 204


def test_the_button_flips_and_its_form_unsaves(client, activity):
    page = f"/activity/{activity.id}"
    assert f'action="{page}/save"' in client.get(page).get_data(as_text=True)
    client.post(f"{page}/save")
    assert f'action="{page}/unsave"' in client.get(page).get_data(as_text=True)
    client.post(f"{page}/unsave")
    assert saved_count() == 0


def test_members_are_not_offered_save(client, me):
    mine = make_activity(me)
    body = client.get(f"/activity/{mine.id}").get_data(as_text=True)
    assert f"/activity/{mine.id}/save" not in body


def test_another_universitys_activity_is_a_404(client, elsewhere):
    assert client.post(f"/activity/{elsewhere.id}/save").status_code == 404
    assert client.delete(f"/activity/{elsewhere.id}/save").status_code == 404
    assert client.post(f"/activity/{elsewhere.id}/unsave").status_code == 404
    assert client.post("/activity/no-such-id/save").status_code == 404
    assert saved_count() == 0


def test_the_list_is_scoped_even_if_a_row_exists(me, elsewhere):
    """FR-PROF-009 holds on read, not only because save() refused."""
    db.session.add(model.SavedActivity(user_id=me.id, activity_id=elsewhere.id))
    db.session.commit()
    assert SavedActivityService.for_user(me) == []


def test_saves_belong_to_one_user(client, me, activity):
    third = make_user(4, me.university_id)
    SavedActivityService.save(activity.id, third)
    assert SavedActivityService.for_user(me) == []
    client.delete(f"/activity/{activity.id}/save")
    assert SavedActivityService.for_user(third) == [activity]


def test_the_list_hides_ended_cancelled_and_joined(me, peer):
    ended, cancelled, joined, live = (
        make_activity(peer, title) for title in ("Ended", "Cancelled", "Joined", "Live"))
    for a in (ended, cancelled, joined, live):
        assert SavedActivityService.save(a.id, me)[0] == []

    ended.start_at = SOON - timedelta(days=30)
    ended.end_at = SOON - timedelta(days=29)
    cancelled.status = model.STATUS_CANCELLED
    MembershipManager.add(joined, me.id, ATTENDEE)
    db.session.commit()
    assert SavedActivityService.for_user(me) == [live]

    # Leaving brings a saved activity back.
    MembershipManager.remove(joined, me.id)
    db.session.commit()
    assert {a.title for a in SavedActivityService.for_user(me)} == {"Joined", "Live"}


def test_the_data_export_lists_saves(client, activity):
    client.post(f"/activity/{activity.id}/save")
    body = client.get("/auth/export").get_json()
    assert [s["activity_id"] for s in body["saved_activities"]] == [activity.id]
