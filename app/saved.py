"""SavedActivityService: activities a user keeps for later (FR-AD-005).

Saving is a private bookmark: it takes no seat, tells nobody, and needs no
eligibility, so someone can save an activity that is full or not open to them
yet. Only university scoping applies (FR-PROF-009).

Row-level security scopes saved_activities by the activity's university, not
by user, so every query here must filter on user_id itself.

CONVENTIONS match app/activities.py: save and unsave return (errors, result)
and commit once. Both are idempotent, so a double click is not an error.
"""

from datetime import datetime

from . import db
from . import model
from .activities import NOT_FOUND, ActivityService
from .activity_rules import ActivityStatusMachine
from .scheduling import zone


class SavedActivityService:

    @staticmethod
    def is_saved(activity_id, user):
        return db.session.get(model.SavedActivity, (user.id, activity_id)) is not None

    @staticmethod
    def save(activity_id, user):
        """Returns (errors, activity)."""
        activity = ActivityService.get_visible(activity_id, user)
        if activity is None:
            return ActivityService._fail([NOT_FOUND])

        if not SavedActivityService.is_saved(activity_id, user):
            db.session.add(model.SavedActivity(user_id=user.id, activity_id=activity_id))
            errors = ActivityService._commit()
            # Losing a race to another click of the same button is a success.
            if errors and not SavedActivityService.is_saved(activity_id, user):
                return errors, None
        return [], activity

    @staticmethod
    def unsave(activity_id, user):
        """Returns (errors, activity)."""
        activity = ActivityService.get_visible(activity_id, user)
        if activity is None:
            return ActivityService._fail([NOT_FOUND])

        db.session.execute(
            db.delete(model.SavedActivity).where(
                model.SavedActivity.user_id == user.id,
                model.SavedActivity.activity_id == activity_id))
        errors = ActivityService._commit()
        return (errors, None) if errors else ([], activity)

    @staticmethod
    def for_user(user):
        """The user's saved activities still worth acting on, soonest first.

        Leaves out activities that have ended, been cancelled or been
        finalized, and those the user is already in (they are under "Your
        activities"). The rows stay, so leaving an activity brings it back.
        """
        # Activity times are stored as wall-clock times; see app/scheduling.py.
        now = datetime.now(zone()).replace(tzinfo=None)
        a = model.Activity
        return db.session.execute(
            db.select(a)
            .join(model.SavedActivity, model.SavedActivity.activity_id == a.id)
            .where(model.SavedActivity.user_id == user.id,
                   # FR-PROF-009: checked on read too, not only when saving.
                   a.university_id == user.university_id,
                   a.status.not_in(ActivityStatusMachine.TERMINAL),
                   a.end_at >= now,
                   ~db.exists().where(model.ActivityMembership.activity_id == a.id,
                                      model.ActivityMembership.user_id == user.id))
            .order_by(a.start_at)
        ).scalars().all()
