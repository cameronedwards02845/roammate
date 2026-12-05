"""Invitations: InvitationService (FR-PE-011).

An Admin or Editor (RolePolicy "invite") can invite people three ways:

  EMAIL    to one address. Single-use, and only the account with that email
           address can accept it.
  ACCOUNT  to one account, found by name (search_people). Single-use, in-app
           only: the invitee hears through a notification, no email.
  LINK     a shareable link for a group chat. Reusable until it expires, is
           turned off or reaches its optional use cap; at most one live link
           per activity, and replacing it kills the old one.

The invitee of a personal invite (EMAIL or ACCOUNT) can also decline it.

Accepting an invite skips the approval step of an APPROVAL_REQUIRED activity
-- the organizer chose this person -- but nothing else: the age, gender,
school-year and university rules still apply (FR-PE-003 to 009,
FR-PROF-009), and a full activity puts them on the waitlist (FR-PE-010).

TOKENS
Stored only as a SHA-256 hash (NFR-SECU-007). The token itself is an HMAC of
the invitation's id under SECRET_KEY rather than random, for two reasons: the
organizer can be shown their shareable link again later, and the email can
be sent from the outbox (InviteCreated) without the token ever being written
to it. Rotating SECRET_KEY therefore invalidates every outstanding invite.

Accepting is a POST from a landing page, never the GET of the link itself:
chat apps fetch links to build previews, and that must not use up an
invitation.

CONVENTIONS match app/activities.py: methods return (errors, result), commit
once, and lock the activity row before changing membership (NFR-REL-005).
"""

import hashlib
import hmac
import re
from collections import namedtuple
from datetime import timedelta, timezone

from flask import current_app

from . import db
from . import events
from . import model
from .activities import NOT_FOUND, ActivityService, MembershipManager
from .activity_rules import ActivityStatusMachine, RolePolicy
from .events import EventBus
from .participation import JOINED, WAITLISTED, _eligibility, _waitlist_entry

EMAIL_INVITE_LIFETIME = timedelta(days=14)
LINK_LIFETIME = timedelta(days=7)
MAX_EMAILS_PER_SEND = 10
SEARCH_LIMIT = 10
MIN_SEARCH_LENGTH = 2

# search_people: what each person found means for this activity.
AVAILABLE, MEMBER, INVITED, INELIGIBLE = "available", "member", "invited", "ineligible"

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

INVALID = "This invite link isn't valid any more. Ask the organizer for a new one."

# What the landing page needs about a token: the invitation, or why not.
Lookup = namedtuple("Lookup", "invitation error")


def token_for(invitation):
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"invite:{invitation.id}".encode(), hashlib.sha256).hexdigest()


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _aware(moment):
    """SQLite returns stored timestamps naive; they were written as UTC."""
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def _new(activity, actor, kind, lifetime, **fields):
    invitation = model.Invitation(
        id=model.new_uuid(), activity_id=activity.id, invited_by=actor.id, kind=kind,
        expires_at=model.utcnow() + lifetime, **fields)
    invitation.token_hash = _hash(token_for(invitation))
    db.session.add(invitation)
    return invitation


def live_problem(invitation, now=None):
    """Why this invitation can no longer be used, or None if it can."""
    now = now or model.utcnow()
    if invitation.revoked_at is not None:
        return INVALID
    if invitation.declined_at is not None:
        return "This invite was declined."
    if _aware(invitation.expires_at) <= now:
        return "This invite has expired. Ask the organizer for a new one."
    if invitation.kind in model.PERSONAL_INVITE_KINDS and invitation.used_at is not None:
        return "This invite has already been used."
    if invitation.max_uses is not None and invitation.use_count >= invitation.max_uses:
        return "This invite link has been used as many times as it allows."
    return None


class InvitationService:

    # --- organizers ----------------------------------------------------------

    @staticmethod
    def _organizer(activity_id, actor):
        """(errors, activity) for an action only Admin and Editors may take."""
        activity = ActivityService.get_visible(activity_id, actor, lock=True)
        if activity is None:
            return [NOT_FOUND], None
        errors = ActivityService._require(activity, actor, "invite")
        if not errors and ActivityStatusMachine.is_terminal(activity.status):
            errors = ["This activity is over, so nobody new can be invited."]
        return errors, activity

    @staticmethod
    def invite_emails(activity_id, actor, raw):
        """Email an invite to each address in `raw` (commas, spaces or new
        lines between them). Returns (errors, addresses invited).

        Re-inviting an address replaces its earlier invite, so the newest
        email is the one that works. Members are skipped.
        """
        errors, activity = InvitationService._organizer(activity_id, actor)
        if errors:
            return ActivityService._fail(errors)

        addresses = []
        for part in re.split(r"[\s,;]+", raw or ""):
            address = part.strip().lower()
            if address and address not in addresses:
                addresses.append(address)
        if not addresses:
            return ActivityService._fail(["Enter at least one email address."])
        if len(addresses) > MAX_EMAILS_PER_SEND:
            return ActivityService._fail(
                [f"Invite at most {MAX_EMAILS_PER_SEND} people at a time."])
        bad = [a for a in addresses if not _EMAIL.match(a)]
        if bad:
            return ActivityService._fail([f"Not an email address: {', '.join(bad)}"])

        member_emails = {m.user.email.lower() for m in activity.memberships}
        invited = []
        now = model.utcnow()
        for address in addresses:
            if address in member_emails:
                continue
            for earlier in activity.invitations:
                if (earlier.kind == model.INVITE_EMAIL and earlier.email == address
                        and earlier.used_at is None and earlier.revoked_at is None):
                    earlier.revoked_at = now
            invitation = _new(activity, actor, model.INVITE_EMAIL, EMAIL_INVITE_LIFETIME,
                              email=address)
            EventBus.publish(events.INVITE_CREATED, invitation_id=invitation.id)
            invited.append(address)

        if not invited:
            return ActivityService._fail(["Everyone you entered is already in this activity."])
        ActivityService._audit(actor, "invitations_sent", "activity", activity.id,
                               {"count": len(invited)})
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], invited)

    @staticmethod
    def search_people(activity_id, actor, query):
        """Accounts at the actor's university whose name matches `query`, for
        the invite dialog. Returns (errors, [(user, status, reason)]).

        Name, year and photo are all the dialog shows (NFR-SECU-009); search
        is by name only, so it cannot be used to look up email addresses.
        Each person's status says whether an invite would make sense, and
        `reason` why not when they could not join (FR-PE-003 to 009).
        """
        activity = ActivityService.get_visible(activity_id, actor)
        if activity is None:
            return [NOT_FOUND], None
        errors = ActivityService._require(activity, actor, "invite")
        if errors:
            return errors, None
        words = (query or "").split()
        if len(" ".join(words)) < MIN_SEARCH_LENGTH:
            return [], []

        users = model.User
        full_name = users.first_name + " " + users.last_name
        people = db.session.execute(
            db.select(users)
            .where(users.university_id == actor.university_id,
                   users.id != actor.id,
                   # A finished sign-up only (User.profile_complete).
                   users.gender.is_not(None), users.school_year.is_not(None),
                   users.birthday.is_not(None),
                   *[full_name.icontains(word, autoescape=True) for word in words])
            .order_by(users.first_name, users.last_name)
            .limit(SEARCH_LIMIT)
        ).scalars().all()

        members = {m.user_id for m in activity.memberships}
        invited = {i.invitee_id for i in activity.invitations
                   if i.kind == model.INVITE_ACCOUNT and live_problem(i) is None}
        invited_emails = {i.email for i in activity.invitations
                          if i.kind == model.INVITE_EMAIL and live_problem(i) is None}
        found = []
        for person in people:
            if person.id in members:
                found.append((person, MEMBER, None))
            elif person.id in invited or (person.email or "").lower() in invited_emails:
                found.append((person, INVITED, None))
            else:
                problems = _eligibility(activity, person, capacity=False)
                found.append((person, INELIGIBLE, problems[0]) if problems
                             else (person, AVAILABLE, None))
        return [], found

    @staticmethod
    def invite_account(activity_id, actor, user_id):
        """Invite one account, in-app. Returns (errors, the invitation).

        Re-inviting someone replaces their earlier invite. Someone at another
        university is reported as not found, like a missing account
        (NFR-SECU-010).
        """
        errors, activity = InvitationService._organizer(activity_id, actor)
        if errors:
            return ActivityService._fail(errors)
        person = db.session.get(model.User, user_id or "")
        if person is None or person.university_id != activity.university_id \
                or person.id == actor.id:
            return ActivityService._fail(["We couldn't find that person."])
        if MembershipManager._get(activity, person.id) is not None:
            return ActivityService._fail([f"{person.name} is already in this activity."])

        now = model.utcnow()
        for earlier in activity.invitations:
            if (earlier.kind == model.INVITE_ACCOUNT and earlier.invitee_id == person.id
                    and earlier.used_at is None and earlier.revoked_at is None):
                earlier.revoked_at = now
        invitation = _new(activity, actor, model.INVITE_ACCOUNT, EMAIL_INVITE_LIFETIME,
                          invitee_id=person.id)
        EventBus.publish(events.INVITE_CREATED, invitation_id=invitation.id)
        ActivityService._audit(actor, "invitations_sent", "activity", activity.id, {"count": 1})
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], invitation)

    @staticmethod
    def revoke(activity_id, actor, invitation_id):
        errors, activity = InvitationService._organizer(activity_id, actor)
        invitation = db.session.get(model.Invitation, invitation_id) if not errors else None
        if not errors and (invitation is None or invitation.activity_id != activity.id):
            errors = [NOT_FOUND]
        if errors:
            return ActivityService._fail(errors)
        invitation.revoked_at = invitation.revoked_at or model.utcnow()
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], invitation)

    @staticmethod
    def live_link(activity):
        """The activity's current shareable link invitation, or None."""
        return next((i for i in activity.invitations
                     if i.kind == model.INVITE_LINK and i.revoked_at is None
                     and live_problem(i) is None), None)

    @staticmethod
    def set_link(activity_id, actor, action, max_uses=None):
        """action is "create" (a new link, replacing any live one) or
        "disable". Returns (errors, the live link or None)."""
        errors, activity = InvitationService._organizer(activity_id, actor)
        if errors:
            return ActivityService._fail(errors)
        if max_uses is not None and max_uses < 1:
            return ActivityService._fail(["A use limit has to be at least 1."])

        now = model.utcnow()
        for invitation in activity.invitations:
            if invitation.kind == model.INVITE_LINK and invitation.revoked_at is None:
                invitation.revoked_at = now
        # The partial unique index allows one live link; the revocations
        # have to reach the database before the replacement does.
        db.session.flush()

        link = None
        if action == "create":
            link = _new(activity, actor, model.INVITE_LINK, LINK_LIFETIME, max_uses=max_uses)
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], link)

    @staticmethod
    def pending(activity):
        """Personal invites still waiting for an answer, newest first."""
        waiting = [i for i in activity.invitations
                   if i.kind in model.PERSONAL_INVITE_KINDS and live_problem(i) is None]
        return sorted(waiting, key=lambda i: _aware(i.created_at), reverse=True)

    # --- invitees ------------------------------------------------------------

    @staticmethod
    def lookup(token, user):
        """The invitation a token names, as `user` may use it.

        Another university's invitation is reported exactly like a missing
        one (NFR-SECU-010): row-level security hides it anyway, and the
        message must not confirm the activity exists.
        """
        invitation = db.session.execute(
            db.select(model.Invitation).where(model.Invitation.token_hash == _hash(token or ""))
        ).scalar_one_or_none()
        if invitation is None or invitation.activity is None \
                or invitation.activity.university_id != user.university_id:
            return Lookup(None, INVALID)

        problem = live_problem(invitation)
        if problem:
            return Lookup(invitation, problem)
        if invitation.kind == model.INVITE_EMAIL and \
                (user.email or "").lower() != invitation.email:
            return Lookup(invitation, (
                f"This invite was sent to {invitation.email}. Sign in with that "
                "address to use it, or ask the organizer to invite this one."))
        if invitation.kind == model.INVITE_ACCOUNT and invitation.invitee_id != user.id:
            return Lookup(invitation, "This invite was sent to someone else.")
        return Lookup(invitation, None)

    @staticmethod
    def accept(token, user):
        """Join through an invite. Returns (errors, (activity, outcome)), where
        outcome is JOINED or WAITLISTED."""
        found = InvitationService.lookup(token, user)
        if found.error:
            return ActivityService._fail([found.error])

        # Locked, then the invitation re-read under the lock, so two people
        # cannot both take a single-use invite or the last seat.
        activity = ActivityService.get_visible(found.invitation.activity_id, user, lock=True)
        invitation = db.session.get(model.Invitation, found.invitation.id,
                                    populate_existing=True)
        problem = live_problem(invitation) if activity else INVALID
        if problem:
            return ActivityService._fail([problem])
        if MembershipManager._get(activity, user.id) is not None:
            return ActivityService._fail(["You're already in this activity."])

        # Every join rule but approval: _eligibility checks the status is
        # joinable, which APPROVAL_REQUIRED is.
        errors = _eligibility(activity, user, capacity=False)
        if errors:
            return ActivityService._fail(errors)

        if activity.seats_left <= 0:
            if _waitlist_entry(activity, user.id) is None:
                activity.waitlist.append(model.WaitlistEntry(user_id=user.id))
            outcome = WAITLISTED
        else:
            entry = _waitlist_entry(activity, user.id)
            if entry is not None:
                activity.waitlist.remove(entry)
            MembershipManager.add(activity, user.id)
            outcome = JOINED

        # A pending request is answered by the invite.
        for request in activity.join_requests:
            if request.user_id == user.id and request.status == model.REQUEST_PENDING:
                request.status = model.REQUEST_APPROVED
                request.decided_at = model.utcnow()
                request.reviewed_by = invitation.invited_by

        if invitation.kind in model.PERSONAL_INVITE_KINDS:
            invitation.used_at = model.utcnow()
        invitation.use_count += 1

        errors = ActivityService._commit()
        return (errors, None) if errors else ([], (activity, outcome))

    @staticmethod
    def decline(token, user):
        """Say no to a personal invite. Returns (errors, the invitation).
        A shareable link is for anyone, so there is nothing to decline."""
        found = InvitationService.lookup(token, user)
        if found.error:
            return ActivityService._fail([found.error])
        invitation = found.invitation
        if invitation.kind not in model.PERSONAL_INVITE_KINDS:
            return ActivityService._fail(["A shareable link can't be declined; just ignore it."])
        invitation.declined_at = model.utcnow()
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], invitation)

    @staticmethod
    def can_manage(role):
        return RolePolicy.can(role, "invite")
