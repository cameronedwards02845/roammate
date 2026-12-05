"""The Notification module: in-app notifications and their emails.

REQUIREMENTS TRACEABILITY
The design doc's notification event table, which app/events.py publishes:

  JoinRequestCreated   in-app and email to the Admin and Editors (FR-PE-002)
  JoinRequestDecided   in-app and email to the requester (FR-PE-002)
  WaitlistPromoted     in-app and email to the promoted user (FR-PE-010)
  UserMentioned        in-app to whoever was @mentioned (FR-MESS-008)
  InviteCreated        email to the invited address, and in-app too when
                       it belongs to an account here; an invite to an
                       account found by name is in-app only (FR-PE-011)
  ActivityCreated      in-app to the creator's followers (FR-PROF-006: what
                       the people you follow are doing)

Each handler runs inside the outbox dispatch transaction (EventBus), so the
Notification rows it writes commit together with the event being marked
delivered, and a failure retries the whole event.

Email is the exception. A failed send is logged, not retried: retrying would
roll back the in-app notification with it, and a misconfigured mail server
must not stop people seeing their notifications. Emails are also only sent
for events under EMAIL_MAX_AGE old, so delivering a backlog -- the outbox
has been collecting events since before this module existed -- fills the
notifications tab without flooding anyone's inbox about week-old requests.

Notification payloads are snapshots (names, titles) taken at delivery, so
the tab still reads sensibly after an activity is renamed or a user deleted.
"""

import re
from collections import Counter
from datetime import timedelta, timezone

from flask import current_app, has_request_context, url_for

from . import db
from . import events
from . import model
from .events import EventBus
from .mailer import Mailer

# Notification.type values.
NEW_ACTIVITY = "new_activity"
JOIN_REQUESTED = "join_requested"
REQUEST_DECIDED = "request_decided"
WAITLIST_PROMOTED = "waitlist_promoted"
MENTIONED = "mentioned"
INVITED = "invited"

EMAIL_MAX_AGE = timedelta(hours=1)
RECENT_LIMIT = 50
EXCERPT_LENGTH = 140


# --- delivery helpers --------------------------------------------------------

def _link(endpoint, **values):
    """An absolute link for an email. Dispatch normally runs at the end of
    a request; from the CLI there is none, and the email goes without."""
    if not has_request_context():
        return None
    return url_for(endpoint, _external=True, **values)


def _fresh(event):
    created = event.created_at
    if created.tzinfo is None:              # SQLite hands it back naive, as UTC
        created = created.replace(tzinfo=timezone.utc)
    return model.utcnow() - created <= EMAIL_MAX_AGE


def _notify(user, kind, data, event, email=None):
    """Add one notification, and send its email if there is one to send."""
    if user is None:
        return
    db.session.add(model.Notification(
        user_id=user.id, type=kind, payload=data, created_at=event.created_at))

    if email and _fresh(event) and user.email:
        subject, body = email
        try:
            Mailer.send(user.email, subject, body)
        except Exception as error:
            current_app.logger.warning("Email to %s about %s failed: %s",
                                       user.id, event.type, error)


def _activity_data(activity, **extra):
    return {"activity_id": activity.id, "activity_title": activity.title, **extra}


# --- handlers ----------------------------------------------------------------

def on_join_request_created(event):
    """FR-PE-002: the Admin and Editors are told, by email too."""
    join_request = db.session.get(model.JoinRequest, event.payload["request_id"])
    if join_request is None or join_request.activity is None:
        return
    activity, requester = join_request.activity, join_request.user

    # Looked up now rather than at publish, so a role change in between is
    # respected (see ParticipationService.request_to_join).
    organizers = [m.user for m in activity.memberships
                  if m.role in (model.ROLE_ADMIN, model.ROLE_EDITOR)]
    data = _activity_data(activity, actor_id=requester.id, actor_name=requester.name,
                          message=join_request.message)

    link = _link("main.activity", activity_id=activity.id)
    body = f"{requester.name} asked to join {activity.title}."
    if join_request.message:
        body += f'\n\nTheir message: "{join_request.message}"'
    body += "\n\nApprove or deny the request on the activity page"
    body += f":\n{link}\n" if link else ".\n"

    for organizer in organizers:
        _notify(organizer, JOIN_REQUESTED, data, event,
                email=(f"{requester.name} wants to join {activity.title}", body))


def on_join_request_decided(event):
    """FR-PE-002: the requester hears the outcome, by email too."""
    payload = event.payload
    activity = db.session.get(model.Activity, payload["activity_id"])
    requester = db.session.get(model.User, payload["user_id"])
    if activity is None or requester is None:
        return

    approved = bool(payload.get("approved"))
    reason = payload.get("reason", "reviewed")
    data = _activity_data(activity, approved=approved, reason=reason)

    link = _link("main.activity", activity_id=activity.id)
    if approved:
        subject = f"You're in: {activity.title}"
        body = f"Your request to join {activity.title} was approved."
    else:
        subject = f"Your request to join {activity.title}"
        body = {
            "closed": f"{activity.title} closed before your request was reviewed.",
            "cancelled": f"{activity.title} was cancelled.",
        }.get(reason, f"Your request to join {activity.title} was declined.")
    if link:
        body += f"\n\n{link}\n"

    _notify(requester, REQUEST_DECIDED, data, event, email=(subject, body))


def on_waitlist_promoted(event):
    """FR-PE-010: a spot opened and the user was moved in, by email too."""
    activity = db.session.get(model.Activity, event.payload["activity_id"])
    user = db.session.get(model.User, event.payload["user_id"])
    if activity is None or user is None:
        return

    link = _link("main.activity", activity_id=activity.id)
    body = (f"A spot opened up in {activity.title}, and you were next on the "
            "waitlist, so you're now in.")
    if link:
        body += f"\n\n{link}\n"
    _notify(user, WAITLIST_PROMOTED, _activity_data(activity), event,
            email=(f"A spot opened up: you're in {activity.title}", body))


def on_user_mentioned(event):
    """FR-MESS-008: in-app only, as the design's event table says."""
    payload = event.payload
    message = db.session.get(model.Message, payload["message_id"])
    user = db.session.get(model.User, payload["user_id"])
    if message is None or user is None or message.is_deleted:
        return
    topic = message.topic
    excerpt = message.body if len(message.body) <= EXCERPT_LENGTH \
        else message.body[:EXCERPT_LENGTH - 1] + "…"
    _notify(user, MENTIONED, _activity_data(
        topic.activity, actor_id=message.author_id, actor_name=message.author_name,
        topic=topic.name, excerpt=excerpt, message_id=message.id), event)


def on_activity_created(event):
    """FR-PROF-006: followers hear when someone they follow posts an
    activity. In-app only: an email per new activity would be noise."""
    activity = db.session.get(model.Activity, event.payload["activity_id"])
    if activity is None or activity.creator is None:
        return
    creator = activity.creator
    followers = db.session.execute(
        db.select(model.User)
        .join(model.Follow, model.Follow.follower_id == model.User.id)
        .where(model.Follow.followee_id == creator.id,
               model.Follow.status == model.FOLLOW_ACCEPTED)
    ).scalars().all()
    data = _activity_data(activity, actor_id=creator.id, actor_name=creator.name)
    for follower in followers:
        _notify(follower, NEW_ACTIVITY, data, event)


def on_invite_created(event):
    """FR-PE-011: the invitation email. The link is rebuilt from the
    invitation's id (invitations.token_for), so the token is never in the
    outbox."""
    from .invitations import live_problem, token_for

    invitation = db.session.get(model.Invitation, event.payload["invitation_id"])
    if invitation is None or live_problem(invitation):
        return
    activity, inviter = invitation.activity, invitation.inviter
    inviter_name = inviter.name if inviter else "Someone"

    def notify(account):
        db.session.add(model.Notification(
            user_id=account.id, type=INVITED, created_at=event.created_at,
            payload=_activity_data(activity, actor_id=invitation.invited_by,
                                   actor_name=inviter_name, invitation_id=invitation.id)))

    # Invited by account: the notification is the whole message.
    if invitation.kind == model.INVITE_ACCOUNT:
        if invitation.invitee is not None:
            notify(invitation.invitee)
        return
    if invitation.email is None:
        return
    link = _link("main.invite", token=token_for(invitation))

    # Someone already here also sees it in the tab. Matched within the
    # inviter's university: an account elsewhere cannot accept it anyway.
    account = db.session.execute(
        db.select(model.User).where(db.func.lower(model.User.email) == invitation.email,
                                    model.User.university_id == activity.university_id)
    ).scalar_one_or_none()
    if account is not None:
        notify(account)

    if not _fresh(event) or not link:
        return
    when = activity.start_at.strftime("%a %b %d, %I:%M %p")
    body = (f"{inviter_name} invited you to {activity.title} on RoamMate.\n\n"
            f"When: {when}\nMeeting at: {activity.meeting_point}\n\n"
            f"{activity.description}\n\n"
            f"Join here:\n{link}\n\n"
            f"The invite works once, for this email address, until "
            f"{invitation.expires_at.strftime('%b %d')}.\n")
    try:
        Mailer.send(invitation.email, f"{inviter_name} invited you to {activity.title}", body)
    except Exception as error:
        current_app.logger.warning("Invitation email for %s failed: %s", invitation.id, error)


HANDLERS = {
    events.INVITE_CREATED: on_invite_created,
    events.JOIN_REQUEST_CREATED: on_join_request_created,
    events.JOIN_REQUEST_DECIDED: on_join_request_decided,
    events.WAITLIST_PROMOTED: on_waitlist_promoted,
    events.USER_MENTIONED: on_user_mentioned,
    events.ACTIVITY_CREATED: on_activity_created,
}


def register():
    """Subscribe the handlers. Safe to call once per app: the bus is shared
    by every app in the process (the test suite builds many)."""
    for event_type, handler in HANDLERS.items():
        if handler not in EventBus._subscribers.get(event_type, []):
            EventBus.subscribe(event_type)(handler)


# --- FR-MESS-008 @mentions ----------------------------------------------------

def find_mentions(body, members):
    """The ids of `members` that `body` @mentions.

    members is [(user_id, first_name, last_name)]. "@First Last" always
    works; "@First" works when no one else among them shares that first
    name, so a mention is never guessed. Case-insensitive; the @ must start a
    word (so an email address is not a mention) and the name must end there:
    "@Ada" does not mention Adam.
    """
    text = body.lower()
    firsts = Counter((first or "").strip().lower() for _, first, _ in members)

    def said(name):
        return re.search(r"(?<![\w])@" + re.escape(name) + r"(?![\w])", text) is not None

    found = []
    for user_id, first, last in members:
        first, last = (first or "").strip().lower(), (last or "").strip().lower()
        if not first:
            continue
        if (last and said(f"{first} {last}")) or (firsts[first] == 1 and said(first)):
            found.append(user_id)
    return found


def mention_names(names):
    """The @-forms that find_mentions recognises for these member names:
    every full name, and a first name on its own when nobody else has it.
    Longest first, so "@Ada Lovelace" wins over "@Ada"."""
    names = [n.strip() for n in names if n and n.strip()]
    firsts = Counter(n.split()[0].lower() for n in names)
    forms = set(names) | {n.split()[0] for n in names if firsts[n.split()[0].lower()] == 1}
    return sorted(forms, key=len, reverse=True)


def highlight_mentions(body, names, me=None):
    """A message body as safe HTML, with each @mention of a member wrapped in
    <span class="mention"> (and "mention me" when it names `me`).

    The text is escaped first and only the wrapping is markup, so a message
    can never inject HTML. js/messages.js does the same for messages that
    arrive while the page is open.
    """
    from markupsafe import Markup, escape

    forms = mention_names(names)
    if not body or not forms:
        return escape(body or "")
    mine = {f.lower() for f in mention_names([me])} if me else set()
    pattern = re.compile(
        r"(?<![\w])@(" + "|".join(re.escape(f) for f in forms) + r")(?![\w])", re.IGNORECASE)

    out, last = [], 0
    for match in pattern.finditer(body):
        out.append(escape(body[last:match.start()]))
        css = "mention mention-me" if match.group(1).lower() in mine else "mention"
        out.append(Markup('<span class="%s">%s</span>') % (css, match.group(0)))
        last = match.end()
    out.append(escape(body[last:]))
    return Markup("").join(out)


def record_mentions(message, activity, author):
    """Bring a message's mentions in line with its body, when it is posted
    and again when it is edited (FR-MESS-007). Returns the newly mentioned.

    Only someone newly mentioned is notified, so an edit never notifies the
    same person twice; anyone no longer mentioned loses the row, though a
    notification already delivered stays.

    Only members can be mentioned -- the board is members-only (FR-MESS-004),
    so nobody else could read it -- and never the author themselves. Joins
    the caller's transaction; does not commit.
    """
    members = [(m.user_id, m.user.first_name, m.user.last_name)
               for m in activity.memberships if m.user_id != author.id]
    mentioned = set(find_mentions(message.body, members))
    existing = {row.user_id: row for row in message.mentions}

    for user_id, row in existing.items():
        if user_id not in mentioned:
            message.mentions.remove(row)
    added = [user_id for user_id in mentioned if user_id not in existing]
    for user_id in added:
        message.mentions.append(model.MessageMention(user_id=user_id))
        EventBus.publish(events.USER_MENTIONED, message_id=message.id,
                         user_id=user_id, activity_id=activity.id)
    return added


def forget_message(message):
    """FR-MESS-007: a deleted message's text leaves the notifications tab too.

    Mention notifications carry an excerpt; this blanks it on every one
    that came from this message. Joins the caller's transaction.
    """
    recipients = [row.user_id for row in message.mentions]
    if not recipients:
        return
    notifications = db.session.execute(
        db.select(model.Notification).where(
            model.Notification.user_id.in_(recipients),
            model.Notification.type == MENTIONED)
    ).scalars().all()
    for notification in notifications:
        payload = notification.payload or {}
        if payload.get("message_id") == message.id and payload.get("excerpt"):
            # A new dict, so the JSON column registers the change.
            notification.payload = {**payload, "excerpt": None}


# --- the notifications tab ----------------------------------------------------

def describe(notification):
    """(text, link) for one notification, as the tab shows it."""
    data = notification.payload or {}
    title = data.get("activity_title", "an activity")
    actor = data.get("actor_name", "Someone")
    activity_link = (url_for("main.activity", activity_id=data["activity_id"])
                     if data.get("activity_id") else None)

    kind = notification.type
    if kind == NEW_ACTIVITY:
        return f"{actor} posted a new activity: {title}", activity_link
    if kind == JOIN_REQUESTED:
        return f"{actor} asked to join {title}", activity_link
    if kind == REQUEST_DECIDED:
        if data.get("approved"):
            return f"Your request to join {title} was approved", activity_link
        if data.get("reason") == "cancelled":
            return f"{title} was cancelled before your request was reviewed", activity_link
        if data.get("reason") == "closed":
            return f"{title} closed before your request was reviewed", activity_link
        return f"Your request to join {title} was declined", activity_link
    if kind == WAITLIST_PROMOTED:
        return f"A spot opened up: you're now in {title}", activity_link
    if kind == INVITED:
        from .invitations import token_for
        invitation = db.session.get(model.Invitation, data.get("invitation_id") or "")
        link = url_for("main.invite", token=token_for(invitation)) if invitation else activity_link
        return f"{actor} invited you to {title}", link
    if kind == MENTIONED:
        link = (url_for("main.activity", activity_id=data["activity_id"],
                        forum_topic=data.get("topic"))
                if data.get("activity_id") else None)
        return f"{actor} mentioned you in {title} ({data.get('topic', 'Main')})", link
    return "You have a new notification", activity_link


class NotificationService:

    @staticmethod
    def recent(user, limit=RECENT_LIMIT):
        return db.session.execute(
            db.select(model.Notification)
            .where(model.Notification.user_id == user.id)
            .order_by(model.Notification.created_at.desc())
            .limit(limit)
        ).scalars().all()

    @staticmethod
    def unread_count(user):
        return db.session.execute(
            db.select(db.func.count())
            .select_from(model.Notification)
            .where(model.Notification.user_id == user.id,
                   model.Notification.read_at.is_(None))
        ).scalar()

    @staticmethod
    def mark_all_read(user):
        db.session.execute(
            db.update(model.Notification)
            .where(model.Notification.user_id == user.id,
                   model.Notification.read_at.is_(None))
            .values(read_at=model.utcnow()))
        db.session.commit()
