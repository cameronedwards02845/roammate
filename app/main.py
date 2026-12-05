"""Activity, participation, messaging and discovery controllers.

REQUIREMENTS TRACEABILITY
Every route is tagged with the SRS requirements it implements. Where one is
only partly met the gap is recorded as a GAP comment beside the code
responsible rather than left to be rediscovered. Grep "GAP" to list them.

The activity and participation routes are thin controllers: they read the
form, call one method of ActivityService (app/activities.py) or
ParticipationService (app/participation.py), and turn its (errors, result)
into a flash and a redirect. Authorization, validation, row locking and the
transaction live in those services (NFR-SECU-004, NFR-REL-005).

DESIGN DEVIATIONS that apply to this whole file:

  - Layering. Messaging, discovery and profile routes still hold their
    queries and rules inline; only activity and participation have moved to
    the Controller -> Service layering the design specifies.

  - Module boundaries. The design splits these routes across five modules
    (Activity, Participation, Messaging, Discover, Profile), each owning its
    tables and route prefix. They are all in the `main` blueprint here.

  - Route paths. The design uses /activities/{id}/join, /leave, /requests,
    /users/{id}/follow, /feed and /browse. This file uses /activity/{id}/join,
    /follow/{id}, /browse_activities, /make_editor/... and /edit_activity/...

  - University scoping is applied by ActivityService.get_visible and, for the
    feed and browse queries, by calling _university_scoped explicitly. The
    design enforces it with a UniversityScope base repository plus PostgreSQL
    row-level security, so a query cannot opt out.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone
from datetime import datetime
from urllib.parse import quote

from flask import (
    Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request,
    make_response, session, url_for,
)
import flask_login

from werkzeug.utils import secure_filename

from . import activity_types
from . import db
from . import model
from .activities import (
    DEFAULT_FORUM_TOPIC, FIELD_GROUPS, NOT_FOUND, ActivityService, MembershipManager,
)
from .activity_rules import SCHOOL_YEARS, ActivityStatusMachine, RolePolicy
from .participation import JOINED, ParticipationService, joinable_by
from .feed import FeedService
from .images import ImageService, image_url
from .invitations import InvitationService, token_for
from .messaging import MessageService
from .pagination import CursorPaginator, InvalidCursor
from .notifications import INVITED, NotificationService, describe, record_mentions
from .saved import SavedActivityService
from .scheduling import CalendarFeed, CalendarService, ConflictChecker
from .scheduling import _now as local_now
from . import ratelimit

bp = Blueprint("main", __name__)

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

# FR-PE-009: the options the activity form offers, the same ones the profile
# form offers, so an activity's allowed genders can match a profile.
GENDER_OPTIONS = ("Woman", "Man", "Non-binary", "Other", "Prefer not to say")

# The form posts model column names, so a request maps onto ActivityService
# without renaming. Destinations and allowed genders are lists.
_FORM_TEXT_FIELDS = (
    "title", "description", "meeting_point", "start_at", "end_at", "budget",
    "max_attendees", "min_age", "max_age", "min_year", "max_year", "type_id",
)

_FORM_DATETIME = "%Y-%m-%dT%H:%M"

# FR-ACE-008: how each finalizable field is named on the page.
FIELD_LABELS = {
    "meeting_point": "Meeting point",
    "destinations": "Destinations",
    "dates": "Dates",
    "budget": "Budget",
    "max_attendees": "Max attendees",
    "allowed_genders": "Allowed genders",
    "activity_type": "Activity type",
    "age_range": "Age range",
    "year_range": "School-year range",
    "status": "Status",
}

_ROLE_ORDER = {model.ROLE_ADMIN: 0, model.ROLE_EDITOR: 1, model.ROLE_ATTENDEE: 2}


# --- shared helpers ----------------------------------------------------------

def _role_in(activity, user):
    """The user's role in this activity (FR-ACE-007), or None if not a member."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None

    membership = db.session.get(model.ActivityMembership, (activity.id, user.id))
    return membership.role if membership else None


def _university_scoped(query):
    """Add the FR-PROF-009 / NFR-SECU-010 university predicate.

    Unconditional by design: the SRS inspection finding on NFR-SECU-010
    rejected university separation that depends on a UI filter, because
    omitting the parameter then returns every campus.
    """
    return query.where(
        model.Activity.university_id == flask_login.current_user.university_id
    )


def _visible_activity_or_404(activity_id):
    """Fetch an activity, but only within the viewer's university.

    A cross-university id is a 404 rather than a 403, so the response does not
    confirm that the activity exists (NFR-SECU-010).
    """
    activity = ActivityService.get_visible(activity_id, flask_login.current_user)
    if activity is None:
        abort(404)
    return activity


def _save_activity_image(upload):
    """Store an activity image. Returns (key, errors).

    In the database (app/images.py), not on disk: the deployment's
    filesystem is read-only. Joins the request's transaction, so an image
    sent with a refused form is rolled back with it (NFR-SECU-008).
    """
    return ImageService.store(upload, flask_login.current_user)


def _finalized(activity):
    """The set of field names already finalized (FR-ACE-008)."""
    return {row.field_name for row in activity.finalized_fields}


def _flash_all(messages, category="error"):
    for message in messages:
        flash(message, category)


def _back(activity_id, errors, success=None):
    """Turn a service's errors into a response on the activity page.

    [NOT_FOUND] is a 404, never a flash, so another university's activity is
    indistinguishable from a missing one (NFR-SECU-010).
    """
    if errors and NOT_FOUND in errors:
        abort(404)
    if errors:
        _flash_all(errors)
    elif success:
        flash(success, "success")
    return redirect(url_for("main.activity", activity_id=activity_id))


def _conflicts_for(activities):
    """EXT-CAL-003: {activity id: what it clashes with}, for the card template."""
    return ConflictChecker.for_user(flask_login.current_user, activities)


# FR-AD-006: activities per page of browse.
BROWSE_PAGE_SIZE = 24
# The home page's "New at ..." row: one more than the widest grid fits in a
# row (5), so the row is always full; CSS hides what wraps (activity.css).
LATEST_ON_HOME = 6


def _paged(query, size):
    """FR-AD-006: the page of `query` after ?cursor=, and the URL of the next
    one (None on the last page). The URL keeps the request's other filters."""
    try:
        activities, next_cursor = CursorPaginator.page(
            query, model.Activity, request.args.get("cursor"), size)
    except InvalidCursor:
        abort(400)
    next_url = None
    if next_cursor:
        args = request.args.to_dict()
        args.pop("partial", None)
        args["cursor"] = next_cursor
        next_url = url_for(request.endpoint, **args)
    return activities, next_url


def _card_page(activities, next_url, conflicts):
    """FR-AD-006: a page of cards for js/infinite_scroll.js to append."""
    return jsonify(html=render_template("main/_card_page.html", activities=activities,
                                        conflicts=conflicts),
                   next=next_url)


def _activity_fields(form, files):
    """The fields a create or edit form posted, as model column names.

    Returns (errors, fields). Only what the form sent is included, so a
    disabled (finalized) input is left out rather than sent as blank. The two
    list fields carry a hidden *_sent marker, because a form with every
    checkbox cleared posts nothing at all for them.
    """
    fields = {name: form.get(name) for name in _FORM_TEXT_FIELDS if name in form}
    if "destinations_sent" in form:
        fields["destinations"] = form.getlist("destination")
    if "allowed_genders_sent" in form:
        fields["allowed_genders"] = ",".join(form.getlist("allowed_genders"))

    upload = files.get("activity_image")
    if upload and upload.filename:
        key, errors = _save_activity_image(upload)
        if errors:
            return errors, None
        fields["image_key"] = key
    return [], fields


def _values_from_activity(activity):
    """An activity's fields in the shape the form template reads."""
    def text(value):
        return "" if value is None else str(value)

    return {
        "title": activity.title,
        "description": activity.description,
        "meeting_point": activity.meeting_point,
        "start_at": activity.start_at.strftime(_FORM_DATETIME),
        "end_at": activity.end_at.strftime(_FORM_DATETIME),
        "budget": "" if activity.budget is None else f"{activity.budget:.2f}",
        "max_attendees": text(activity.max_attendees),
        "min_age": text(activity.min_age),
        "max_age": text(activity.max_age),
        "min_year": text(activity.min_year),
        "max_year": text(activity.max_year),
        "type_id": text(activity.type_id),
        "destinations": [d.text for d in activity.destinations],
        "allowed_genders": [g.strip() for g in (activity.allowed_genders or "").split(",")
                            if g.strip()],
    }


def _values_from_form(form, base=None):
    """What the user typed, over `base`, so a refused form keeps its input."""
    values = dict(base or {name: "" for name in _FORM_TEXT_FIELDS})
    values.setdefault("destinations", [])
    values.setdefault("allowed_genders", [])
    values.update({name: form.get(name) for name in _FORM_TEXT_FIELDS if name in form})
    if "destinations_sent" in form:
        values["destinations"] = form.getlist("destination")
    if "allowed_genders_sent" in form:
        values["allowed_genders"] = form.getlist("allowed_genders")
    return values


def _render_form(activity, values, status=200):
    """The create form (activity=None) or the edit form for `activity`."""
    finalized = _finalized(activity) if activity else set()
    locked = {column for column, group in FIELD_GROUPS.items() if group in finalized}
    return render_template(
        "main/activity_form.html",
        activity=activity,
        values=values,
        locked=locked,
        activity_types=activity_types.all_types(),
        school_years=SCHOOL_YEARS,
        genders=GENDER_OPTIONS,
    ), status


# --- uploaded images ---------------------------------------------------------

# Profile photos and activity images stored by app/images.py. Signed-in users
# only (the default gate), with the type sniffed at upload, nosniff so a
# browser never second-guesses it, and cached for good because a key is never
# reused for different bytes.
@bp.route("/media/<key>")
@flask_login.login_required
def media(key):
    image = ImageService.get(key)
    if image is None:
        abort(404)
    response = make_response(image.data)
    response.mimetype = image.content_type
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Disposition"] = "inline"
    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return response


# --- FR-AD-001 home feed -----------------------------------------------------

# FR-AD-001 latest OPEN activities, viewer's university only; FR-AD-004 card
# contents (template). One row of them: browse has the rest, with infinite
# scroll (FR-AD-006).
@bp.route("/")
@flask_login.login_required
def index():
    user = flask_login.current_user

    # FR-PE-011: someone who opened an invite before signing up or in lands
    # here afterwards; send them back to it.
    pending_invite = session.pop("pending_invite", None)
    if pending_invite:
        return redirect(url_for("main.invite", token=pending_invite))

    # One row of the newest, not yet over (as in browse, participation.
    # joinable_by); "See everything you can join" leads to the rest.
    latest_activities = db.session.execute(
        _university_scoped(db.select(model.Activity))
        .where(model.Activity.status == model.STATUS_OPEN,
               model.Activity.end_at > local_now())
        .order_by(model.Activity.created_at.desc(), model.Activity.id.desc())
        .limit(LATEST_ON_HOME)
    ).scalars().all()

    # The viewer's own activities that are still going ahead, soonest first.
    my_activities = db.session.execute(
        _university_scoped(db.select(model.Activity))
        .join(model.ActivityMembership)
        .where(model.ActivityMembership.user_id == user.id,
               model.Activity.status.not_in(ActivityStatusMachine.TERMINAL))
        .order_by(model.Activity.start_at)
    ).scalars().all()

    for_you = FeedService.for_user(user, limit=4)
    saved_activities = SavedActivityService.for_user(user)      # FR-AD-005

    conflicts = _conflicts_for(
        [*latest_activities, *my_activities, *saved_activities,
         *(item.activity for item in for_you)])

    return render_template("main/index.html", latest_activities=latest_activities,
                           my_activities=my_activities,
                           saved_activities=saved_activities,
                           for_you=for_you, conflicts=conflicts)


# --- FR-PROF-001 profile -----------------------------------------------------

# FR-PROF-001 view another user's profile, with past and upcoming activities;
# FR-PROF-003 derived age; FR-PROF-005 follow state.
# NFR-SECU-009: the template renders user.age, never birthday or email.
@bp.route("/profile/<user_id>")
@flask_login.login_required
def profile(user_id):
    user = db.get_or_404(model.User, user_id)
    viewer = flask_login.current_user

    # FR-PROF-009: profiles are visible only within one university.
    if user.university_id != viewer.university_id:
        from flask import abort
        abort(404)

    memberships = db.session.execute(
        db.select(model.ActivityMembership)
        .join(model.Activity)
        .where(model.ActivityMembership.user_id == user.id)
        .order_by(model.Activity.start_at.desc())
    ).scalars().all()

    # Activity times are the wall-clock times the creator typed, stored without
    # a zone (SQLite drops it; see ActivityService._same), so compare them with
    # local naive time. model.utcnow() is aware and cannot be compared at all.
    now = datetime.now()
    past_activities = [m.activity for m in memberships
                       if m.activity.end_at.replace(tzinfo=None) < now]
    upcoming_activities = [m.activity for m in memberships
                           if m.activity.end_at.replace(tzinfo=None) >= now]

    follow_requests = []
    if viewer.id == user.id:
        follow_button = None  # viewing their own profile, no follow button
        # FR-PROF-005: the owner reviews follows still waiting on them.
        follow_requests = db.session.execute(
            db.select(model.User)
            .join(model.Follow, model.Follow.follower_id == model.User.id)
            .where(model.Follow.followee_id == user.id,
                   model.Follow.status == model.FOLLOW_PENDING)
            .order_by(model.Follow.created_at)
        ).scalars().all()
    else:
        follow = db.session.get(model.Follow, (viewer.id, user.id))
        if follow is None:
            follow_button = "follow"
        elif follow.status == model.FOLLOW_PENDING:
            follow_button = "requested"
        else:
            follow_button = "unfollow"

    # FR-PROF-005: counted here rather than with len(user.followers) so that a
    # PENDING follow on a private account is not counted as a follower, and so
    # the page does not load every Follow row to count them.
    def accepted(column, value):
        return db.session.execute(
            db.select(db.func.count())
            .select_from(model.Follow)
            .where(column == value, model.Follow.status == model.FOLLOW_ACCEPTED)
        ).scalar()

    follower_count = accepted(model.Follow.followee_id, user.id)
    following_count = accepted(model.Follow.follower_id, user.id)

    preference = db.session.execute(
        db.select(model.UserPreference).where(model.UserPreference.user_id == user.id)
    ).scalar_one_or_none()

    external_links = db.session.execute(
        db.select(model.ExternalLink)
        .where(model.ExternalLink.user_id == user.id)
        .order_by(model.ExternalLink.id.asc())
    ).scalars().all()

    return render_template(
        "main/profile.html",
        user=user,
        past_activities=past_activities,
        upcoming_activities=upcoming_activities,
        follow_button=follow_button,
        follow_requests=follow_requests,
        follower_count=follower_count,
        following_count=following_count,
        preference=preference,
        external_links=external_links,
    )


# --- FR-ACE-001 to 004 activity creation -------------------------------------

# FR-ACE-001 supporting route: renders the activity creation form.
@bp.route("/form")
@flask_login.login_required
def form():
    return _render_form(None, _values_from_form({}))


# FR-ACE-001 create an activity; FR-ACE-002 defaults to OPEN;
# FR-ACE-003 creator becomes the Admin; FR-ACE-004 field validation. All four
# are ActivityService.create's; a refused form is shown again with its input.
# NFR-SECU-008: an uploaded image joins create()'s transaction, so a refused
# form rolls it back rather than leaving it behind.
@bp.route("/activity", methods=["POST"])
@flask_login.login_required
def new_activity():
    errors, fields = _activity_fields(request.form, request.files)
    if not errors:
        errors, activity = ActivityService.create(flask_login.current_user, fields)
    if errors:
        _flash_all(errors)
        return _render_form(None, _values_from_form(request.form), status=400)

    flash("Activity created.", "success")
    return redirect(url_for("main.activity", activity_id=activity.id))


# --- FR-ACE-005, 008, 009 editing --------------------------------------------

# FR-ACE-005 the edit form, for Admin and Editors. Finalized fields render
# disabled, so the browser does not post them (FR-ACE-008).
@bp.route("/activity/<activity_id>/edit")
@flask_login.login_required
def edit_activity_form(activity_id):
    activity = _visible_activity_or_404(activity_id)
    if not RolePolicy.can(_role_in(activity, flask_login.current_user), "edit_fields"):
        flash("You do not have permission to edit this activity.", "error")
        return redirect(url_for("main.activity", activity_id=activity_id))
    return _render_form(activity, _values_from_activity(activity))


# FR-ACE-005 update non-finalized fields; FR-ACE-004 the merged result is
# validated as a whole; FR-PE-010 seats added are filled from the waitlist.
@bp.route("/edit_activity/<activity_id>", methods=["POST"])
@flask_login.login_required
def edit_activity(activity_id):
    user = flask_login.current_user
    previous = ActivityService.get_visible(activity_id, user)
    previous_image = previous.image_key if previous else None
    errors, changes = _activity_fields(request.form, request.files)
    if not errors:
        errors, result = ActivityService.update(activity_id, user, changes)
    if errors:
        if NOT_FOUND in errors:
            abort(404)
        _flash_all(errors)
        activity = _visible_activity_or_404(activity_id)
        values = _values_from_form(request.form, base=_values_from_activity(activity))
        return _render_form(activity, values, status=400)

    # A replaced image is no longer shown anywhere.
    if changes.get("image_key") and previous_image and previous_image != changes["image_key"]:
        ImageService.discard(previous_image)
        db.session.commit()

    if result.seats_added:
        _, promoted = ParticipationService.fill_seats(activity_id, user)
        if promoted:
            flash(f"{len(promoted)} from the waitlist joined the new seats.", "success")

    flash("Activity updated.", "success")
    return redirect(url_for("main.activity", activity_id=activity_id))


# FR-ACE-009 status changes through the transition table, with its side
# effects (pending requests denied, waitlist cleared, every field finalized).
@bp.route("/activity/<activity_id>/status", methods=["POST"])
@flask_login.login_required
def change_status(activity_id):
    errors, _ = ActivityService.change_status(
        activity_id, flask_login.current_user, request.form.get("status"))
    return _back(activity_id, errors, "Status updated.")


# FR-ACE-008 finalize fields, one-way.
@bp.route("/activity/<activity_id>/finalize", methods=["POST"])
@flask_login.login_required
def finalize_fields(activity_id):
    names = request.form.getlist("field")
    if not names:
        return _back(activity_id, ["Choose at least one field to finalize."])

    errors, added = ActivityService.finalize(activity_id, flask_login.current_user, names)
    finalized = ", ".join(FIELD_LABELS.get(name, name) for name in added or [])
    return _back(activity_id, errors, f"Finalized: {finalized}." if finalized else None)


# --- FR-ACE-006, 007 roles ---------------------------------------------------

# FR-ACE-006 grant or revoke Editor, Admin only. Audit-logged (NFR-SECU-012).
@bp.route("/make_editor/<activity_id>/<participant_id>", methods=["POST"])
@flask_login.login_required
def make_editor(activity_id, participant_id):
    errors, _ = ActivityService.set_editor(
        activity_id, flask_login.current_user, participant_id, grant=True)
    return _back(activity_id, errors, "Editor access granted.")


@bp.route("/revoke_editor/<activity_id>/<participant_id>", methods=["POST"])
@flask_login.login_required
def revoke_editor(activity_id, participant_id):
    errors, _ = ActivityService.set_editor(
        activity_id, flask_login.current_user, participant_id, grant=False)
    return _back(activity_id, errors, "Editor access removed.")


# FR-ACE-007 hand the Admin role to another member; the old Admin becomes an
# Editor.
@bp.route("/activity/<activity_id>/transfer_admin/<participant_id>", methods=["POST"])
@flask_login.login_required
def transfer_admin(activity_id, participant_id):
    errors, _ = ActivityService.transfer_admin(
        activity_id, flask_login.current_user, participant_id)
    return _back(activity_id, errors, "You handed over the Admin role.")


# FR-ACE-007 remove a member, Admin only; the freed seat is filled from the
# waitlist (FR-PE-010).
@bp.route("/activity/<activity_id>/remove/<participant_id>", methods=["POST"])
@flask_login.login_required
def remove_member(activity_id, participant_id):
    errors, _ = ParticipationService.remove_member(
        activity_id, flask_login.current_user, participant_id)
    return _back(activity_id, errors, "Member removed.")


# --- FR-PE-007, FR-MESS-001 activity detail and board ------------------------

# FR-PE-007 member list; FR-MESS-001 message board, participants only
# (FR-MESS-004); FR-MESS-003 topics; FR-MESS-005 switching between them;
# FR-MESS-006 author and timestamp.
@bp.route("/activity/<activity_id>")
@bp.route("/activity/<activity_id>/forum/<forum_topic>")
@flask_login.login_required
def activity(activity_id, forum_topic=None):
    activity = _visible_activity_or_404(activity_id)
    user = flask_login.current_user
    role = _role_in(activity, user)

    join_requests = []
    if RolePolicy.can(role, "review_requests"):
        join_requests = db.session.execute(
            db.select(model.JoinRequest)
            .where(model.JoinRequest.activity_id == activity.id,
                   model.JoinRequest.status == model.REQUEST_PENDING)
            .order_by(model.JoinRequest.created_at.asc())
        ).scalars().all()

    my_request = db.session.execute(
        db.select(model.JoinRequest).where(
            model.JoinRequest.activity_id == activity.id,
            model.JoinRequest.user_id == user.id,
            model.JoinRequest.status == model.REQUEST_PENDING)
    ).scalar_one_or_none()

    # FR-PE-010: position is computed from created_at, never stored.
    waitlist = sorted(activity.waitlist, key=lambda e: (e.created_at, e.user_id))
    waitlist_position = next(
        (i for i, entry in enumerate(waitlist, start=1) if entry.user_id == user.id), None)

    members = sorted(activity.memberships,
                     key=lambda m: (_ROLE_ORDER.get(m.role, 9), m.joined_at))

    # FR-ACE-007: an Admin leaving while others remain names a successor.
    successors = (MembershipManager.others(activity, user.id)
                  if role == model.ROLE_ADMIN else [])

    finalized = _finalized(activity)
    status_targets = [
        target for target in ActivityStatusMachine.targets(activity.status)
        if RolePolicy.can(role, "cancel" if target == model.STATUS_CANCELLED
                          else "change_status")
    ] if "status" not in finalized else []

    # FR-MESS-004: the board is for participants only.
    forum_topics = []
    active_topic = None
    active_forum_messages = []

    if RolePolicy.can(role, "view"):
        forum_topics = sorted(activity.topics, key=lambda t: (t.name != DEFAULT_FORUM_TOPIC,
                                                               t.created_at))
        wanted = forum_topic or DEFAULT_FORUM_TOPIC
        active_topic = next((t for t in forum_topics if t.name == wanted), None)
        if active_topic is None and forum_topics:
            active_topic = forum_topics[0]
        if active_topic is not None:
            active_forum_messages = db.session.execute(
                db.select(model.Message)
                .where(model.Message.topic_id == active_topic.id)
                .order_by(model.Message.id.asc())
            ).scalars().all()

    # EXT-CAL-003: the main event against the viewer's other plans.
    conflicts = _conflicts_for([activity])

    # EXT-CAL-001: the calendar is for members, like the board.
    month_view = new_event = None
    if RolePolicy.can(role, "view"):
        month_view = CalendarService.month(activity, request.args.get("month"))
        # A refused form comes back as query values, so nothing typed is lost.
        new_event = {name: request.args.get(f"new_{name}", "")
                     for name in ("title", "start", "end", "notes", "location")}

    return render_template(
        "main/activity.html",
        activity=activity,
        # FR-ACE-007: the template needs the role to decide which controls to
        # show. The services remain the access control (NFR-SECU-004); this
        # only drives the UI.
        role=role,
        can=lambda action: RolePolicy.can(role, action),
        finalized=finalized,
        finalizable=[f for f in model.FINALIZABLE_FIELDS if f not in finalized],
        field_labels=FIELD_LABELS,
        status_targets=status_targets,
        terminal=ActivityStatusMachine.is_terminal(activity.status),
        members=members,
        successors=successors,
        join_requests=join_requests,
        my_request=my_request,
        is_saved=SavedActivityService.is_saved(activity.id, user),
        waitlist=waitlist,
        waitlist_position=waitlist_position,
        forum_topics=forum_topics,
        active_topic=active_topic,
        active_forum_messages=active_forum_messages,
        conflicts=conflicts,
        month_view=month_view,
        new_event=new_event,
        # FR-MESS-008: who the board's @ picker offers -- everyone in the
        # activity but the viewer, as notifications.find_mentions matches them.
        mention_names=[m.user.name for m in members
                       if m.user_id != user.id and m.user.name],
        # FR-MESS-008: every member, for highlighting @mentions on the board.
        board_names=[m.user.name for m in members if m.user.name],
        # FR-MESS-007: the poller asks for changes since this page was made,
        # and ?edit=<id> shows the edit form where the script is not running.
        poll_since=model.utcnow().isoformat(),
        editing_id=request.args.get("edit", type=int),
        # FR-PE-011: the invite panel, for the Admin and Editors.
        **_invite_panel(activity, role),
    )


def _invite_panel(activity, role):
    if not InvitationService.can_manage(role) or ActivityStatusMachine.is_terminal(activity.status):
        return {"invite_link": None, "pending_invites": [], "can_invite": False}
    link = InvitationService.live_link(activity)
    return {
        "can_invite": True,
        "invite_link": link,
        "invite_link_url": (url_for("main.invite", token=token_for(link), _external=True)
                            if link else None),
        "pending_invites": InvitationService.pending(activity),
    }


# --- FR-PE-011 invitations ----------------------------------------------------

def _invites_back(activity_id):
    return redirect(url_for("main.activity", activity_id=activity_id, _anchor="invite"))


# FR-PE-011 invite by email, Admin and Editors. Rate-limited per client,
# because each address is an email this server sends (FR-AUTH-018).
@bp.route("/activity/<activity_id>/invites", methods=["POST"])
@flask_login.login_required
def send_invites(activity_id):
    if ratelimit._too_many("send_invites", limit=20, window_seconds=3600):
        flash("You've sent a lot of invites. Please wait a while before sending more.", "error")
        return _invites_back(activity_id)
    errors, invited = InvitationService.invite_emails(
        activity_id, flask_login.current_user, request.form.get("emails"))
    if errors and NOT_FOUND in errors:
        abort(404)
    if errors:
        _flash_all(errors)
    else:
        flash(f"Invite sent to {', '.join(invited)}.", "success")
    return _invites_back(activity_id)


# FR-PE-011 find people to invite by account: the invite dialog's search
# (static/js/invite_people.js). Organizers only; name, year and photo only.
@bp.route("/activity/<activity_id>/invites/people")
@flask_login.login_required
def search_people(activity_id):
    if ratelimit._too_many("search_people", limit=120, window_seconds=600):
        return jsonify(errors=["Too many searches. Please wait a moment."]), 429
    errors, found = InvitationService.search_people(
        activity_id, flask_login.current_user, request.args.get("q"))
    if errors:
        return jsonify(errors=errors), 404 if NOT_FOUND in errors else 403
    return jsonify(people=[{
        "id": person.id,
        "name": person.name,
        "school_year": person.school_year,
        "photo_url": image_url(person.profile_photo),
        "status": status,
        "reason": reason,
    } for person, status, reason in found])


# FR-PE-011 invite one account, in-app. Answers JSON to the dialog, or
# redirects back to the panel for a plain form post.
@bp.route("/activity/<activity_id>/invites/account", methods=["POST"])
@flask_login.login_required
def invite_account(activity_id):
    if ratelimit._too_many("send_invites", limit=20, window_seconds=3600):
        message = "You've sent a lot of invites. Please wait a while before sending more."
        if _wants_json():
            return jsonify(errors=[message]), 429
        flash(message, "error")
        return _invites_back(activity_id)
    errors, invitation = InvitationService.invite_account(
        activity_id, flask_login.current_user, request.form.get("user_id"))
    if errors and NOT_FOUND in errors:
        abort(404)
    if _wants_json():
        return (jsonify(errors=errors), 400) if errors else \
            (jsonify(invited=invitation.invitee.name), 201)
    if errors:
        _flash_all(errors)
    else:
        flash(f"Invite sent to {invitation.invitee.name}.", "success")
    return _invites_back(activity_id)


@bp.route("/activity/<activity_id>/invites/<invitation_id>/revoke", methods=["POST"])
@flask_login.login_required
def revoke_invite(activity_id, invitation_id):
    errors, _ = InvitationService.revoke(activity_id, flask_login.current_user, invitation_id)
    if errors and NOT_FOUND in errors:
        abort(404)
    if errors:
        _flash_all(errors)
    else:
        flash("Invite cancelled.", "success")
    return _invites_back(activity_id)


# FR-PE-011 the shareable link: create (or replace) it, or turn it off.
@bp.route("/activity/<activity_id>/invite_link", methods=["POST"])
@flask_login.login_required
def invite_link(activity_id):
    action = request.form.get("action")
    if action not in ("create", "disable"):
        abort(400)
    max_uses = request.form.get("max_uses", type=int)
    errors, _ = InvitationService.set_link(
        activity_id, flask_login.current_user, action, max_uses=max_uses)
    if errors and NOT_FOUND in errors:
        abort(404)
    if errors:
        _flash_all(errors)
    else:
        flash("Invite link ready." if action == "create" else "Invite link turned off.",
              "success")
    return _invites_back(activity_id)


# FR-PE-011 the invite landing page. Public (auth.PUBLIC_ENDPOINTS), because
# the person opening it may not have an account yet: they are sent to sign up
# or log in with the token kept in the session, and main.index brings them
# back here afterwards. Showing the page never uses the invite -- link
# previews in chat apps fetch it -- only the Join button's POST does.
@bp.route("/invite/<token>")
def invite(token):
    from . import auth

    user = flask_login.current_user
    if not user.is_authenticated:
        session["pending_invite"] = token
        if auth._clerk_session_may_exist() and auth._may_refresh():
            return redirect(url_for("auth.refresh", next=request.path))
        flash("You've been invited to an activity. Sign up or log in to join it.")
        return redirect(url_for("auth.signup"))
    if not user.email_verified or not user.profile_complete:
        # The gate on main.index sends them through verification and the
        # rest of sign-up first, then index returns them here.
        session["pending_invite"] = token
        return redirect(url_for("main.index"))

    found = InvitationService.lookup(token, user)
    activity = found.invitation.activity if found.invitation and not found.error else None
    already_in = activity is not None and _role_in(activity, user) is not None
    return render_template("main/invite.html", token=token, error=found.error,
                           invitation=found.invitation if activity else None,
                           activity=activity, already_in=already_in)


@bp.route("/invite/<token>/accept", methods=["POST"])
@flask_login.login_required
def accept_invite(token):
    errors, result = InvitationService.accept(token, flask_login.current_user)
    if errors:
        _flash_all(errors)
        return redirect(url_for("main.invite", token=token))
    activity, outcome = result
    flash("You're in!" if outcome == JOINED
          else "The activity is full, so you're on the waitlist.", "success")
    return redirect(url_for("main.activity", activity_id=activity.id))

# FR-PE-011 the invitee says no to a personal invite. From the
# notifications tab (next=notifications) it goes back there.
@bp.route("/invite/<token>/decline", methods=["POST"])
@flask_login.login_required
def decline_invite(token):
    errors, _ = InvitationService.decline(token, flask_login.current_user)
    if errors:
        _flash_all(errors)
        return redirect(url_for("main.invite", token=token))
    flash("Invite declined.", "success")
    if request.form.get("next") == "notifications":
        return redirect(url_for("main.notifications"))
    return redirect(url_for("main.index"))

# --- EXT-CAL-001 to 003 the activity calendar --------------------------------

def _wants_json():
    return request.accept_mimetypes.best == "application/json"


def _calendar(activity_id, **args):
    return redirect(url_for("main.activity", activity_id=activity_id,
                            _anchor="calendar", **args))


# EXT-CAL-001 add a planning event, Admin and Editors; EXT-CAL-002 it then
# appears in every member's calendar feed.
@bp.route("/activity/<activity_id>/calendar/events", methods=["POST"])
@flask_login.login_required
def add_calendar_event(activity_id):
    form = request.form
    errors, event = CalendarService.add_event(
        activity_id, flask_login.current_user, form.get("title"),
        form.get("start_at"), form.get("end_at"), form.get("notes"), form.get("location"))
    if errors and NOT_FOUND in errors:
        abort(404)
    # js/calendar.js asks for JSON, then re-fetches the panel in place.
    if _wants_json():
        if errors:
            return jsonify(errors=errors), 400
        return jsonify(month=event.start_at.strftime("%Y-%m")), 201
    if errors:
        _flash_all(errors)
        return _calendar(activity_id, new_title=form.get("title", ""),
                         new_start=form.get("start_at", ""), new_end=form.get("end_at", ""),
                         new_notes=form.get("notes", ""),
                         new_location=form.get("location", ""))

    flash("Added to the calendar.", "success")
    return _calendar(activity_id, month=event.start_at.strftime("%Y-%m"))


@bp.route("/activity/<activity_id>/calendar/events/<event_id>/delete", methods=["POST"])
@flask_login.login_required
def delete_calendar_event(activity_id, event_id):
    errors, _ = CalendarService.delete_event(activity_id, flask_login.current_user, event_id)
    if errors and NOT_FOUND in errors:
        abort(404)
    if _wants_json():
        return (jsonify(errors=errors), 400) if errors else (jsonify(ok=True), 200)
    if errors:
        _flash_all(errors)
    else:
        flash("Removed from the calendar.", "success")
    return _calendar(activity_id)


# EXT-CAL-001 the calendar panel on its own, for js/calendar.js: changing
# month, or showing an event just added, swaps this in without a reload.
# Members only, like the panel on the page (FR-MESS-004's rule).
@bp.route("/activity/<activity_id>/calendar/panel")
@flask_login.login_required
def calendar_panel(activity_id):
    activity = _visible_activity_or_404(activity_id)
    role = _role_in(activity, flask_login.current_user)
    if not RolePolicy.can(role, "view"):
        abort(403)
    return render_template(
        "main/_calendar_panel.html",
        activity=activity,
        month_view=CalendarService.month(activity, request.args.get("month")),
        new_event=None,
        can=lambda action: RolePolicy.can(role, action),
        terminal=ActivityStatusMachine.is_terminal(activity.status),
    )


# EXT-CAL-002 one activity as a download, for adding it to a calendar app
# straight away. Planning events only for members, as on the page.
@bp.route("/activity/<activity_id>/calendar.ics")
@flask_login.login_required
def activity_ics(activity_id):
    activity = _visible_activity_or_404(activity_id)
    member = RolePolicy.can(_role_in(activity, flask_login.current_user), "view")
    response = make_response(CalendarFeed.for_activity(activity, include_planning=member))
    response.mimetype = "text/calendar"
    response.headers["Content-Disposition"] = 'attachment; filename="activity.ics"'
    return response


# EXT-CAL-002 the subscription feed. Public (auth.PUBLIC_ENDPOINTS), because
# calendar apps fetch it with no session: the unguessable token is the
# credential. A wrong or revoked token is a 404, like a missing activity.
@bp.route("/calendar/<provider_id>/<token>.ics")
def calendar_feed(provider_id, token):
    user = CalendarFeed.user_for(provider_id, token)
    if user is None:
        abort(404)
    response = make_response(CalendarFeed.for_user(user))
    response.mimetype = "text/calendar"
    response.headers["Content-Disposition"] = 'inline; filename="roammate.ics"'
    response.headers["Cache-Control"] = "private, max-age=300"
    return response


@bp.route("/settings/calendar")
@flask_login.login_required
def calendar_settings():
    feed_url = CalendarFeed.url(flask_login.current_user)
    links = {}
    if feed_url:
        # webcal:// makes Apple Calendar and Outlook offer to subscribe;
        # Google takes the same URL through its "add by URL" page.
        webcal = "webcal://" + feed_url.split("://", 1)[1]
        links = {"webcal": webcal,
                 "google": "https://calendar.google.com/calendar/r?cid=" + quote(webcal, safe="")}
    # Google and Outlook fetch the feed from their own servers, which cannot
    # reach a dev server on this machine.
    local = request.host.split(":")[0] in ("localhost", "127.0.0.1")
    return render_template("main/calendar_settings.html", feed_url=feed_url,
                           links=links, local=local)


# EXT-CAL-002 turn the feed on or off, or replace its link.
@bp.route("/settings/calendar", methods=["POST"])
@flask_login.login_required
def calendar_settings_post():
    action = request.form.get("action")
    user = flask_login.current_user
    if action == "enable":
        CalendarFeed.set(user, True)
        flash("Your calendar link is ready.", "success")
    elif action == "reset":
        CalendarFeed.set(user, True, new_link=True)
        flash("New link created. The old one no longer works, so re-subscribe "
              "with this one.", "success")
    elif action == "disable":
        CalendarFeed.set(user, False)
        flash("Calendar link turned off.", "success")
    return redirect(url_for("main.calendar_settings"))


# --- FR-PE-001 to 010 joining, requests and leaving --------------------------

# FR-PE-001 join an OPEN activity, or its waitlist when full (FR-PE-010).
# Eligibility (FR-PE-003 to 009, FR-PROF-009) and the row lock that stops two
# people taking the last seat (NFR-REL-005) are ParticipationService.join's.
@bp.route("/activity/<activity_id>/join", methods=["POST"])
@flask_login.login_required
def join_activity(activity_id):
    errors, outcome = ParticipationService.join(activity_id, flask_login.current_user)
    return _back(activity_id, errors,
                 "You joined the activity!" if outcome == JOINED
                 else "The activity is full, so you are on the waitlist.")


# FR-PE-010 give up a place on the waitlist.
@bp.route("/activity/<activity_id>/leave_waitlist", methods=["POST"])
@flask_login.login_required
def leave_waitlist(activity_id):
    errors, _ = ParticipationService.leave_waitlist(activity_id, flask_login.current_user)
    return _back(activity_id, errors, "You left the waitlist.")


# FR-PE-002 request to join an APPROVAL_REQUIRED activity, with an optional
# message to the Admin and Editors.
@bp.route("/activity/<activity_id>/request_join", methods=["POST"])
@flask_login.login_required
def request_join_activity(activity_id):
    errors, _ = ParticipationService.request_to_join(
        activity_id, flask_login.current_user, request.form.get("request_message"))
    return _back(activity_id, errors, "Your request was sent.")


# FR-PE-002 approve or deny, Admin and Editor only (FR-ACE-007); eligibility
# is re-checked at approval time.
@bp.route("/activity/<activity_id>/update_join_request/<request_id>", methods=["POST"])
@flask_login.login_required
def update_join_request(activity_id, request_id):
    approve = request.form.get("approval_status") == "approve"
    errors, _ = ParticipationService.decide_request(
        activity_id, flask_login.current_user, request_id, approve)
    return _back(activity_id, errors, "Request approved." if approve else "Request denied.")


# FR-PE-002 supporting route: withdraw one's own pending request.
@bp.route("/activity/<activity_id>/cancel_join", methods=["POST"])
@flask_login.login_required
def cancel_join_request(activity_id):
    errors, _ = ParticipationService.withdraw_request(activity_id, flask_login.current_user)
    return _back(activity_id, errors, "Your request was withdrawn.")


# FR-PE-006 leave, whatever the role. An Admin with others remaining names a
# successor (FR-ACE-007); the last member leaving cancels the activity; a
# freed seat is filled from the waitlist (FR-PE-010). The template asks for
# confirmation first (NFR-REL-002).
@bp.route("/activity/<activity_id>/leave", methods=["POST"])
@flask_login.login_required
def leave_activity(activity_id):
    errors, result = ParticipationService.leave(
        activity_id, flask_login.current_user,
        successor_id=request.form.get("successor_id") or None)
    if not errors and result.cancelled:
        return _back(activity_id, errors,
                     "You left the activity. Nobody else was in it, so it was cancelled.")
    return _back(activity_id, errors, "You left the activity.")


# --- FR-AD-005 saving for later ----------------------------------------------

# FR-AD-005 save or unsave an activity; FR-PROF-009 another university's
# activity is a 404, from SavedActivityService.
@bp.route("/activity/<activity_id>/save", methods=["POST"])
@flask_login.login_required
def save_activity(activity_id):
    errors, _ = SavedActivityService.save(activity_id, flask_login.current_user)
    return _back(activity_id, errors, "Saved for later.")


@bp.route("/activity/<activity_id>/save", methods=["DELETE"])
@flask_login.login_required
def delete_saved_activity(activity_id):
    errors, _ = SavedActivityService.unsave(activity_id, flask_login.current_user)
    if errors:
        abort(404 if NOT_FOUND in errors else 409)
    return "", 204


# The form version of the DELETE above, since HTML forms cannot send DELETE.
@bp.route("/activity/<activity_id>/unsave", methods=["POST"])
@flask_login.login_required
def unsave_activity(activity_id):
    errors, _ = SavedActivityService.unsave(activity_id, flask_login.current_user)
    return _back(activity_id, errors, "Removed from your saved activities.")


# --- FR-MESS messaging -------------------------------------------------------

# FR-MESS-002 non-empty and 500 characters or fewer; FR-MESS-004 participants
# only; FR-MESS-003 and FR-MESS-005 topics.
# FR-MESS-008 @mentions of other members are recorded and notified
#   (notifications.record_mentions).
# FR-MESS-007 edit and delete are MessageService's (app/messaging.py).
# FR-MESS-009: answers JSON when asked, for the board's script.
@bp.route("/activity/<activity_id>/message", methods=["POST"])
@flask_login.login_required
def new_message(activity_id):
    activity = _visible_activity_or_404(activity_id)
    user = flask_login.current_user
    wants_json = request.accept_mimetypes.best == "application/json"

    # FR-MESS-009: the board's script asks for JSON; a plain form post still
    # gets the flash and redirect.
    def fail(text, status, **redirect_args):
        if wants_json:
            return jsonify(error=text), status
        flash(text, "error")
        return redirect(url_for("main.activity", activity_id=activity_id, **redirect_args))

    # FR-MESS-004: only participants may post.
    if not RolePolicy.can(_role_in(activity, user), "post_message"):
        return fail("Only participants of this activity can post messages.", 403)

    content = request.form.get("message-content", "").strip()
    topic_name = request.form.get("forum_topic", DEFAULT_FORUM_TOPIC).strip()
    new_topic_name = request.form.get("new_forum_topic", "").strip()
    if new_topic_name:
        topic_name = new_topic_name

    # FR-MESS-002: non-empty and within the cap.
    if not content:
        return fail("Message cannot be empty", 400, forum_topic=topic_name)
    if len(content) > model.MAX_MESSAGE_LENGTH:
        return fail(f"Messages are limited to {model.MAX_MESSAGE_LENGTH} characters.",
                    400, forum_topic=topic_name)

    # FR-MESS-005: a new topic is a row, unique per activity, so an empty
    # topic survives and messages cannot leak between topics.
    topic = db.session.execute(
        db.select(model.ForumTopic).where(
            model.ForumTopic.activity_id == activity.id,
            model.ForumTopic.name == topic_name)
    ).scalar_one_or_none()
    if topic is None:
        if not RolePolicy.can(_role_in(activity, user), "create_topic"):
            return fail("You cannot create a topic in this activity.", 403)
        topic = model.ForumTopic(activity_id=activity.id, name=topic_name,
                                 created_by=user.id)
        db.session.add(topic)
        db.session.flush()

    message = model.Message(topic_id=topic.id, author_id=user.id, body=content)
    db.session.add(message)
    # The id is assigned at insert, and the mention events need it.
    db.session.flush()
    record_mentions(message, activity, user)
    db.session.commit()

    if wants_json:
        return jsonify(_message_json(message)), 201

    return redirect(url_for("main.activity", activity_id=activity_id,
                            forum_topic=topic.name))


def _message_json(message):
    """FR-MESS-006 author and timestamp, as the board renders them, plus
    FR-MESS-007's edited and deleted marks. The edit and delete URLs are
    only sent to the author, so the board shows the controls only to them."""
    activity_id = message.topic.activity_id
    data = {
        "id": message.id,
        "author_name": message.author_name,
        "body": message.body,
        "created_at": message.created_at.strftime("%b %d, %I:%M %p"),
        "edited": message.edited_at is not None,
        "deleted": message.is_deleted,
    }
    if message.author_id == flask_login.current_user.id and not message.is_deleted:
        data["edit_url"] = url_for("main.edit_message", activity_id=activity_id,
                                   message_id=message.id)
        data["delete_url"] = url_for("main.delete_message", activity_id=activity_id,
                                     message_id=message.id)
    return data


def _message_change(activity_id, errors, message, success):
    """The reply to an edit or delete: JSON for the board's script, otherwise
    a flash and a return to the message's topic."""
    if errors and NOT_FOUND in errors:
        abort(404)
    if request.accept_mimetypes.best == "application/json":
        if errors:
            return jsonify(error=errors[0]), 400
        return jsonify(_message_json(message))
    if errors:
        _flash_all(errors)
    else:
        flash(success, "success")
    topic = message.topic.name if message is not None else None
    return redirect(url_for("main.activity", activity_id=activity_id, forum_topic=topic))


# FR-MESS-007 edit your own message; it is then marked "edited".
@bp.route("/activity/<activity_id>/messages/<int:message_id>/edit", methods=["POST"])
@flask_login.login_required
def edit_message(activity_id, message_id):
    errors, message = MessageService.edit(
        activity_id, flask_login.current_user, message_id, request.form.get("message-content"))
    if errors:
        message = db.session.get(model.Message, message_id)
    return _message_change(activity_id, errors, message, "Message updated.")


# FR-MESS-007 delete your own message, leaving "Message deleted by author".
# The board's script asks for confirmation first (NFR-REL-002).
@bp.route("/activity/<activity_id>/messages/<int:message_id>/delete", methods=["POST"])
@flask_login.login_required
def delete_message(activity_id, message_id):
    errors, message = MessageService.delete(activity_id, flask_login.current_user, message_id)
    if errors:
        message = db.session.get(model.Message, message_id)
    return _message_change(activity_id, errors, message, "Message deleted.")


# FR-MESS-009 messages newer than "after", for the board's poller.
# FR-MESS-004 is re-checked on every poll, so a member who leaves stops
# receiving messages on their next request.
@bp.route("/activity/<activity_id>/topic/<topic_id>/messages")
@flask_login.login_required
def poll_messages(activity_id, topic_id):
    activity = _visible_activity_or_404(activity_id)
    user = flask_login.current_user

    if not RolePolicy.can(_role_in(activity, user), "view"):
        return jsonify(error="Only participants can read this board."), 403

    topic = db.session.execute(
        db.select(model.ForumTopic).where(
            model.ForumTopic.id == topic_id,
            model.ForumTopic.activity_id == activity.id)
    ).scalar_one_or_none()
    if topic is None:
        abort(404)

    after = request.args.get("after", 0, type=int)

    # FR-MESS-007: besides anything newer than `after`, messages the board
    # already shows but that were edited or deleted since the last poll, so
    # every open board catches up. `since` is the `now` this route sent last
    # time, from the server's clock; the overlap covers a write that was
    # still committing then, and re-sending a change is harmless.
    changed = model.Message.id > after
    try:
        since = datetime.fromisoformat(request.args.get("since", ""))
    except ValueError:
        since = None
    if since is not None:
        since = (since if since.tzinfo else since.replace(tzinfo=timezone.utc)) \
            - POLL_OVERLAP
        changed = db.or_(changed, model.Message.edited_at > since,
                         model.Message.deleted_at > since)

    now = model.utcnow()
    query = db.select(model.Message).where(model.Message.topic_id == topic.id, changed)
    if request.args.get("recent") == "1":
        # Opening a topic in place (js/messages.js): its newest 100, oldest
        # first, rather than the first 100 it ever had.
        newest = db.session.execute(
            query.order_by(model.Message.id.desc()).limit(100)).scalars().all()
        messages = list(reversed(newest))
    else:
        # A busy board catches up over several polls, since `after` advances.
        messages = db.session.execute(
            query.order_by(model.Message.id.asc()).limit(100)).scalars().all()

    return jsonify(messages=[_message_json(m) for m in messages], now=now.isoformat())


POLL_OVERLAP = timedelta(seconds=5)


# --- FR-PROF-005 follows -----------------------------------------------------

# FR-PROF-005 follow a user. A follow on a private account is created as
# PENDING until the owner accepts it (follow_request_accept below).
@bp.route("/follow/<user_id>", methods=["POST"])
@flask_login.login_required
def follow(user_id):
    target = db.get_or_404(model.User, user_id)
    viewer = flask_login.current_user

    # FR-PROF-009: follows do not cross universities.
    if target.university_id != viewer.university_id or target.id == viewer.id:
        from flask import abort
        abort(404)

    if db.session.get(model.Follow, (viewer.id, target.id)) is None:
        db.session.add(model.Follow(
            follower_id=viewer.id, followee_id=target.id,
            status=model.FOLLOW_ACCEPTED if target.account_public else model.FOLLOW_PENDING,
        ))
        db.session.commit()

    return redirect(url_for("main.profile", user_id=user_id))


# FR-PROF-005: the follower and following lists behind the profile page's two
# counts. They answer JSON, not a page, because the profile opens them in a
# modal fetched when the count is clicked; that also keeps one source of truth
# for the membership rules below.
def _follow_list(user_id, count_on, list_side):
    """Accepted follows of `user_id`, as the users on `list_side`.

    `count_on` is the Follow column that equals the profile's owner and
    `list_side` the column holding the other end: followers are the rows whose
    followee is the owner, so the people listed are their followers.
    """
    target = db.get_or_404(model.User, user_id)
    viewer = flask_login.current_user

    # FR-PROF-009: the same university boundary the profile itself applies.
    if target.university_id != viewer.university_id:
        abort(404)

    # FR-PROF-005: on a private account the lists belong to the owner and to
    # the followers it accepted. Everyone else keeps the counts and no names,
    # which is what makes a PENDING follow worth anything.
    if not target.account_public and viewer.id != target.id:
        follow = db.session.get(model.Follow, (viewer.id, target.id))
        if follow is None or follow.status != model.FOLLOW_ACCEPTED:
            return jsonify(private=True, users=[]), 403

    users = db.session.execute(
        db.select(model.User)
        .join(model.Follow, list_side == model.User.id)
        .where(count_on == target.id,
               model.Follow.status == model.FOLLOW_ACCEPTED)
        .order_by(model.User.first_name, model.User.last_name)
    ).scalars().all()

    # NFR-SECU-009: name, year and photo only. Email and birthday never leave
    # the owner's own pages.
    return jsonify(private=False, users=[
        {
            "id": user.id,
            "name": user.name,
            "school_year": user.school_year,
            "photo_url": image_url(user.profile_photo),
            "profile_url": url_for("main.profile", user_id=user.id),
        }
        for user in users
    ])


@bp.route("/profile/<user_id>/followers")
@flask_login.login_required
def user_followers(user_id):
    return _follow_list(user_id, model.Follow.followee_id, model.Follow.follower_id)


@bp.route("/profile/<user_id>/following")
@flask_login.login_required
def user_following(user_id):
    return _follow_list(user_id, model.Follow.follower_id, model.Follow.followee_id)


# FR-PROF-005: the owner of a private account accepts or declines a PENDING
# follow. Accepting makes it ACCEPTED; declining deletes the row, so the
# requester can ask again later. Only the followee can do either, and only to
# a follow that is still pending: anything else is a 404.
def _pending_follow_or_404(follower_id):
    follow_row = db.session.get(model.Follow, (follower_id, flask_login.current_user.id))
    if follow_row is None or follow_row.status != model.FOLLOW_PENDING:
        abort(404)
    return follow_row


@bp.route("/follow-requests/<follower_id>/accept", methods=["POST"])
@flask_login.login_required
def follow_request_accept(follower_id):
    follow_row = _pending_follow_or_404(follower_id)
    follow_row.status = model.FOLLOW_ACCEPTED
    db.session.commit()
    flash(f"{follow_row.follower.name} now follows you.")
    return redirect(url_for("main.profile", user_id=flask_login.current_user.id))


@bp.route("/follow-requests/<follower_id>/decline", methods=["POST"])
@flask_login.login_required
def follow_request_decline(follower_id):
    follow_row = _pending_follow_or_404(follower_id)
    db.session.delete(follow_row)
    db.session.commit()
    flash("Follow request declined.")
    return redirect(url_for("main.profile", user_id=flask_login.current_user.id))


# FR-PROF-005 unfollow a user, or cancel a follow request still PENDING:
# either way the row goes.
@bp.route("/unfollow/<user_id>", methods=["POST"])
@flask_login.login_required
def unfollow(user_id):
    viewer = flask_login.current_user
    follow_row = db.session.get(model.Follow, (viewer.id, user_id))
    if follow_row is not None:
        db.session.delete(follow_row)
        db.session.commit()
    return redirect(url_for("main.profile", user_id=user_id))



# --- FR-AD-002, FR-AD-003 browse ---------------------------------------------

# FR-AD-002 browse with filters; FR-AD-003 age eligibility computed from the
# viewer's birthday.
# Filters on meeting point and destination are beyond FR-AD-002; they are
#   kept, and belong in the SRS.
# FR-AD-006 infinite scroll, as on the home feed (index).
@bp.route("/browse_activities")
@flask_login.login_required
def browse_activities():
    user = flask_login.current_user

    # FR-PROF-009 / NFR-SECU-010: applied first and unconditionally.
    activities_query = _university_scoped(db.select(model.Activity))

    # FR-AD-002: "Only joinable activities should be shown" -- not full, not
    # closed, and nothing EligibilityChecker would refuse this viewer (age,
    # school year, gender preference, already a member).
    activities_query = activities_query.where(*joinable_by(user))

    type_id = request.args.get("type_id", type=int)
    if type_id:
        activities_query = activities_query.where(model.Activity.type_id == type_id)

    max_budget = request.args.get("max_budget", type=float)
    if max_budget:
        activities_query = activities_query.where(model.Activity.budget <= max_budget)

    # FR-AD-002 school-year range: activities limited to years inside it. An
    # unset bound on the activity is the first or last year, so an activity
    # open to everyone matches only the full range.
    min_year, max_year = request.args.get("min_year"), request.args.get("max_year")
    if min_year in SCHOOL_YEARS and SCHOOL_YEARS.index(min_year) > 0:
        activities_query = activities_query.where(
            model.Activity.min_year.in_(SCHOOL_YEARS[SCHOOL_YEARS.index(min_year):]))
    if max_year in SCHOOL_YEARS and SCHOOL_YEARS.index(max_year) < len(SCHOOL_YEARS) - 1:
        activities_query = activities_query.where(
            model.Activity.max_year.in_(SCHOOL_YEARS[:SCHOOL_YEARS.index(max_year) + 1]))

    start_date = request.args.get("start_date")
    if start_date:
        activities_query = activities_query.where(model.Activity.start_at >= start_date)

    end_date = request.args.get("end_date")
    if end_date:
        activities_query = activities_query.where(model.Activity.end_at <= end_date)

    origin = request.args.get("origin")
    if origin:
        activities_query = activities_query.where(
            model.Activity.meeting_point.ilike(f"%{origin}%"))
        #referenced ChatGPT for 'ilike', which compares with case insensitive values

    destination = request.args.get("destination")
    if destination:
        activities_query = activities_query.where(
            model.Activity.destinations.any(
                model.ActivityDestination.text.ilike(f"%{destination}%")))

    activities, next_url = _paged(activities_query, BROWSE_PAGE_SIZE)

    # EXT-CAL-003: flag clashes with the viewer's other plans, and drop them
    # if asked. Dropped after paging, so a page can come back short (even
    # empty) with more after it; the cursor is the last row read, not shown.
    conflicts = _conflicts_for(activities)
    hide_conflicts = request.args.get("hide_conflicts") == "1"
    if hide_conflicts:
        activities = [a for a in activities if a.id not in conflicts]

    if request.args.get("partial") == "1":
        return _card_page(activities, next_url, conflicts)
    return render_template("main/browse_activities.html", activities=activities,
                           next_url=next_url,
                           activity_types=activity_types.all_types(), filters=request.args,
                           school_years=SCHOOL_YEARS,
                           conflicts=conflicts, hide_conflicts=hide_conflicts)

# --- Notifications -----------------------------------------------------------

# The design's notification event table, in-app half: what happened that
# concerns the viewer, newest first. Opening the tab marks everything read;
# what was unread on arrival stays highlighted for this one view.
@bp.route("/notifications")
@flask_login.login_required
def notifications():
    user = flask_login.current_user
    items = NotificationService.recent(user)
    rows = [(n, *describe(n), n.read_at is None) for n in items]
    if any(unread for *_, unread in rows):
        NotificationService.mark_all_read(user)
    return render_template("main/notifications.html", rows=rows,
                           answerable=_answerable_invites(items, user))


def _answerable_invites(items, user):
    """FR-PE-011: {notification id: invite token} for invite notifications
    the viewer can still accept or decline in place."""
    answerable = {}
    for notification in items:
        if notification.type != INVITED:
            continue
        invitation = db.session.get(model.Invitation,
                                    (notification.payload or {}).get("invitation_id") or "")
        if invitation is None or invitation.kind not in model.PERSONAL_INVITE_KINDS:
            continue
        token = token_for(invitation)
        found = InvitationService.lookup(token, user)
        if not found.error and _role_in(invitation.activity, user) is None:
            answerable[notification.id] = token
    return answerable


# FR-PROF-006 followed users prioritized; FR-AD-001 personalized feed.
@bp.route("/feed")
@flask_login.login_required
def feed():
    items = FeedService.for_user(flask_login.current_user, limit=40)
    conflicts = _conflicts_for([item.activity for item in items])
    return render_template("main/feed.html", items=items, conflicts=conflicts)
