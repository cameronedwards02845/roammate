"""app/notifications.py: in-app notifications, their emails, and @mentions.

The signed-in user is the conftest identity, user_clerk_1 ("me"). Events a
request publishes are delivered at the end of that request; events published
by a service called directly from a test are delivered with
EventBus.dispatch_published(), which is what that request hook calls.
"""

import datetime
from datetime import timedelta

import pytest

from app import db, model
from app.activities import ActivityService, MembershipManager
from app.activity_rules import ATTENDEE, EDITOR
from app.events import EventBus
from app.mailer import Mailer
from app.notifications import NotificationService, find_mentions
from app.participation import ParticipationService

from .conftest import complete_profile_form

SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)


@pytest.fixture
def outbox(monkeypatch):
    """Every email sent, as (to, subject, body)."""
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

    def _make(first="Grace", last="Hopper"):
        counter["n"] += 1
        user = model.User(
            auth_provider_id=f"user_clerk_{counter['n']}",
            email=f"user{counter['n']}@case.edu", first_name=first, last_name=last,
            email_verified=True, gender="Woman", school_year="Senior",
            university_id=me.university_id, birthday=datetime.date(2000, 1, 1))
        db.session.add(user)
        db.session.commit()
        return user
    return _make


@pytest.fixture
def make_activity():
    def _make(admin, title="Lake trip", approval=False):
        errors, activity = ActivityService.create(admin, {
            "title": title, "description": "A day at the lake.",
            "meeting_point": "Thwing Center", "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
            "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
            "max_attendees": 6})
        assert errors == []
        if approval:
            assert ActivityService.change_status(activity.id, admin, "APPROVAL_REQUIRED")[0] == []
        EventBus.dispatch_published()      # ActivityCreated, so tests start clean
        return activity
    return _make


def notes(user):
    return [(n.type, n.payload) for n in NotificationService.recent(user)]


def kinds(user):
    return [n.type for n in NotificationService.recent(user)]


# --- FR-PE-002 join requests ---------------------------------------------------

def test_the_admin_and_editors_hear_about_a_join_request_by_email_too(
        client, me, make_user, make_activity, outbox):
    admin, editor, attendee = make_user(), make_user("Alan", "Turing"), make_user("Ada", "King")
    activity = make_activity(admin, approval=True)
    MembershipManager.add(activity, editor.id, EDITOR)
    MembershipManager.add(activity, attendee.id, ATTENDEE)
    db.session.commit()

    client.post(f"/activity/{activity.id}/request_join",
                data={"request_message": "Can I bring my kayak?"})

    assert kinds(admin) == ["join_requested"]
    assert kinds(editor) == ["join_requested"]
    assert kinds(attendee) == []
    (_, payload), = notes(admin)
    assert payload["actor_name"] == me.name
    assert payload["message"] == "Can I bring my kayak?"

    assert sorted(to for to, _, _ in outbox) == sorted([admin.email, editor.email])
    _, subject, body = outbox[0]
    assert subject == f"{me.name} wants to join Lake trip"
    assert "Can I bring my kayak?" in body
    assert f"/activity/{activity.id}" in body


def test_the_requester_hears_the_decision(client, me, make_user, make_activity, outbox):
    admin = make_user()
    activity = make_activity(admin, approval=True)
    client.post(f"/activity/{activity.id}/request_join")
    outbox.clear()
    join_request = db.session.execute(db.select(model.JoinRequest)).scalar_one()

    ParticipationService.decide_request(activity.id, admin, join_request.id, approve=True)
    EventBus.dispatch_published()

    assert kinds(me) == ["request_decided"]
    assert notes(me)[0][1]["approved"] is True
    (to, subject, _), = outbox
    assert (to, subject) == (me.email, "You're in: Lake trip")


def test_a_denial_says_so(client, me, make_user, make_activity, outbox):
    admin = make_user()
    activity = make_activity(admin, approval=True)
    client.post(f"/activity/{activity.id}/request_join")
    outbox.clear()
    join_request = db.session.execute(db.select(model.JoinRequest)).scalar_one()

    ParticipationService.decide_request(activity.id, admin, join_request.id, approve=False)
    EventBus.dispatch_published()

    page = client.get("/notifications").get_data(as_text=True)
    assert "Your request to join Lake trip was declined" in page
    assert "was declined" in outbox[0][2]


def test_closing_the_activity_tells_pending_requesters_why(client, me, make_user,
                                                          make_activity, outbox):
    admin = make_user()
    activity = make_activity(admin, approval=True)
    client.post(f"/activity/{activity.id}/request_join")
    outbox.clear()

    ActivityService.change_status(activity.id, admin, "CLOSED")
    EventBus.dispatch_published()

    assert "closed before your request was reviewed" in client.get(
        "/notifications").get_data(as_text=True)
    assert "closed before your request was reviewed" in outbox[0][2]


# --- FR-PE-010 waitlist --------------------------------------------------------

def test_a_waitlist_promotion_is_notified_by_email(client, me, make_user, outbox):
    admin, other = make_user(), make_user("Alan", "Turing")
    errors, activity = ActivityService.create(admin, {
        "title": "Tiny trip", "description": "x", "meeting_point": "y",
        "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
        "end_at": (SOON + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
        "max_attendees": 2})
    ParticipationService.join(activity.id, other)            # full now
    client.post(f"/activity/{activity.id}/join")             # me: waitlisted
    outbox.clear()

    ParticipationService.leave(activity.id, other)
    EventBus.dispatch_published()

    assert kinds(me) == ["waitlist_promoted"]
    assert outbox[0][:2] == (me.email, "A spot opened up: you're in Tiny trip")


# --- FR-MESS-008 @mentions -----------------------------------------------------

@pytest.mark.parametrize("body, expected", [
    ("hey @Grace Hopper are you coming?", ["g"]),
    ("@grace hopper", ["g"]),                       # case-insensitive
    ("thanks @Alan!", ["a"]),                       # first name alone, when unique
    ("@Ada can you drive", []),                     # two Adas: ambiguous, so nobody
    ("@Ada Lovelace can you drive", ["l"]),
    ("@Adam is not @Ada", []),                      # "@Ada" must end at a word boundary
    ("email me at grace@hopper", []),
    ("@Grace Hopper and @Alan Turing", ["g", "a"]),
])
def test_finding_mentions(body, expected):
    members = [("g", "Grace", "Hopper"), ("a", "Alan", "Turing"),
               ("l", "Ada", "Lovelace"), ("k", "Ada", "King")]
    assert sorted(find_mentions(body, members)) == sorted(expected)


def test_posting_a_mention_notifies_that_member(client, me, make_user, make_activity):
    grace, outsider = make_user(), make_user("Alan", "Turing")
    activity = make_activity(me)
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.commit()

    client.post(f"/activity/{activity.id}/message", data={
        "message-content": "@Grace can you bring snacks? cc @Alan @Ada", "forum_topic": "Main"})

    (kind, payload), = notes(grace)
    assert kind == "mentioned"
    assert payload["actor_name"] == me.name
    assert payload["topic"] == "Main"
    assert "bring snacks" in payload["excerpt"]
    assert kinds(outsider) == []                 # not a member, cannot read the board
    assert kinds(me) == []                       # @Ada is me, the author
    message = db.session.execute(db.select(model.Message)).scalar_one()
    assert [m.user_id for m in message.mentions] == [grace.id]


def test_a_mention_links_to_its_topic(client, me, make_user, make_activity):
    grace = make_user()
    activity = make_activity(grace)
    MembershipManager.add(activity, me.id, ATTENDEE)
    db.session.commit()
    me_mentioned = f"@{me.first_name} {me.last_name} look"
    from app.notifications import record_mentions
    topic = activity.topics[0]
    message = model.Message(topic_id=topic.id, author_id=grace.id, body=me_mentioned)
    db.session.add(message)
    db.session.flush()
    record_mentions(message, activity, grace)
    db.session.commit()
    EventBus.dispatch_published()

    page = client.get("/notifications").get_data(as_text=True)
    assert f"/activity/{activity.id}/forum/Main" in page
    assert "Grace Hopper mentioned you in Lake trip (Main)" in page


# --- FR-PROF-006 people you follow -------------------------------------------------

def test_followers_hear_about_a_new_activity_in_app_only(client, me, make_user, outbox):
    grace, pending = make_user(), make_user("Alan", "Turing")
    db.session.add(model.Follow(follower_id=me.id, followee_id=grace.id,
                                status=model.FOLLOW_ACCEPTED))
    db.session.add(model.Follow(follower_id=pending.id, followee_id=grace.id,
                                status=model.FOLLOW_PENDING))
    db.session.commit()

    ActivityService.create(grace, {
        "title": "Rock climbing", "description": "x", "meeting_point": "y",
        "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
        "end_at": (SOON + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"), "max_attendees": 4})
    EventBus.dispatch_published()

    assert kinds(me) == ["new_activity"]
    assert kinds(pending) == []
    assert outbox == []
    assert "Grace Hopper posted a new activity: Rock climbing" in client.get(
        "/notifications").get_data(as_text=True)


# --- the tab and the badge ---------------------------------------------------------

def test_the_bell_shows_unread_and_opening_the_tab_reads_them(client, me, make_user,
                                                              make_activity):
    grace = make_user()
    db.session.add(model.Follow(follower_id=me.id, followee_id=grace.id,
                                status=model.FOLLOW_ACCEPTED))
    db.session.commit()
    make_activity(grace, title="One")
    make_activity(grace, title="Two")

    home = client.get("/").get_data(as_text=True)
    assert 'class="notification-badge">2<' in home

    page = client.get("/notifications").get_data(as_text=True)
    assert page.count('class="unread"') == 2
    assert page.index("Two") < page.index("One")              # newest first

    assert NotificationService.unread_count(me) == 0
    assert "notification-badge" not in client.get("/").get_data(as_text=True)
    assert 'class="unread"' not in client.get("/notifications").get_data(as_text=True)


def test_an_empty_tab_explains_itself(client, me):
    assert "Nothing yet" in client.get("/notifications").get_data(as_text=True)


def test_you_only_see_your_own_notifications(client, me, make_user, make_activity):
    grace = make_user()
    activity = make_activity(grace, approval=True)
    other = make_user("Alan", "Turing")
    ParticipationService.request_to_join(activity.id, other)
    EventBus.dispatch_published()

    assert kinds(grace) == ["join_requested"]
    assert "asked to join" not in client.get("/notifications").get_data(as_text=True)


# --- delivery -----------------------------------------------------------------------

def test_a_failed_email_still_leaves_the_notification(client, me, make_user,
                                                      make_activity, monkeypatch):
    def broken(to, subject, body):
        raise OSError("SMTP is down")
    monkeypatch.setattr(Mailer, "send", staticmethod(broken))
    admin = make_user()
    activity = make_activity(admin, approval=True)

    response = client.post(f"/activity/{activity.id}/request_join")

    assert response.status_code == 302
    assert kinds(admin) == ["join_requested"]


def test_a_backlog_is_notified_in_app_but_not_emailed(me, make_user, make_activity, outbox):
    """The outbox has been filling since before this module existed; an
    email about a week-old request would only confuse."""
    admin = make_user()
    activity = make_activity(admin, approval=True)
    ParticipationService.request_to_join(activity.id, me)
    old = db.session.execute(
        db.select(model.OutboxEvent).where(model.OutboxEvent.type == "JoinRequestCreated")
    ).scalar_one()
    old.created_at = model.utcnow() - timedelta(days=7)
    db.session.commit()

    EventBus.dispatch_published()

    assert kinds(admin) == ["join_requested"]
    assert outbox == []


def test_each_event_is_delivered_once(client, me, make_user, make_activity, outbox):
    admin = make_user()
    activity = make_activity(admin, approval=True)
    client.post(f"/activity/{activity.id}/request_join")

    EventBus.dispatch_pending()            # what `flask dispatch-events` does
    client.get("/")

    assert kinds(admin) == ["join_requested"]
    assert len(outbox) == 1


def test_without_a_mail_server_emails_are_logged(app, me, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger=app.logger.name):
        Mailer.send("someone@case.edu", "Hello", "Body")
    assert "MAIL_SERVER unset" in caplog.text


# --- the @ picker (js/mentions.js) ---------------------------------------------------

def test_the_board_hands_the_picker_everyone_but_you(client, me, make_user, make_activity):
    import json
    import re
    grace, outsider = make_user(), make_user("Alan", "Turing")
    # A name that would break out of a <script> block if it were interpolated.
    sneaky = make_user("</script><b>", "x")
    activity = make_activity(me)
    for user in (grace, sneaky):
        MembershipManager.add(activity, user.id, ATTENDEE)
    db.session.commit()

    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)

    block = re.search(r'<script type="application/json" id="mention-members">(.*?)</script>',
                      page, re.S).group(1)
    assert sorted(json.loads(block)) == sorted(["Grace Hopper", "</script><b> x"])
    assert "</script><b>" not in block              # tojson escapes it
    assert 'id="mention-list"' in page and "js/mentions.js" in page


def test_what_the_picker_inserts_is_what_the_server_matches():
    """mentions.js writes "@First Last"; that must always be recognised,
    even when the first name alone is ambiguous."""
    members = [("a", "Ada", "Lovelace"), ("k", "Ada", "King")]
    assert find_mentions("@Ada King see you there", members) == ["k"]
