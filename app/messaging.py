"""Messaging: MessageService for editing and deleting messages (FR-MESS-007).

Posting and reading still live in app/main.py (see its module docstring on
layering); this is the start of the Messaging service the design specifies.

An author may edit or delete their own message while they are still a
participant (FR-MESS-004). Edits follow the same 1-500 character rule as a
post (FR-MESS-002) and are marked by edited_at. There is no time limit, as
the requirement sets none.

Deleting is soft (deleted_at), so the board can show "Message deleted by
author" in its place -- but the text itself is gone: the body is overwritten
with that placeholder, its @mentions are dropped, and the excerpt is blanked
from any mention notification it produced. Nothing a user deleted can be
read back through the board, the data export (FR-AUTH-017) or the
notifications tab. The body cannot simply be emptied, because
ck_message_body_length requires at least one character.

CONVENTIONS match app/activities.py: methods return (errors, result), an
activity or message outside the viewer's university is [NOT_FOUND], and
each method commits once.
"""

from . import db
from . import model
from .activities import NOT_FOUND, ActivityService
from .activity_rules import RolePolicy
from .notifications import forget_message, record_mentions

DELETED_BODY = "Message deleted by author"


class MessageService:

    @staticmethod
    def _own(activity_id, actor, message_id):
        """(errors, activity, message) for a change only the author may make."""
        activity = ActivityService.get_visible(activity_id, actor)
        message = db.session.get(model.Message, message_id) if activity else None
        if message is None or message.topic.activity_id != activity.id:
            return [NOT_FOUND], None, None
        if message.author_id != actor.id:
            return ["You can only change your own messages."], activity, message
        if not RolePolicy.can(ActivityService._role(activity, actor), "post_message"):
            return ["Only participants of this activity can change messages."], activity, message
        if message.is_deleted:
            return ["That message has been deleted."], activity, message
        return [], activity, message

    @staticmethod
    def edit(activity_id, actor, message_id, body):
        """Change a message's text. Returns (errors, message)."""
        errors, activity, message = MessageService._own(activity_id, actor, message_id)
        body = (body or "").strip()
        if not errors and not body:
            errors = ["Message cannot be empty"]
        if not errors and len(body) > model.MAX_MESSAGE_LENGTH:
            errors = [f"Messages are limited to {model.MAX_MESSAGE_LENGTH} characters."]
        if errors:
            return ActivityService._fail(errors)

        if body != message.body:          # saving it unchanged is not an edit
            message.body = body
            message.edited_at = model.utcnow()
            record_mentions(message, activity, actor)
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], message)

    @staticmethod
    def delete(activity_id, actor, message_id):
        """Soft-delete a message and scrub its text. Returns (errors, message)."""
        errors, _, message = MessageService._own(activity_id, actor, message_id)
        if errors:
            return ActivityService._fail(errors)

        forget_message(message)
        message.mentions.clear()
        message.body = DELETED_BODY
        message.deleted_at = model.utcnow()
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], message)
