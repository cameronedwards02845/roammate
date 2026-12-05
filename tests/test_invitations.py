"""FR-PE-011: invitations by email and by shareable link.

The signed-in user is the conftest identity, user_clerk_1 ("me", email
student@case.edu). Organizers are other users acting through the service.
"""

import datetime
from datetime import timedelta

import pytest
from flask import current_app

from app import db, model
from app.activities import ActivityService, MembershipManager
from app.activity_rules import ATTENDEE, EDITOR
from app.events import EventBus
from app.invitations import InvitationService, token_for
from app.mailer import Mailer
from app.notifications import NotificationService

from .conftest import complete_profile_form

SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(Mailer, "send", staticmethod(
        lambda to, subject, body: sent.append((to, subject, body)) or True))
    return sent


@pytest.fixture
def me(client):
    client.post("/auth/signup2", data=complete_profile_form())
    return db.session.execute(
        db.select(model.User).where(model.User.auth_provider_id == "user_clerk_1")
    ).scalar_one()


@pytest.fixture
def make_user(me):
    counter = {"n": 1}

    def _make(first="Grace", last="Hopper", university_id=None, **fields):
        counter["n"] += 1
        user = model.User(
            auth_provider_id=f"user_clerk_{counter['n']}",
            email=f"user{counter['n']}@case.edu", first_name=first, last_name=last,
            email_verified=True, gender="Woman", school_year="Senior",
            university_id=university_id or me.university_id,
            birthday=datetime.date(2000, 1, 1), **fields)
        db.session.add(user)
        db.session.commit()
        return user
    return _make


@pytest.fixture
def organizer(make_user):
    return make_user()


@pytest.fixture
def make_activity(organizer):
    def _make(approval=False, seats=6, **fields):
        errors, activity = ActivityService.create(organizer, {
            "title": "Lake trip", "description": "A day at the lake.",
            "meeting_point": "Thwing Center", "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
            "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
            "max_attendees": seats, **fields})
        assert errors == []
        if approval:
            assert ActivityService.change_status(activity.id, organizer, "APPROVAL_REQUIRED")[0] == []
        EventBus.dispatch_published()
        return activity
    return _make


def deliver():
    """What the end of a request does. Inside a request context, because the
    invite email needs an absolute link and there is none without one."""
    with current_app.test_request_context():
        EventBus.dispatch_published()


def invite(activity, organizer, emails="student@case.edu"):
    errors, invited = InvitationService.invite_emails(activity.id, organizer, emails)
    assert errors == [], errors
    deliver()
    return db.session.execute(
        db.select(model.Invitation).where(model.Invitation.email == invited[0],
                                          model.Invitation.revoked_at.is_(None))
    ).scalar_one()


def link(activity, organizer, max_uses=None):
    errors, invitation = InvitationService.set_link(activity.id, organizer, "create", max_uses)
    assert errors == [], errors
    return invitation


def member(activity, user):
    return db.session.get(model.ActivityMembership, (activity.id, user.id)) is not None


# --- invite by email ----------------------------------------------------------------

def test_an_email_invite_sends_a_link_and_lets_that_person_join(client, me, organizer,
                                                                make_activity, outbox):
    activity = make_activity()
    invitation = invite(activity, organizer)

    (to, subject, body), = outbox
    assert to == "student@case.edu"
    assert subject == "Grace Hopper invited you to Lake trip"
    token = token_for(invitation)
    assert f"/invite/{token}" in body

    page = client.get(f"/invite/{token}").get_data(as_text=True)
    assert "Grace Hopper invited you to" in page and "Join activity" in page
    assert not member(activity, me)                         # opening it joins nobody

    response = client.post(f"/invite/{token}/accept")
    assert response.headers["Location"].endswith(f"/activity/{activity.id}")
    assert member(activity, me)


def test_an_invite_skips_approval(client, me, organizer, make_activity):
    activity = make_activity(approval=True)
    client.post(f"/activity/{activity.id}/request_join")     # a pending request...
    invitation = invite(activity, organizer)

    client.post(f"/invite/{token_for(invitation)}/accept")

    assert member(activity, me)
    request = db.session.execute(db.select(model.JoinRequest)).scalar_one()
    assert request.status == model.REQUEST_APPROVED          # ...answered by the invite


def test_but_not_the_other_join_rules(client, me, organizer, make_activity):
    activity = make_activity(allowed_genders="Man")
    invitation = invite(activity, organizer)

    client.post(f"/invite/{token_for(invitation)}/accept")

    assert not member(activity, me)
    assert invitation.used_at is None                         # refused, so not spent


def test_a_full_activity_puts_the_invitee_on_the_waitlist(client, me, organizer, make_user,
                                                          make_activity):
    activity = make_activity(seats=2)
    MembershipManager.add(activity, make_user("Alan", "Turing").id, ATTENDEE)
    db.session.commit()
    invitation = invite(activity, organizer)

    page = client.get(f"/invite/{token_for(invitation)}").get_data(as_text=True)
    assert "Join the waitlist" in page
    client.post(f"/invite/{token_for(invitation)}/accept")

    assert not member(activity, me)
    assert [e.user_id for e in activity.waitlist] == [me.id]


def test_an_email_invite_works_once_and_only_for_its_address(client, me, organizer,
                                                             make_activity):
    activity = make_activity()
    mine = invite(activity, organizer)
    someone_elses = invite(activity, organizer, "other@case.edu")

    page = client.get(f"/invite/{token_for(someone_elses)}").get_data(as_text=True)
    assert "This invite was sent to other@case.edu" in page

    client.post(f"/invite/{token_for(mine)}/accept")
    client.post(f"/activity/{activity.id}/leave")
    client.post(f"/invite/{token_for(mine)}/accept")
    assert not member(activity, me)
    assert "already been used" in client.get(
        f"/invite/{token_for(mine)}").get_data(as_text=True)


def test_reinviting_replaces_the_earlier_invite(client, me, organizer, make_activity):
    activity = make_activity()
    first = invite(activity, organizer)
    second = invite(activity, organizer)

    assert first.revoked_at is not None
    assert "valid any more" in client.get(
        f"/invite/{token_for(first)}").get_data(as_text=True)
    assert "Join activity" in client.get(f"/invite/{token_for(second)}").get_data(as_text=True)


def test_an_account_here_also_gets_an_in_app_notification(client, me, organizer,
                                                          make_activity):
    activity = make_activity()
    invitation = invite(activity, organizer)

    (notification,) = NotificationService.recent(me)
    assert notification.type == "invited"
    page = client.get("/notifications").get_data(as_text=True)
    assert "Grace Hopper invited you to Lake trip" in page
    assert f"/invite/{token_for(invitation)}" in page


@pytest.mark.parametrize("emails, message", [
    ("", "Enter at least one email address."),
    ("not-an-email", "Not an email address: not-an-email"),
    (", ".join(f"p{i}@case.edu" for i in range(11)), "at most 10"),
])
def test_bad_email_lists_are_refused(me, organizer, make_activity, emails, message):
    activity = make_activity()
    errors, _ = InvitationService.invite_emails(activity.id, organizer, emails)
    assert any(message in error for error in errors)


def test_several_addresses_at_once_and_members_are_skipped(me, organizer, make_activity,
                                                           outbox):
    activity = make_activity()
    errors, invited = InvitationService.invite_emails(
        activity.id, organizer, f"a@case.edu,\nB@case.edu  a@case.edu {organizer.email}")
    deliver()

    assert errors == []
    assert invited == ["a@case.edu", "b@case.edu"]           # lower-cased, deduplicated
    assert sorted(to for to, _, _ in outbox) == ["a@case.edu", "b@case.edu"]


def test_only_organizers_can_invite(client, me, organizer, make_activity):
    activity = make_activity()
    MembershipManager.add(activity, me.id, ATTENDEE)
    db.session.commit()

    client.post(f"/activity/{activity.id}/invites", data={"emails": "x@case.edu"})

    assert db.session.execute(db.select(model.Invitation)).first() is None
    assert 'id="invite"' not in client.get(f"/activity/{activity.id}").get_data(as_text=True)


def test_editors_can_invite_from_the_activity_page(client, me, organizer, make_activity,
                                                   outbox):
    activity = make_activity()
    MembershipManager.add(activity, me.id, EDITOR)
    db.session.commit()

    assert 'id="invite"' in client.get(f"/activity/{activity.id}").get_data(as_text=True)
    response = client.post(f"/activity/{activity.id}/invites", data={"emails": "x@case.edu"},
                           follow_redirects=True)

    assert "Invite sent to x@case.edu" in response.get_data(as_text=True)
    assert outbox[0][0] == "x@case.edu"


def test_an_organizer_can_cancel_a_pending_invite(client, me, organizer, make_activity):
    activity = make_activity()
    MembershipManager.add(activity, me.id, EDITOR)
    db.session.commit()
    client.post(f"/activity/{activity.id}/invites", data={"emails": "x@case.edu"})
    pending = db.session.execute(db.select(model.Invitation)).scalar_one()
    assert "x@case.edu" in client.get(f"/activity/{activity.id}").get_data(as_text=True)

    client.post(f"/activity/{activity.id}/invites/{pending.id}/revoke")

    assert pending.revoked_at is not None
    assert "x@case.edu" not in client.get(f"/activity/{activity.id}").get_data(as_text=True)


def test_sending_invites_is_rate_limited(client, me, organizer, make_activity):
    activity = make_activity()
    MembershipManager.add(activity, me.id, EDITOR)
    db.session.commit()
    for i in range(20):
        client.post(f"/activity/{activity.id}/invites", data={"emails": f"p{i}@case.edu"})

    response = client.post(f"/activity/{activity.id}/invites", data={"emails": "late@case.edu"},
                           follow_redirects=True)

    assert "sent a lot of invites" in response.get_data(as_text=True)
    assert db.session.execute(
        db.select(model.Invitation).where(model.Invitation.email == "late@case.edu")).first() is None


# --- the shareable link -------------------------------------------------------------

def test_a_shareable_link_lets_several_people_join(client, me, organizer, make_user,
                                                   make_activity):
    activity = make_activity(approval=True)
    invitation = link(activity, organizer)
    other = make_user("Alan", "Turing")

    client.post(f"/invite/{token_for(invitation)}/accept")
    errors, _ = InvitationService.accept(token_for(invitation), other)

    assert errors == []
    assert member(activity, me) and member(activity, other)
    assert invitation.use_count == 2


def test_the_link_is_shown_again_to_organizers(client, me, organizer, make_activity):
    activity = make_activity()
    MembershipManager.add(activity, me.id, EDITOR)
    db.session.commit()

    client.post(f"/activity/{activity.id}/invite_link", data={"action": "create"})
    live = InvitationService.live_link(activity)
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)

    assert f"/invite/{token_for(live)}" in page
    assert live.token_hash not in page                     # the stored hash never leaks


def test_a_new_link_or_turning_it_off_kills_the_old_one(app, client, me, organizer,
                                                        make_activity):
    activity = make_activity()
    old = link(activity, organizer)
    new = link(activity, organizer)

    assert old.revoked_at is not None and InvitationService.live_link(activity) == new
    assert "valid any more" in client.get(
        f"/invite/{token_for(old)}").get_data(as_text=True)

    InvitationService.set_link(activity.id, organizer, "disable")
    assert InvitationService.live_link(activity) is None
    client.post(f"/invite/{token_for(new)}/accept")
    assert not member(activity, me)


def test_a_use_limit_is_enforced(client, me, organizer, make_user, make_activity):
    activity = make_activity()
    invitation = link(activity, organizer, max_uses=1)
    InvitationService.accept(token_for(invitation), make_user("Alan", "Turing"))

    client.post(f"/invite/{token_for(invitation)}/accept")

    assert not member(activity, me)
    assert "as many times as it allows" in client.get(
        f"/invite/{token_for(invitation)}").get_data(as_text=True)


def test_an_expired_link_is_refused(client, me, organizer, make_activity):
    activity = make_activity()
    invitation = link(activity, organizer)
    invitation.expires_at = model.utcnow() - timedelta(minutes=1)
    db.session.commit()

    assert "expired" in client.get(f"/invite/{token_for(invitation)}").get_data(as_text=True)


def test_another_universitys_invite_looks_like_a_dead_link(client, me, make_user):
    elsewhere = db.session.execute(
        db.select(model.University).where(model.University.id != me.university_id).limit(1)
    ).scalar_one()
    outsider = make_user("O", "Utsider", university_id=elsewhere.id)
    errors, activity = ActivityService.create(outsider, {
        "title": "Elsewhere", "description": "x", "meeting_point": "y",
        "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
        "end_at": (SOON + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"), "max_attendees": 3})
    invitation = link(activity, outsider)

    page = client.get(f"/invite/{token_for(invitation)}").get_data(as_text=True)

    assert "valid any more" in page
    assert "Elsewhere" not in page                         # does not confirm it exists


def test_a_made_up_token_is_a_dead_link(client, me):
    assert "valid any more" in client.get("/invite/nonsense").get_data(as_text=True)


def test_already_being_in_says_so(client, me, organizer, make_activity):
    activity = make_activity()
    invitation = link(activity, organizer)
    client.post(f"/invite/{token_for(invitation)}/accept")

    page = client.get(f"/invite/{token_for(invitation)}").get_data(as_text=True)
    assert "You're already in this activity." in page
    errors, _ = InvitationService.accept(token_for(invitation), me)
    assert errors == ["You're already in this activity."]


def test_a_cancelled_activity_takes_no_invites(me, organizer, make_activity):
    activity = make_activity()
    ActivityService.change_status(activity.id, organizer, "CANCELLED")
    errors, _ = InvitationService.set_link(activity.id, organizer, "create")
    assert errors == ["This activity is over, so nobody new can be invited."]


# --- signed out -----------------------------------------------------------------------

def test_a_signed_out_visitor_is_sent_to_sign_up_and_brought_back(app, client, me, organizer,
                                                                  make_activity):
    activity = make_activity()
    token = token_for(link(activity, organizer))
    app.config["_SIGNED_IN"]["signed_in"] = False

    response = client.get(f"/invite/{token}")

    assert response.headers["Location"].endswith("/auth/signup")
    with client.session_transaction() as session:
        assert session["pending_invite"] == token

    app.config["_SIGNED_IN"]["signed_in"] = True             # they sign up or in...
    response = client.get("/")                               # ...and land on home
    assert response.headers["Location"].endswith(f"/invite/{token}")
    assert "Join activity" in client.get(f"/invite/{token}").get_data(as_text=True)


def test_accepting_needs_a_session(app, client, me, organizer, make_activity):
    activity = make_activity()
    token = token_for(link(activity, organizer))
    app.config["_SIGNED_IN"]["signed_in"] = False

    client.post(f"/invite/{token}/accept")

    assert not member(activity, me)


# --- invite by account ---------------------------------------------------------------

def my_activity(me, **fields):
    """An activity I organize, so the signed-in client can search and invite."""
    errors, activity = ActivityService.create(me, {
        "title": "Kayak day", "description": "Out on the lake.",
        "meeting_point": "Thwing Center", "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
        "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
        "max_attendees": 6, **fields})
    assert errors == []
    EventBus.dispatch_published()
    return activity


def invite_account(activity, organizer, person):
    errors, invitation = InvitationService.invite_account(activity.id, organizer, person.id)
    assert errors == [], errors
    deliver()
    return invitation


def people(client, activity, q):
    response = client.get(f"/activity/{activity.id}/invites/people", query_string={"q": q})
    return response.status_code, response.get_json()


def test_search_finds_people_at_my_university_by_name(client, me, make_user):
    activity = my_activity(me)
    ada = make_user("Ada", "Byron")
    make_user("Grace", "Hopper")
    other = model.University(name="Elsewhere University", country="United States")
    db.session.add(other)
    db.session.commit()
    make_user("Ada", "Elsewhere", university_id=other.id)
    unfinished = make_user("Ada", "Unfinished")
    unfinished.school_year = None                            # sign-up not finished
    db.session.commit()

    status, body = people(client, activity, "ada")

    assert status == 200
    assert [p["name"] for p in body["people"]] == ["Ada Byron"]
    (found,) = body["people"]
    assert found["id"] == ada.id and found["status"] == "available"
    assert set(found) == {"id", "name", "school_year", "photo_url", "status", "reason"}
    assert "@" not in str(body)                              # never an email address


def test_search_matches_every_word_and_ignores_wildcards(client, me, make_user):
    activity = my_activity(me)
    make_user("Ada", "Byron")
    make_user("Ada", "Lovelace-Smith")
    assert [p["name"] for p in people(client, activity, "ada BYR")[1]["people"]] == ["Ada Byron"]
    assert people(client, activity, "%")[1]["people"] == []
    assert people(client, activity, "a")[1]["people"] == []  # too short to search


def test_search_says_who_is_in_invited_or_cannot_join(client, me, make_user):
    activity = my_activity(me, min_age=30)
    young, older, invited = (make_user("Young", "Person"), make_user("Older", "Member"),
                             make_user("Older", "Invited"))
    young.birthday = datetime.date(2005, 1, 1)
    older.birthday = invited.birthday = datetime.date(1980, 1, 1)
    db.session.commit()
    MembershipManager.add(activity, older.id, ATTENDEE)
    db.session.commit()
    invite_account(activity, me, invited)

    found = {p["name"]: p for p in people(client, activity, "o")[1]["people"]
             + people(client, activity, "older")[1]["people"]
             + people(client, activity, "young")[1]["people"]}

    assert found["Older Member"]["status"] == "member"
    assert found["Older Invited"]["status"] == "invited"
    assert found["Young Person"]["status"] == "ineligible"
    assert "minimum age" in found["Young Person"]["reason"]


def test_only_organizers_can_search(client, me, organizer, make_activity):
    activity = make_activity()
    MembershipManager.add(activity, me.id, ATTENDEE)
    db.session.commit()
    assert people(client, activity, "grace")[0] == 403


def test_inviting_an_account_notifies_them_in_app_only(client, me, organizer, make_activity,
                                                       outbox):
    activity = make_activity()
    invitation = invite_account(activity, organizer, me)

    assert invitation.kind == model.INVITE_ACCOUNT and invitation.invitee_id == me.id
    assert outbox == []                                       # no email
    page = client.get("/notifications").get_data(as_text=True)
    assert "Grace Hopper invited you to Lake trip" in page
    assert f"/invite/{token_for(invitation)}/accept" in page
    assert f"/invite/{token_for(invitation)}/decline" in page


def test_accepting_from_the_notification_joins(client, me, organizer, make_activity):
    activity = make_activity(approval=True)
    invitation = invite_account(activity, organizer, me)

    response = client.post(f"/invite/{token_for(invitation)}/accept")

    assert response.status_code == 302
    assert member(activity, me)
    assert "/accept" not in client.get("/notifications").get_data(as_text=True)


def test_declining_from_the_notification(client, me, organizer, make_activity):
    activity = make_activity()
    invitation = invite_account(activity, organizer, me)
    token = token_for(invitation)

    response = client.post(f"/invite/{token}/decline", data={"next": "notifications"})

    assert response.headers["Location"].endswith("/notifications")
    db.session.refresh(invitation)
    assert invitation.declined_at is not None and not member(activity, me)
    assert InvitationService.pending(activity) == []
    page = client.get("/notifications").get_data(as_text=True)
    assert f"/invite/{token}/decline" not in page
    assert client.post(f"/invite/{token}/accept").status_code == 302
    assert not member(activity, me)                          # a declined invite is spent


def test_an_account_invite_is_for_that_account_only(client, me, organizer, make_user,
                                                    make_activity):
    activity = make_activity()
    invitation = invite_account(activity, organizer, make_user("Someone", "Else"))
    page = client.get(f"/invite/{token_for(invitation)}").get_data(as_text=True)
    assert "sent to someone else" in page
    client.post(f"/invite/{token_for(invitation)}/accept")
    assert not member(activity, me)


def test_reinviting_an_account_replaces_the_earlier_invite(me, organizer, make_activity):
    activity = make_activity()
    first = invite_account(activity, organizer, me)
    second = invite_account(activity, organizer, me)
    assert first.revoked_at is not None and second.revoked_at is None
    assert InvitationService.pending(activity) == [second]


@pytest.mark.parametrize("who", ["member", "elsewhere", "self", "nobody"])
def test_who_cannot_be_invited_by_account(me, organizer, make_user, make_activity, who):
    activity = make_activity()
    if who == "member":
        target = me.id
        MembershipManager.add(activity, me.id, ATTENDEE)
        db.session.commit()
    elif who == "elsewhere":
        other = model.University(name="Elsewhere University", country="United States")
        db.session.add(other)
        db.session.commit()
        target = make_user("Far", "Away", university_id=other.id).id
    elif who == "self":
        target = organizer.id
    else:
        target = "no-such-user"
    errors, _ = InvitationService.invite_account(activity.id, organizer, target)
    assert errors and db.session.execute(
        db.select(model.Invitation).where(model.Invitation.kind == model.INVITE_ACCOUNT)
    ).first() is None


def test_the_invite_dialog_route_invites_and_answers_json(client, me, make_user):
    activity = my_activity(me)
    ada = make_user("Ada", "Byron")
    response = client.post(f"/activity/{activity.id}/invites/account",
                           data={"user_id": ada.id}, headers={"Accept": "application/json"})
    assert response.status_code == 201 and response.get_json() == {"invited": "Ada Byron"}
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert "Ada Byron" in page and "Find people" in page


def test_an_email_invite_can_be_declined_but_a_link_cannot(client, me, organizer,
                                                           make_activity, outbox):
    activity = make_activity()
    emailed = invite(activity, organizer)
    client.post(f"/invite/{token_for(emailed)}/decline")
    db.session.refresh(emailed)
    assert emailed.declined_at is not None

    shared = link(activity, organizer)
    client.post(f"/invite/{token_for(shared)}/decline")
    db.session.refresh(shared)
    assert shared.declined_at is None
    assert "Decline" not in client.get(f"/invite/{token_for(shared)}").get_data(as_text=True)
