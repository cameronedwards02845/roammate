"""Orchestration for registration, login, logout, deletion and export.

The controller in auth.py stays thin: it reads the request, calls one of
these services, and turns the result into a response.
"""


import sqlalchemy
from flask import current_app, g, has_app_context

from . import db
from . import model
from . import providers
from .sessions import SessionManager
from .validators import RegistrationValidator


def _scope_connection(connection, provider_user_id):
    """Set the RLS identity GUC on one connection's current transaction.

    `local=true` scopes it to that transaction, which is what makes it safe
    over Neon's pooled endpoint: a session-level SET would leak to whichever
    client PgBouncer hands the connection to next.

    Bound as a parameter -- `SET` cannot take one, which is why this uses
    set_config() rather than string-building a SET statement.
    """
    if connection.dialect.name != "postgresql":
        return                           # SQLite has no row-level security
    connection.execute(
        db.text("SELECT set_config('app.auth_provider_id', :sub, true)"),
        {"sub": provider_user_id},
    )


@sqlalchemy.event.listens_for(db.session, "after_begin")
def _scope_every_transaction(_session, _transaction, connection):
    """Re-apply the RLS identity at the start of every transaction.

    Because the GUC is transaction-local, a commit discards it -- and a
    request commits more than once: sync_from_provider commits the synced
    identity, then anything that reads afterwards runs in a fresh transaction.
    Applying the scope once per request left those later transactions
    unscoped, so the policies in migration fa7678e08668 matched no rows and
    the requester's own row became invisible to them. The first symptom was an
    ObjectDeletedError the moment Flask-SQLAlchemy refreshed an attribute that
    the commit had expired.

    Setting it per transaction instead keeps the scope in force for the whole
    request without ever widening it beyond one transaction.
    """
    if not has_app_context():
        return                           # CLI and migrations are not requests
    provider_user_id = g.get("auth_provider_id")
    if provider_user_id:
        _scope_connection(connection, provider_user_id)


class AuthService:
    """Registration, sign-in and sign-out on top of the Clerk adapter."""

    @staticmethod
    def _apply_university_scope(provider_user_id):
        """Publish the verified identity to PostgreSQL for row-level security.

        NFR-SECU-010: the policies added in migration 4de96d5e2e95 resolve the
        requester's university from this setting, so no query can return
        another university's rows even if it forgets _university_scoped().

        The value is the Clerk `sub` from an already-verified token. It is
        remembered on `g` rather than applied once here, because the setting
        is transaction-scoped and a request makes several transactions; see
        _scope_every_transaction for why that matters.
        """
        g.auth_provider_id = provider_user_id
        # A transaction may already be open from an earlier query in this
        # request, in which case _scope_every_transaction has come and gone
        # without the identity; scope that one here. Every later transaction
        # the request opens is the listener's job.
        _scope_connection(db.session.connection(), provider_user_id)

    @staticmethod
    def user_from_request(flask_request):
        """Resolve the request's Clerk session to our own User row.

        Called once per request by the Flask-Login request loader, so this is
        the single place identity enters the application. Returns None when
        the request carries no valid Clerk session.
        """
        payload = SessionManager.identify(flask_request)
        if not payload or not payload.get("sub"):
            return None

        # Before the first query, so the lookup itself is scoped.
        AuthService._apply_university_scope(payload["sub"])

        user = AuthService.sync_from_provider(payload["sub"])
        if user is None:
            return None

        SessionManager.remember_context(user, payload)
        return user

    @staticmethod
    def sync_from_provider(provider_user_id):
        """Find or create the local row for a Clerk identity.

        Registration step 1 (email, names, password, confirmation) happens in
        Clerk's own sign-up component, so the first time we see a verified
        session we create the profile row and let step 2 fill in the rest.
        """
        query = db.select(model.User).where(
            model.User.auth_provider_id == provider_user_id)
        user = db.session.execute(query).scalar_one_or_none()

        try:
            identity = providers.CLERK.fetch_identity(provider_user_id)
        except providers.ProviderUnavailable:
            return user
        except Exception as error:
            # A Clerk outage should not log out everyone who already has a row.
            current_app.logger.warning(
                "Could not fetch Clerk user %s: %s", provider_user_id, error)
            return user

        if identity is None:
            return user

        if user is None:
            # FR-AUTH-004: another row may already hold this address if the
            # same person signed up twice through different Clerk methods.
            existing = db.session.execute(
                db.select(model.User).where(model.User.email == identity["email"])
            ).scalar_one_or_none()
            if existing is not None:
                existing.auth_provider_id = provider_user_id
                user = existing
            else:
                user = model.User(
                    auth_provider_id=provider_user_id,
                    email=identity["email"],
                    first_name=identity["first_name"],
                    last_name=identity["last_name"],
                    email_verified=identity["email_verified"],
                    # FR-AUTH-012: null means the system-wide default photo.
                    profile_photo_key=None,
                )
                db.session.add(user)

        # Clerk is the authority on these three; mirror them every time.
        user.email = identity["email"]
        user.email_verified = identity["email_verified"]
        if identity["first_name"]:
            user.first_name = identity["first_name"]
        if identity["last_name"]:
            user.last_name = identity["last_name"]

        db.session.commit()
        return user

    @staticmethod
    def complete_profile(user, gender, school_year, university,
                         birthday_raw, description, profile_pic_filename=None):
        """Registration step 2 (FR-AUTH-001). Returns (errors, user)."""
        errors, birthday, resolved_university = RegistrationValidator.validate_profile(
            gender, school_year, university, birthday_raw, description
        )
        if errors:
            return errors, None

        user.gender = gender
        user.school_year = school_year
        user.university_id = resolved_university.id
        user.birthday = birthday
        user.description = description or ""
        if profile_pic_filename:
            user.profile_photo_key = profile_pic_filename

        db.session.commit()
        return [], user

    @staticmethod
    def logout():
        """FR-AUTH-009."""
        SessionManager.end()


class AccountDeletionService:
    """FR-AUTH-017 deletion half.

    The design doc's retention rules: deletion removes the user's profile,
    follows, preferences, links, saved activities and notifications, and sets
    author_id to null on their messages -- which is how messages survive under
    the "Deleted user" placeholder (model.Message.author_name). Those cascades
    are declared on the schema, so one row delete carries them out.

    The Clerk identity is deleted first, because that is where the credentials
    and personal data actually live.
    """

    @staticmethod
    def delete(user):
        """Returns (errors, deleted)."""
        errors = AccountDeletionService._leave_activities(user)
        if errors:
            return errors, False

        provider_user_id = user.auth_provider_id
        try:
            providers.CLERK.delete_identity(provider_user_id)
        except providers.ProviderUnavailable:
            # Undo the uncommitted leaves, so the user keeps every activity.
            db.session.rollback()
            return ["Account deletion is unavailable right now. Please try again later."], False
        except Exception as error:
            # Removing our row while the Clerk identity survives would let the
            # user sign back in to a hollow account, so refuse instead.
            db.session.rollback()
            current_app.logger.error("Clerk deletion failed for %s: %s", provider_user_id, error)
            return ["Could not delete your account. Please try again later."], False

        # The profile photo is the user's own data; activity images they
        # uploaded stay with the activity (StoredImage.uploaded_by is nulled).
        from .images import ImageService
        ImageService.discard(user.profile_photo_key)
        db.session.delete(user)
        db.session.commit()
        SessionManager.end()
        return [], True

    @staticmethod
    def _leave_activities(user):
        """Leave every activity so FR-ACE-007 admin succession runs.

        Returns a list of errors. The leaves are not committed here: delete()
        commits them with the user's removal, or rolls them back if Clerk
        refuses, so a failed deletion leaves every activity as it was.
        """
        from .participation import ParticipationService

        errors = ParticipationService.leave_all(user)
        if errors:
            db.session.rollback()
        return errors


class DataExportService:
    """FR-AUTH-017 export half: the user's own data as structured JSON."""

    @staticmethod
    def export(user):
        # NFR-SECU-009 does not apply here: this is the owner's own data,
        # which is the whole point of FR-AUTH-017.
        data = {
            "exported_at": model.utcnow().isoformat(),
            "profile": {
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "gender": user.gender,
                "school_year": user.school_year,
                "university": user.university_name,
                "birthday": user.birthday.isoformat() if user.birthday else None,
                "age": user.age,
                "description": user.description,
                "profile_photo": user.profile_photo,
                "account_public": user.account_public,
                "email_verified": user.email_verified,
                "created_at": user.created_at.isoformat() if user.created_at else None,
            },
            # The design's DataExportService: profile, follows, memberships
            # and messages.
            "follows": {
                "following": [
                    {"user": follow.followee.name, "status": follow.status,
                     "since": follow.created_at.isoformat()}
                    for follow in user.following
                ],
                "followers": [
                    {"user": follow.follower.name, "status": follow.status,
                     "since": follow.created_at.isoformat()}
                    for follow in user.followers
                ],
            },
            "saved_activities": [
                {"activity_id": saved.activity_id, "title": saved.activity.title,
                 "since": saved.created_at.isoformat()}
                for saved in user.saved_activities
            ],
            "memberships": [
                {"activity": membership.activity.title, "role": membership.role,
                 "joined_at": membership.joined_at.isoformat()}
                for membership in user.memberships
            ],
            "messages": [
                {"activity": message.topic.activity.title, "topic": message.topic.name,
                 "body": message.body, "created_at": message.created_at.isoformat(),
                 "deleted": message.is_deleted}
                for message in user.messages
            ],
            # EXT-CAL: the calendar feed setting and the planning events they
            # created. The feed URL itself is left out: it is a credential.
            "calendar": {
                "feed_enabled": bool(user.preference and user.preference.calendar_feed_enabled),
                "events_created": [
                    {"activity": event.activity.title, "title": event.title,
                     "start_at": event.start_at.isoformat(), "end_at": event.end_at.isoformat(),
                     "notes": event.notes, "location": event.location}
                    for event in db.session.execute(
                        db.select(model.CalendarEvent)
                        .where(model.CalendarEvent.created_by == user.id)
                    ).scalars()
                ],
            },
        }
        return data
