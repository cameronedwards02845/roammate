"""FR-PROF-005: follow requests on private accounts.

A follow on a private account is PENDING until its owner accepts it
(ACCEPTED) or declines it (the row is deleted); the requester can cancel it
meanwhile. Only the owner can decide, and only a request still pending.
"""

import datetime

import pytest

from app import db, model

from .conftest import complete_profile_form


def _user(email, first_name, university_id, **kwargs):
    user = model.User(
        auth_provider_id="user_clerk_" + email, email=email, first_name=first_name,
        last_name="Hopper", email_verified=True, gender="Woman", school_year="Senior",
        university_id=university_id, birthday=datetime.date(2000, 1, 1), **kwargs)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def me(client):
    client.post("/auth/signup2", data=complete_profile_form())
    return db.session.execute(
        db.select(model.User).where(model.User.email == "student@case.edu")).scalar_one()


@pytest.fixture
def private(me):
    return _user("private@case.edu", "Hedy", me.university_id, account_public=False)


@pytest.fixture
def requester(me):
    return _user("req@case.edu", "Alan", me.university_id)


def follow(follower, followee, status=model.FOLLOW_PENDING):
    db.session.add(model.Follow(follower_id=follower.id, followee_id=followee.id,
                                status=status))
    db.session.commit()


def row(follower, followee):
    db.session.expire_all()
    return db.session.get(model.Follow, (follower.id, followee.id))


# --- the requester's side ------------------------------------------------------

def test_following_a_private_account_shows_the_request_as_pending(client, me, private):
    client.post(f"/follow/{private.id}")
    assert row(me, private).status == model.FOLLOW_PENDING

    page = client.get(f"/profile/{private.id}").get_data(as_text=True)
    assert "Cancel request" in page and "Requested." in page
    assert "Unfollow" not in page


def test_the_requester_can_cancel_a_pending_follow(client, me, private):
    client.post(f"/follow/{private.id}")
    response = client.post(f"/unfollow/{private.id}")
    assert response.status_code == 302
    assert row(me, private) is None
    assert "Follow" in client.get(f"/profile/{private.id}").get_data(as_text=True)


# --- the owner's side ------------------------------------------------------------

def test_the_owner_sees_incoming_requests_on_their_own_profile(client, me, requester):
    follow(requester, me)
    page = client.get(f"/profile/{me.id}").get_data(as_text=True)
    assert "Follow requests" in page and "Alan Hopper" in page
    assert f"/follow-requests/{requester.id}/accept" in page
    assert f"/follow-requests/{requester.id}/decline" in page


def test_accepted_follows_are_not_listed_as_requests(client, me, requester):
    follow(requester, me, status=model.FOLLOW_ACCEPTED)
    assert "Follow requests" not in client.get(f"/profile/{me.id}").get_data(as_text=True)


def test_requests_are_not_shown_to_anyone_else(client, me, private, requester):
    follow(requester, private)
    assert "Follow requests" not in client.get(f"/profile/{private.id}").get_data(as_text=True)


def test_accepting_makes_the_follow_accepted_and_counted(client, me, requester):
    follow(requester, me)

    response = client.post(f"/follow-requests/{requester.id}/accept")

    assert response.status_code == 302
    assert row(requester, me).status == model.FOLLOW_ACCEPTED
    page = client.get(f"/profile/{me.id}").get_data(as_text=True)
    assert "Follow requests" not in page
    assert "<strong>1</strong> Followers" in page
    names = [u["name"] for u in client.get(f"/profile/{me.id}/followers").get_json()["users"]]
    assert names == ["Alan Hopper"]


def test_declining_deletes_the_follow(client, me, requester):
    follow(requester, me)

    response = client.post(f"/follow-requests/{requester.id}/decline")

    assert response.status_code == 302
    assert row(requester, me) is None
    assert "<strong>0</strong> Followers" in client.get(f"/profile/{me.id}").get_data(as_text=True)


# --- who may decide -------------------------------------------------------------

@pytest.mark.parametrize("action", ["accept", "decline"])
def test_only_the_followee_can_decide(client, me, private, requester, action):
    # requester -> private is pending; I am neither of them.
    follow(requester, private)
    assert client.post(f"/follow-requests/{requester.id}/{action}").status_code == 404
    assert row(requester, private).status == model.FOLLOW_PENDING


@pytest.mark.parametrize("action", ["accept", "decline"])
def test_an_accepted_follow_cannot_be_decided_again(client, me, requester, action):
    follow(requester, me, status=model.FOLLOW_ACCEPTED)
    assert client.post(f"/follow-requests/{requester.id}/{action}").status_code == 404
    assert row(requester, me).status == model.FOLLOW_ACCEPTED


@pytest.mark.parametrize("action", ["accept", "decline"])
def test_deciding_a_request_that_does_not_exist_is_a_404(client, me, requester, action):
    assert client.post(f"/follow-requests/{requester.id}/{action}").status_code == 404


def test_deciding_needs_a_post(client, me, requester):
    follow(requester, me)
    assert client.get(f"/follow-requests/{requester.id}/accept").status_code == 405
    assert row(requester, me).status == model.FOLLOW_PENDING
