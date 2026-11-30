"""Activity calendars, and getting them into people's own calendar apps.

REQUIREMENTS TRACEABILITY
None of this is in the SRS; it extends it. Each feature carries an EXT-CAL
tag so it can be traced with grep the way FR- and NFR- tags are:

  EXT-CAL-001  Each activity has a calendar showing its main event plus
               planning events that the Admin and Editors add.
  EXT-CAL-002  Those events reach the user's own calendar app: a private
               subscription feed of every activity they are in, and a
               one-off .ics download per activity.
  EXT-CAL-003  Activity cards flag a clash with the viewer's other plans in
               RoamMate, and browse can hide clashing activities.

DESIGN
  - A feed, not an API integration. Google, Apple and Outlook all subscribe
    to an iCalendar URL, so there is no OAuth, no Google Cloud project and no
    consent-screen verification, and it works with every calendar app. The
    price is freshness: Google refreshes a subscribed calendar every few
    hours, which is why each activity also offers an instant download.
  - The feed URL is the credential, since calendar apps fetch it without a
    session. Its token is an HMAC of the user and a version number, so
    nothing secret is stored and bumping the version revokes old links.
  - Clashes are checked against what RoamMate already knows -- the
    activities you are in and their planning events -- so they cost no
    external call and are always current.

CONVENTIONS match app/activities.py: public methods return (errors, result),
an activity outside the viewer's university is [NOT_FOUND], and methods that
write commit once.

GAP (EXT-CAL-001): one CALENDAR_TIMEZONE for the whole deployment, the same
  limitation activity times already have. Per-university zones need a
  University.timezone column.
"""

import calendar as stdlib_calendar
import hashlib
import hmac
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import current_app, url_for

from . import db
from . import ics
from . import model
from .activities import NOT_FOUND, ActivityService
from .activity_rules import CANCELLED, ActivityStatusMachine

_FORM_DATETIME = "%Y-%m-%dT%H:%M"

MAX_TITLE_LENGTH = 200
MAX_LOCATION_LENGTH = 300
MAX_EVENT_LENGTH = timedelta(days=14)

# EXT-CAL-002: how far back the feed reaches, so last weekend's trip is still
# in your calendar but last year's are not re-sent on every refresh.
FEED_HISTORY = timedelta(days=30)


def zone():
    return ZoneInfo(current_app.config["CALENDAR_TIMEZONE"])


def _naive(moment):
    """Stored times come back naive from SQLite and aware from PostgreSQL;
    both are wall-clock, so compare them without the zone."""
    return moment.replace(tzinfo=None)


def _now():
    return datetime.now(zone()).replace(tzinfo=None)


def _overlaps(a_start, a_end, b_start, b_end):
    """Half-open: an event ending at 3pm does not clash with one starting then."""
    return a_start < b_end and b_start < a_end


def preference(user):
    """The user's preferences, or unsaved defaults when they have none."""
    return user.preference or model.UserPreference(
        user_id=user.id, calendar_feed_enabled=False, calendar_feed_version=0)


def _commitments(user, now):
    """[(start, end, activity_id, title)] for everything the user has signed up
    to that has not ended: the activities they are in, and those activities'
    planning events. Cancelled activities do not count.

    `title` is what a clash flag names, so a planning event says which
    activity it belongs to: an event called "test" in an activity called
    "test" otherwise reads as nonsense. `kind` is "main" or "event"."""
    activities = db.session.execute(
        db.select(model.Activity)
        .join(model.ActivityMembership)
        .where(model.ActivityMembership.user_id == user.id,
               model.Activity.status != CANCELLED)
    ).scalars().all()

    blocks = []
    for activity in activities:
        for item in CalendarService.items(activity):
            if item.end > now:
                title = (activity.title if item.kind == "main"
                         else f"“{item.title}” (planning event in {activity.title})")
                blocks.append((item.start, item.end, activity.id, title,
                               item.kind, activity.title))
    return blocks


# --- EXT-CAL-001 the activity calendar -----------------------------------

CalendarItem = namedtuple("CalendarItem", "kind title start end event")
Day = namedtuple("Day", "date in_month today past items")
MonthView = namedtuple("MonthView", "label weeks previous next")
NewEvent = namedtuple("NewEvent", "title start_at end_at notes location")


def _parse(value):
    try:
        return datetime.strptime((value or "").strip(), _FORM_DATETIME)
    except ValueError:
        return None


def _month_arg(year, month):
    return f"{year:04d}-{month:02d}"


class CalendarService:

    @staticmethod
    def items(activity):
        """The main event and every planning event, in start order."""
        main = CalendarItem("main", activity.title, _naive(activity.start_at),
                            _naive(activity.end_at), None)
        planned = [CalendarItem("event", event.title, _naive(event.start_at),
                                _naive(event.end_at), event)
                   for event in activity.calendar_events]
        return sorted([main, *planned], key=lambda item: item.start)

    @staticmethod
    def month(activity, month_arg=None, today=None):
        """A month grid for the activity's calendar, Sunday first.

        Defaults to the month the activity starts in, so the main event is on
        screen when the page opens.
        """
        today = today or _now().date()
        try:
            year, month = (int(part) for part in (month_arg or "").split("-"))
            date(year, month, 1)
        except ValueError:
            start = _naive(activity.start_at)
            year, month = start.year, start.month

        items = CalendarService.items(activity)

        def on(day):
            found = []
            for item in items:
                # An event ending exactly at midnight does not spill into
                # the next day.
                last = (item.end - timedelta(microseconds=1)).date()
                if item.start.date() <= day <= max(last, item.start.date()):
                    found.append(item)
            return found

        weeks = [
            [Day(day, day.month == month, day == today, day < today, on(day)) for day in week]
            for week in stdlib_calendar.Calendar(firstweekday=6).monthdatescalendar(year, month)
        ]
        previous = (year - 1, 12) if month == 1 else (year, month - 1)
        following = (year + 1, 1) if month == 12 else (year, month + 1)
        return MonthView(
            label=date(year, month, 1).strftime("%B %Y"),
            weeks=weeks,
            previous=_month_arg(*previous),
            next=_month_arg(*following),
        )

    @staticmethod
    def _validate(title, start_raw, end_raw, notes, location, now):
        errors = []
        title = (title or "").strip()
        notes = (notes or "").strip() or None
        location = (location or "").strip() or None
        start, end = _parse(start_raw), _parse(end_raw)

        if not title:
            errors.append("Give the event a title.")
        elif len(title) > MAX_TITLE_LENGTH:
            errors.append(f"Event titles are limited to {MAX_TITLE_LENGTH} characters.")
        if notes and len(notes) > model.MAX_DESCRIPTION_LENGTH:
            errors.append(f"Notes are limited to {model.MAX_DESCRIPTION_LENGTH} characters.")
        if location and len(location) > MAX_LOCATION_LENGTH:
            errors.append(f"Locations are limited to {MAX_LOCATION_LENGTH} characters.")
        if start is None or end is None:
            errors.append("Give the event a start and an end time.")
        elif end <= start:
            errors.append("The event has to end after it starts.")
        elif end - start > MAX_EVENT_LENGTH:
            errors.append("Events can be at most 14 days long.")
        elif end < now:
            errors.append("That event would already be over.")
        return errors, NewEvent(title, start, end, notes, location)

    @staticmethod
    def add_event(activity_id, actor, title, start_at, end_at, notes=None, location=None,
                  now=None):
        """EXT-CAL-001 add a planning event, Admin and Editors only."""
        activity = ActivityService.get_visible(activity_id, actor, lock=True)
        if activity is None:
            return ActivityService._fail([NOT_FOUND])

        errors = ActivityService._require(activity, actor, "schedule_event")
        if not errors and ActivityStatusMachine.is_terminal(activity.status):
            errors = ["This activity is over, so its calendar can no longer change."]
        if not errors:
            errors, values = CalendarService._validate(
                title, start_at, end_at, notes, location, now or _now())
        if errors:
            return ActivityService._fail(errors)

        event = model.CalendarEvent(
            activity_id=activity.id, created_by=actor.id, title=values.title,
            notes=values.notes, location=values.location,
            start_at=values.start_at, end_at=values.end_at)
        db.session.add(event)
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], event)

    @staticmethod
    def delete_event(activity_id, actor, event_id):
        activity = ActivityService.get_visible(activity_id, actor, lock=True)
        if activity is None:
            return ActivityService._fail([NOT_FOUND])

        event = db.session.get(model.CalendarEvent, event_id)
        if event is None or event.activity_id != activity.id:
            return ActivityService._fail([NOT_FOUND])

        errors = ActivityService._require(activity, actor, "schedule_event")
        if errors:
            return ActivityService._fail(errors)

        db.session.delete(event)
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], True)


# --- EXT-CAL-002 feeds and downloads --------------------------------------

def _feed_events(activity, include_planning):
    zone_info = zone()

    def aware(moment):
        return _naive(moment).replace(tzinfo=zone_info)

    link = url_for("main.activity", activity_id=activity.id, _external=True)
    events = [ics.FeedEvent(
        uid=f"activity-{activity.id}@roammate",
        start=aware(activity.start_at), end=aware(activity.end_at),
        summary=activity.title, location=activity.meeting_point,
        description=f"{activity.description}\n\n{link}", url=link)]
    if include_planning:
        events += [ics.FeedEvent(
            uid=f"event-{event.id}@roammate",
            start=aware(event.start_at), end=aware(event.end_at),
            summary=f"{event.title} · {activity.title}",
            location=event.location,
            description=f"{event.notes or activity.description}\n\n{link}", url=link)
            for event in activity.calendar_events]
    return events


class CalendarFeed:

    @staticmethod
    def token(user, version):
        key = current_app.config["SECRET_KEY"].encode()
        message = f"calendar-feed:{user.id}:{version}".encode()
        return hmac.new(key, message, hashlib.sha256).hexdigest()[:32]

    @staticmethod
    def url(user):
        """The user's feed URL, or None while the feed is off.

        Keyed by the Clerk user id rather than ours, because that is the
        identity row-level security scopes by, and the feed request arrives
        with no session to supply it (see user_for).
        """
        pref = preference(user)
        if not pref.calendar_feed_enabled:
            return None
        return url_for("main.calendar_feed", provider_id=user.auth_provider_id,
                       token=CalendarFeed.token(user, pref.calendar_feed_version),
                       _external=True)

    @staticmethod
    def set(user, enabled, new_link=False):
        """Turn the feed on or off. Turning it off, or asking for a new link,
        moves to the next version, so every earlier URL stops working."""
        pref = user.preference
        if pref is None:
            pref = model.UserPreference(user_id=user.id, calendar_feed_version=0)
            db.session.add(pref)
        if new_link or (pref.calendar_feed_enabled and not enabled):
            pref.calendar_feed_version = (pref.calendar_feed_version or 0) + 1
        pref.calendar_feed_enabled = enabled
        db.session.commit()
        return [], CalendarFeed.url(user)

    @staticmethod
    def user_for(provider_id, token):
        """The user a feed URL belongs to, or None if it is not a live URL.

        The request has no session, so the identity in the URL is published
        for row-level security first: that lets the lookup see the one user
        it names, and nothing is returned unless the token then checks out.
        """
        from .services import AuthService
        AuthService._apply_university_scope(provider_id)

        user = db.session.execute(
            db.select(model.User).where(model.User.auth_provider_id == provider_id)
        ).scalar_one_or_none()
        if user is None:
            return None
        pref = preference(user)
        expected = CalendarFeed.token(user, pref.calendar_feed_version)
        if not pref.calendar_feed_enabled or not hmac.compare_digest(expected, token):
            return None
        return user

    @staticmethod
    def for_user(user, now=None):
        """Every activity the user is in, with its planning events, as text.

        FEED_HISTORY applies to each event on its own: a planning event added
        after its activity is long over (a reunion, a photo swap) is still in
        the feed while the activity itself has dropped out.
        """
        now = now or _now()
        cutoff = now - FEED_HISTORY
        recent_event = db.exists().where(model.CalendarEvent.activity_id == model.Activity.id,
                                         model.CalendarEvent.end_at >= cutoff)
        activities = db.session.execute(
            db.select(model.Activity)
            .join(model.ActivityMembership)
            .where(model.ActivityMembership.user_id == user.id,
                   model.Activity.status != CANCELLED,
                   db.or_(model.Activity.end_at >= cutoff, recent_event))
            .order_by(model.Activity.start_at)
        ).scalars().all()
        oldest = cutoff.replace(tzinfo=zone())
        events = [event for activity in activities
                  for event in _feed_events(activity, include_planning=True)
                  if event.end >= oldest]
        return ics.render("RoamMate", events, datetime.now(timezone.utc))

    @staticmethod
    def for_activity(activity, include_planning):
        """One activity as a download. Planning events only for members,
        the same rule as the calendar panel."""
        return ics.render(activity.title, _feed_events(activity, include_planning),
                          datetime.now(timezone.utc))


# --- EXT-CAL-003 clashes with your other plans ----------------------------

# EXT-CAL-003: what an activity clashes with, for the flag on its card
# (main/_clash_flag.html): `label` names it, the rest says where it is and
# when, so the flag can explain itself and link to the clashing activity.
# `kind` is "main" for the activity itself, "event" for one of its
# planning events.
Clash = namedtuple("Clash", "label kind activity_id activity_title start end")


class ConflictChecker:

    @staticmethod
    def for_user(user, activities, now=None):
        """{activity id: Clash} for those of `activities` that overlap
        something the user has signed up to.

        An activity never clashes with itself or its own planning events.
        """
        now = now or _now()
        blocks = _commitments(user, now)
        clashes = {}
        for activity in activities:
            start, end = _naive(activity.start_at), _naive(activity.end_at)
            if end <= now:
                continue
            for block_start, block_end, activity_id, title, kind, activity_title in blocks:
                if activity_id != activity.id and _overlaps(block_start, block_end, start, end):
                    clashes[activity.id] = Clash(title, kind, activity_id, activity_title,
                                                 block_start, block_end)
                    break
        return clashes
