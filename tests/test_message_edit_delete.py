"""FR-MESS-007: editing and deleting your own messages (app/messaging.py).

The signed-in user is the conftest identity, user_clerk_1 ("me", Ada
Lovelace). Requests that ask for JSON are the board's script; the rest are
the plain-form fallback.
"""

import datetime
import json
from datetime import timedelta

import pytest

from app import db, model
from app.activities import ActivityService, MembershipManager
from app.activity_rules import ATTENDEE
from app.events import EventBus
from app.messaging import DELETED_BODY
from app.notifications import NotificationService

from .conftest import complete_profile_form

JSON = {"Accept": "application/json"}
SOON = (datetime.datetime.now() + timedelta(days=10)).replace(
    hour=18, minute=0, second=0, microsecond=0)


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
def activity(me):
    errors, activity = ActivityService.create(me, {
        "title": "Lake trip", "description": "x", "meeting_point": "Thwing",
        "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
        "end_at": (SOON + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
        "max_attendees": 6})
    assert errors == []
    return activity


def post(client, activity, body):
    response = client.post(f"/activity/{activity.id}/message",
                           data={"message-content": body, "forum_topic": "Main"}, headers=JSON)
    assert response.status_code == 201, response.get_data(as_text=True)
    return db.session.get(model.Message, response.get_json()["id"])


def edit(client, activity, message, body, **kwargs):
    return client.post(f"/activity/{activity.id}/messages/{message.id}/edit",
                       data={"message-content": body}, **kwargs)


def delete(client, activity, message, **kwargs):
    return client.post(f"/activity/{activity.id}/messages/{message.id}/delete", **kwargs)


def poll(client, activity, **params):
    topic = activity.topics[0]
    return client.get(f"/activity/{activity.id}/topic/{topic.id}/messages",
                      query_string=params).get_json()


# --- editing ------------------------------------------------------------------------

def test_the_author_edits_a_message_and_it_is_marked_edited(client, me, activity):
    message = post(client, activity, "See you at 5")

    response = edit(client, activity, message, "See you at 6", headers=JSON)

    data = response.get_json()
    assert (data["body"], data["edited"], data["deleted"]) == ("See you at 6", True, False)
    assert message.edited_at is not None
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert "See you at 6" in page and '<span class="edited">edited</span>' in page


def test_saving_it_unchanged_is_not_an_edit(client, me, activity):
    message = post(client, activity, "Same")
    edit(client, activity, message, "  Same  ", headers=JSON)
    assert message.edited_at is None


@pytest.mark.parametrize("body, error", [
    ("   ", "Message cannot be empty"),
    ("x" * 501, "limited to 500 characters"),
])
def test_edits_follow_the_posting_rules(client, me, activity, body, error):
    message = post(client, activity, "Original")
    response = edit(client, activity, message, body, headers=JSON)
    assert response.status_code == 400
    assert error in response.get_json()["error"]
    assert message.body == "Original"


def test_only_the_author_can_edit_or_delete(client, me, make_user, activity):
    grace = make_user()
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.commit()
    theirs = model.Message(topic_id=activity.topics[0].id, author_id=grace.id, body="Grace's")
    db.session.add(theirs)
    db.session.commit()

    assert edit(client, activity, theirs, "hijacked", headers=JSON).status_code == 400
    assert delete(client, activity, theirs, headers=JSON).status_code == 400
    assert (theirs.body, theirs.deleted_at) == ("Grace's", None)

    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert f"/messages/{theirs.id}/edit" not in page        # no controls on others' messages


def test_a_former_member_cannot_change_old_messages(client, me, make_user, activity):
    message = post(client, activity, "Before I left")
    grace = make_user()
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.commit()
    client.post(f"/activity/{activity.id}/leave", data={"successor_id": grace.id})

    response = edit(client, activity, message, "After", headers=JSON)

    assert response.status_code == 400
    assert message.body == "Before I left"


def test_a_message_from_another_activity_is_a_404(client, me, activity):
    message = post(client, activity, "Hello")
    errors, other = ActivityService.create(me, {
        "title": "Other", "description": "x", "meeting_point": "y",
        "start_at": SOON.strftime("%Y-%m-%dT%H:%M"),
        "end_at": (SOON + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"), "max_attendees": 3})

    assert edit(client, other, message, "moved").status_code == 404
    assert delete(client, other, message).status_code == 404


def test_without_script_edit_is_a_form_on_the_page(client, me, activity):
    message = post(client, activity, "Typo heer")

    page = client.get(f"/activity/{activity.id}?edit={message.id}").get_data(as_text=True)
    assert f'action="/activity/{activity.id}/messages/{message.id}/edit"' in page
    assert ">Typo heer</textarea>" in page

    response = edit(client, activity, message, "Typo here", follow_redirects=True)
    assert "Message updated." in response.get_data(as_text=True)


# --- editing and @mentions ------------------------------------------------------------

def test_editing_in_a_mention_notifies_only_the_newly_mentioned(client, me, make_user,
                                                                activity):
    grace, alan = make_user(), make_user("Alan", "Turing")
    for user in (grace, alan):
        MembershipManager.add(activity, user.id, ATTENDEE)
    db.session.commit()
    message = post(client, activity, "@Grace are you in?")

    edit(client, activity, message, "@Grace are you in? @Alan too?")
    edit(client, activity, message, "@Grace are you in? @Alan too??")

    assert [n.type for n in NotificationService.recent(grace)] == ["mentioned"]
    assert [n.type for n in NotificationService.recent(alan)] == ["mentioned"]


def test_editing_a_mention_out_drops_it(client, me, make_user, activity):
    grace = make_user()
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.commit()
    message = post(client, activity, "@Grace hi")

    edit(client, activity, message, "never mind")

    assert message.mentions == []


# --- deleting -------------------------------------------------------------------------

def test_deleting_leaves_the_placeholder_and_scrubs_the_text(client, me, activity):
    message = post(client, activity, "my phone number is 555-0100")

    data = delete(client, activity, message, headers=JSON).get_json()

    assert (data["body"], data["deleted"]) == (DELETED_BODY, True)
    assert "edit_url" not in data
    assert message.body == DELETED_BODY and message.deleted_at is not None
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)
    assert "555-0100" not in page
    assert DELETED_BODY in page
    assert f"/messages/{message.id}/edit" not in page


def test_a_deleted_message_cannot_be_edited_or_deleted_again(client, me, activity):
    message = post(client, activity, "gone")
    delete(client, activity, message)

    assert edit(client, activity, message, "back", headers=JSON).status_code == 400
    assert delete(client, activity, message, headers=JSON).status_code == 400
    assert message.body == DELETED_BODY


def test_deleting_scrubs_mention_excerpts_and_the_export(client, me, make_user, activity):
    grace = make_user()
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.commit()
    message = post(client, activity, "@Grace the code is 4321")
    (notification,) = NotificationService.recent(grace)
    assert "4321" in notification.payload["excerpt"]

    delete(client, activity, message)

    db.session.refresh(notification)
    assert notification.payload["excerpt"] is None
    assert message.mentions == []
    export = json.dumps(json.loads(client.get("/auth/export").data))
    assert "4321" not in export


def test_a_mention_deleted_before_delivery_is_never_notified(client, me, make_user, activity):
    grace = make_user()
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.commit()
    topic = activity.topics[0]
    message = model.Message(topic_id=topic.id, author_id=me.id, body="@Grace secret")
    db.session.add(message)
    db.session.flush()
    from app.notifications import record_mentions
    record_mentions(message, activity, me)
    db.session.commit()

    delete(client, activity, message)          # the request also delivers what was queued
    EventBus.dispatch_published()

    assert NotificationService.recent(grace) == []


# --- polling: everyone else's board catches up -------------------------------------------

def test_a_poll_returns_messages_changed_since_the_last_one(client, me, activity):
    first = post(client, activity, "first")
    post(client, activity, "second")
    before = poll(client, activity, after=0, since="")
    assert [m["body"] for m in before["messages"]] == ["first", "second"]

    edit(client, activity, first, "first, edited")
    after = poll(client, activity, after=before["messages"][-1]["id"], since=before["now"])

    assert [(m["id"], m["body"], m["edited"]) for m in after["messages"]] == \
        [(first.id, "first, edited", True)]


def test_a_poll_carries_deletions(client, me, activity):
    message = post(client, activity, "oops")
    before = poll(client, activity, after=message.id, since="")

    delete(client, activity, message)
    after = poll(client, activity, after=message.id, since=before["now"])

    (changed,) = after["messages"]
    assert (changed["deleted"], changed["body"]) == (True, DELETED_BODY)


def test_without_since_a_poll_only_returns_new_messages(client, me, activity):
    message = post(client, activity, "old")
    edit(client, activity, message, "old, edited")
    assert poll(client, activity, after=message.id)["messages"] == []


def test_only_the_author_gets_edit_controls_from_a_poll(client, me, make_user, activity):
    grace = make_user()
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.add(model.Message(topic_id=activity.topics[0].id, author_id=grace.id,
                                 body="Grace's"))
    db.session.commit()
    post(client, activity, "mine")

    by_body = {m["body"]: m for m in poll(client, activity, after=0)["messages"]}
    assert "edit_url" in by_body["mine"] and "delete_url" in by_body["mine"]
    assert "edit_url" not in by_body["Grace's"]


# --- switching topic in place (js/messages.js) ----------------------------------------

def test_recent_returns_a_topics_newest_messages_oldest_first(client, me, activity):
    topic = activity.topics[0]
    for i in range(105):
        db.session.add(model.Message(topic_id=topic.id, author_id=me.id, body=f"m{i}"))
    db.session.commit()

    recent = poll(client, activity, after=0, recent=1)["messages"]
    first = poll(client, activity, after=0)["messages"]

    assert [m["body"] for m in recent][:2] == ["m5", "m6"] and recent[-1]["body"] == "m104"
    assert first[0]["body"] == "m0" and len(first) == 100     # the plain poll is unchanged


def test_topic_tabs_carry_what_the_script_needs(client, me, activity):
    client.post(f"/activity/{activity.id}/message",
                data={"message-content": "hi", "new_forum_topic": "Food"})
    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)

    for topic in activity.topics:
        assert f'data-topic="{topic.name}"' in page
        assert f'data-poll-url="/activity/{activity.id}/topic/{topic.id}/messages"' in page
    assert 'aria-current="page"' in page


def test_mentions_are_highlighted_and_escaped_on_the_board(client, me, make_user, activity):
    grace = make_user()
    MembershipManager.add(activity, grace.id, ATTENDEE)
    db.session.commit()
    post(client, activity, "@Grace Hopper <b>bold</b> and @Ada")

    page = client.get(f"/activity/{activity.id}").get_data(as_text=True)

    assert '<span class="mention">@Grace Hopper</span>' in page
    assert '<span class="mention mention-me">@Ada</span>' in page   # me = Ada Lovelace
    assert "&lt;b&gt;bold&lt;/b&gt;" in page and "<b>bold</b>" not in page
