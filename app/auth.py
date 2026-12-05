"""AuthController: reads the request, calls a service, renders the result.

Credential handling lives in Clerk, so there are no password form handlers
here. The routes that would own them (/auth/verify-email, /auth/password-change)
remain as the landing pages Clerk returns the user to.
"""

"""File originally handwritten by Adam Abreu, but contains many overwrites and tweaks from Claude Code as a result of our Clerk integration. 
Some revisions from Dylan Hughes as well."""

import json
import os
import time
import uuid
from datetime import date
from urllib.parse import urlsplit

from flask import (
    Blueprint, Response, current_app, flash, jsonify, redirect,
    render_template, request, session, url_for,
)
import flask_login

from werkzeug.utils import secure_filename

from . import db
from . import model
from . import universities
from .activity_rules import SCHOOL_YEARS
from .ratelimit import rate_limit
from .images import ImageService
from .services import AccountDeletionService, AuthService, DataExportService
from .validators import MAX_DESC_LENGTH, RegistrationValidator, ProfileExtrasValidator, ALLOWED_PREF_GENDERS

bp = Blueprint("auth", __name__, url_prefix="/auth")

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

# FR-AUTH-010: every endpoint not listed here is a protected route.
PUBLIC_ENDPOINTS = {
    "static",
    "auth.signup", "auth.login",
    "auth.register_alias", "auth.register_step2_alias",
    "auth.verify_email",
    "auth.oauth_google_callback",
    "auth.university_options",
    "auth.refresh",
    # Not because logging out is public, but because it has to work from a
    # browser that no longer holds a Clerk session: session.js signs out of
    # Clerk first, so this request arrives anonymous. Gating it would bounce
    # that request to the sign-up page and leave our own cookie behind.
    "auth.logout_post",
    # EXT-CAL-002: calendar apps fetch the feed with no session; the token in
    # its URL is the credential (scheduling.CalendarFeed.user_for).
    "main.calendar_feed",
    # FR-PE-011: an invite link may be opened by someone without an account
    # yet; main.invite sends them to sign up and back.
    "main.invite",
}

# FR-MESS-009: endpoints called by page scripts. Signed out, they get a 401
# instead of the refresh redirect, so a background poll never uses up the
# refresh limit (FR-AUTH-008).
JSON_ENDPOINTS = {"main.poll_messages"}

# Cookie names clerk-js sets on this origin. Newer Clerk instances suffix them
# per instance (__session_VAihZPV5), so these are prefixes, not exact names.
CLERK_COOKIE_PREFIXES = ("__session", "__client_uat", "__clerk", "clerk_")

# How often the gate may send one browser to /auth/refresh before giving up
# and treating it as signed out, so a session Clerk keeps renewing but this
# server cannot verify (a wrong secret key, say) never loops.
REFRESH_LIMIT = 2
REFRESH_WINDOW_SECONDS = 30

# FR-AUTH-014: an authenticated but unverified user may only reach these --
# enough to verify, or to leave.
VERIFICATION_EXEMPT = PUBLIC_ENDPOINTS | {
    "auth.verification_pending",
    "auth.password_change",
    "auth.logout_post",
    "auth.delete_account",
    "auth.export_data",
}

# Reachable while registration step 2 is still unanswered.
ONBOARDING_EXEMPT = VERIFICATION_EXEMPT | {
    "auth.signup2",
    "auth.signup2_post",
    # The header shows the photo picked during step 2 before the rest of
    # registration is done.
    "main.media",
}


def require_authentication():
    """Gate protected routes, unverified accounts, then unfinished signups.

    Registered once on the app (see create_app) so protection is the default
    rather than something each new route has to opt into.
    """
    endpoint = request.endpoint
    if endpoint is None:
        return None

    user = flask_login.current_user

    if not user.is_authenticated:
        if endpoint in PUBLIC_ENDPOINTS:
            return None
        if endpoint in JSON_ENDPOINTS:
            return jsonify(error="Not signed in."), 401
        # FR-AUTH-008: a signed-in user whose minute-long Clerk token has
        # lapsed looks signed out here. Let clerk-js renew it and come back,
        # rather than dropping them on the sign-up page.
        if _clerk_session_may_exist() and _may_refresh():
            if request.method != "GET":
                flash("Your sign-in had to be refreshed, so that wasn't saved. "
                      "Please try again.")
            return redirect(url_for("auth.refresh", next=_return_target()))
        return redirect(url_for("auth.signup"))

    # Signed in again, so any refresh that led here worked; start counting
    # afresh. Checked first so an untouched session is not rewritten.
    if "auth_refreshes" in session:
        session.pop("auth_refreshes")

    if not user.email_verified and endpoint not in VERIFICATION_EXEMPT:
        return redirect(url_for("auth.verification_pending"))

    if not user.profile_complete and endpoint not in ONBOARDING_EXEMPT:
        return redirect(url_for("auth.signup2"))

    return None


def _load_or_init_preference(user):
    pref = db.session.execute(
        db.select(model.UserPreference).where(model.UserPreference.user_id == user.id)
    ).scalar_one_or_none()
    if pref is None:
        pref = model.UserPreference(user_id=user.id)
        db.session.add(pref)
    return pref


def _load_external_links(user):
    return db.session.execute(
        db.select(model.ExternalLink)
        .where(model.ExternalLink.user_id == user.id)
        .order_by(model.ExternalLink.id.asc())
    ).scalars().all()

def _clerk_session_may_exist():
    """Whether the browser says it holds a Clerk session.

    clerk-js keeps a __client_uat cookie (suffixed per instance on newer
    versions) holding the time the client last signed in, or 0 once signed
    out. It is not a credential -- nothing is trusted because of it -- only a
    hint that renewing the session token is worth trying.
    """
    return any(name.startswith("__client_uat") and value not in ("", "0")
               for name, value in request.cookies.items())


def _may_refresh():
    """Count one /auth/refresh round trip; False once the limit is reached."""
    now = time.time()
    recent = [t for t in session.get("auth_refreshes", [])
              if now - t < REFRESH_WINDOW_SECONDS]
    allowed = len(recent) < REFRESH_LIMIT
    if allowed:
        recent.append(now)
    session["auth_refreshes"] = recent
    return allowed


def _safe_next(target):
    """`target` if it is a path on this site, else None (no open redirect)."""
    if not target or not target.startswith("/") or target.startswith(("//", "/\\")):
        return None
    return target


def _return_target():
    """Where to go back to once the session token is renewed.

    A GET goes back to itself. A POST cannot be replayed -- re-sending a
    request that arrived unauthenticated would turn this page into a
    cross-site request forger -- so it goes back to the page the form was on.
    """
    if request.method == "GET":
        return request.full_path.rstrip("?")
    referrer = urlsplit(request.referrer or "")
    if referrer.netloc == request.host and _safe_next(referrer.path):
        return referrer.path + (f"?{referrer.query}" if referrer.query else "")
    return url_for("main.index")


def _flash_all(messages):
    for message in messages:
        flash(message)


def _save_profile_pic(upload):
    """Store an uploaded profile photo. Returns (key, errors).

    In the database (app/images.py), not on disk: the deployment's
    filesystem is read-only, which made every upload a 500. Joins the
    request's transaction, so a refused form leaves nothing behind.
    """
    return ImageService.store(upload, flask_login.current_user)


# --- registration step 1: Clerk (FR-AUTH-001, 002, 003, 015, 016, 018) ------

@bp.route("/signup", methods=["GET"])
def signup():
    """Hosts Clerk's sign-up component, which collects email, first and last
    name, password and confirmation, then verifies the address."""
    if flask_login.current_user.is_authenticated:
        return redirect(url_for("auth.signup2"))
    return render_template("auth/signup.html")


@bp.route("/login", methods=["GET"])
def login():
    """Hosts Clerk's sign-in component (FR-AUTH-007), including Google."""
    if flask_login.current_user.is_authenticated:
        return redirect(url_for("main.index"))
    return render_template("auth/login.html")


@bp.route("/refresh", methods=["GET"])
def refresh():
    """FR-AUTH-008: renew an expired Clerk session token, then go back.

    require_authentication sends a browser here when its token has lapsed
    but Clerk still has a session. The page loads clerk-js, which renews the
    token and returns to `next`; with no session it goes to sign-up.
    """
    target = _safe_next(request.args.get("next")) or url_for("main.index")
    if flask_login.current_user.is_authenticated:
        return redirect(target)
    return render_template("auth/refresh.html", next_url=target)


@bp.route("/oauth/google/callback", methods=["GET"])
def oauth_google_callback():
    """Where Clerk returns the browser after a Google sign-in (FR-AUTH-016).

    By the time this runs the request already carries a Clerk session, so the
    request loader has created or synced the local row; all that is left is
    to route the user to whatever they still owe us.
    """
    if not flask_login.current_user.is_authenticated:
        flash("Google sign-in did not complete. Please try again.")
        return redirect(url_for("auth.login"))
    return redirect(url_for("main.index"))


# --- registration step 2: our own profile fields (FR-AUTH-001) --------------

@bp.route("/signup2", methods=["GET"])
@flask_login.login_required
def signup2():
    if flask_login.current_user.profile_complete:
        return redirect(url_for("main.index"))
    return render_template(
        "auth/signup2.html",
        universities=universities.search(),
        countries=universities.countries(),
        today=date.today().isoformat(),
        max_desc_length=MAX_DESC_LENGTH,
    )


@bp.route("/signup2", methods=["POST"])
@flask_login.login_required
@rate_limit("signup2", limit=20, window_seconds=300,
            redirect_endpoint="auth.signup2")
def signup2_post():
    user = flask_login.current_user

    # The photo joins this request's transaction (app/images.py), so a
    # rejected submission is rolled back with it and leaves nothing behind.
    upload = request.files.get("profile_pic")
    filename = None
    if upload and upload.filename:
        filename, upload_errors = _save_profile_pic(upload)
        if upload_errors:
            db.session.rollback()
            _flash_all(upload_errors)
            return redirect(url_for("auth.signup2"))

    errors, _user = AuthService.complete_profile(
        user,
        request.form.get("gender"),
        request.form.get("school_year"),
        request.form.get("university"),
        request.form.get("birthday"),
        request.form.get("description") or "",
        profile_pic_filename=filename,
    )
    if errors:
        db.session.rollback()
        _flash_all(errors)
        return redirect(url_for("auth.signup2"))

    flash("Welcome to roammate!")
    return redirect(url_for("main.index"))


# The design doc names these two paths /auth/register and /auth/register/step2.
# They redirect to the canonical routes above rather than double-registering,
# which would make url_for's choice between them ambiguous.

@bp.route("/register", methods=["GET"])
def register_alias():
    return redirect(url_for("auth.signup"))


@bp.route("/register/step2", methods=["GET"])
def register_step2_alias():
    return redirect(url_for("auth.signup2"))


@bp.route("/universities", methods=["GET"])
def university_options():
    """Backs the filterable university dropdown (FR-AUTH-013)."""
    return jsonify(universities.search(
        query=request.args.get("q"),
        country=request.args.get("country"),
    ))


# --- verification and password change: Clerk-owned (FR-AUTH-014) ------------

@bp.route("/verify-email", methods=["GET"])
def verify_email():
    """Landing page for Clerk's verification link.

    Clerk marks the address verified on its side; sync_from_provider mirrors
    that onto our row on the next request, which is this one.
    """
    if flask_login.current_user.is_authenticated and flask_login.current_user.email_verified:
        flash("Email verified. Welcome to roammate!")
        return redirect(url_for("auth.signup2"))
    return render_template("auth/verify_email.html")


@bp.route("/verify-email/pending", methods=["GET"])
@flask_login.login_required
def verification_pending():
    return render_template("auth/verify_email.html", email=flask_login.current_user.email)


@bp.route("/password-change", methods=["GET"])
def password_change():
    """Hosts Clerk's user-profile security panel, which owns password change."""
    return render_template("auth/password_change.html")


# --- logout (FR-AUTH-009) ---------------------------------------------------

def _expire_clerk_cookies(response):
    """Drop Clerk's cookies from this browser.

    Revoking the session at Clerk is not enough on its own. The adapter
    verifies the __session JWT against Clerk's JWKS, which is a local
    cryptographic check and cannot see that a session was revoked, so that
    token keeps authenticating until it expires -- about a minute. Without
    this, the redirect below reaches /auth/login, which still sees a
    signed-in user and sends them straight back to the dashboard: logging out
    appeared to do nothing, and only "worked" if the token happened to expire
    first.

    session.js calls Clerk.signOut() before submitting, which is the canonical
    teardown and also clears these. This is what makes logout work when that
    does not run -- no JavaScript, a slow Clerk, or a direct POST.
    """
    for name in request.cookies:
        if name.startswith(CLERK_COOKIE_PREFIXES):
            response.delete_cookie(name, path="/")
    return response


@bp.route("/logout", methods=["POST"])
def logout_post():
    """FR-AUTH-009.

    Deliberately not login_required; see PUBLIC_ENDPOINTS. Safe to call twice:
    revoke_session ignores a missing sid and session.clear() is idempotent.
    """
    AuthService.logout()
    return _expire_clerk_cookies(redirect(url_for("auth.login")))


# --- account deletion and export (FR-AUTH-017) ------------------------------

@bp.route("/account", methods=["DELETE", "POST"])
@flask_login.login_required
def delete_account():
    """DELETE per the design doc; POST too, since HTML forms cannot send DELETE."""
    if request.form.get("confirm") != "DELETE":
        flash("Type DELETE to confirm account deletion.")
        return redirect(url_for("auth.edit_profile"))

    errors, deleted = AccountDeletionService.delete(flask_login.current_user)
    if not deleted:
        _flash_all(errors)
        return redirect(url_for("auth.edit_profile"))

    flash("Your account has been deleted.")
    return redirect(url_for("auth.signup"))


@bp.route("/export", methods=["GET"])
@flask_login.login_required
@rate_limit("export", limit=5, window_seconds=300, redirect_endpoint="auth.edit_profile")
def export_data():
    payload = DataExportService.export(flask_login.current_user)
    return Response(
        json.dumps(payload, indent=2, ensure_ascii=False),
        mimetype="application/json",
        headers={"Content-Disposition": 'attachment; filename="roammate-export.json"'},
    )


# --- profile details and photo (FR-AUTH-012) --------------------------------

@bp.route("/edit-profile", methods=["GET"])
@flask_login.login_required
def edit_profile():
    user = flask_login.current_user
    pref = _load_or_init_preference(user)
    db.session.flush()
    external_links = _load_external_links(user)

    return render_template(
        "main/edit_profile.html",
        universities=universities.search(),
        countries=universities.countries(),
        today=date.today().isoformat(),
        max_desc_length=MAX_DESC_LENGTH,
        pref=pref,
        external_links=external_links,
        genders=ALLOWED_PREF_GENDERS,
        school_years=SCHOOL_YEARS,
    )


@bp.route("/edit-profile", methods=["POST"])
@flask_login.login_required
def edit_profile_post():
    """Edit permitted profile fields, activity preferences (FR-PROF-007),
    and external links (FR-PROF-008). Email, university and birthday stay locked.
    """
    user = flask_login.current_user
    errors = []

    description = request.form.get("description")
    if description is not None:
        desc_errors = RegistrationValidator.check_description(description)
        if desc_errors:
            errors.extend(desc_errors)
        else:
            user.description = description

    for field in ("gender", "school_year"):
        value = request.form.get(field)
        if value:
            setattr(user, field, value)

    # FR-PROF-007: activity preferences
    pref = _load_or_init_preference(user)
    pref_errors, cleaned_pref = ProfileExtrasValidator.validate_preferences(
        genders_raw=request.form.getlist("pref_genders"),
        min_age_raw=request.form.get("pref_min_age"),
        max_age_raw=request.form.get("pref_max_age"),
        min_year_raw=request.form.get("pref_min_year"),
        max_year_raw=request.form.get("pref_max_year"),
        interests_raw=request.form.get("pref_interests"),
    )
    if pref_errors:
        errors.extend(pref_errors)
    else:
        for attr, val in cleaned_pref.items():
            setattr(pref, attr, val)

    # FR-PROF-008: remove selected links and add a new one if submitted
    remove_ids = {
        link_id.strip()
        for link_id in request.form.getlist("remove_link_ids")
        if link_id and link_id.strip()
    }
    new_platform = request.form.get("new_link_platform", "")
    new_value = request.form.get("new_link_value", "")
    new_link_row = None

    if (new_platform or "").strip() or (new_value or "").strip():
        link_errors, cleaned_link = ProfileExtrasValidator.validate_external_link(
            new_platform, new_value
        )
        if link_errors:
            errors.extend(link_errors)
        else:
            new_link_row = model.ExternalLink(
                user_id=user.id,
                platform=cleaned_link[0],
                url_or_handle=cleaned_link[1],
            )

    # Profile photo replacement (existing behavior)
    upload = request.files.get("profile_pic")
    old_photo_key = user.profile_photo_key
    new_photo_key = None
    if upload and upload.filename:
        new_photo_key, upload_errors = _save_profile_pic(upload)
        if upload_errors:
            errors.extend(upload_errors)
        else:
            user.profile_photo_key = new_photo_key

    if errors:
        db.session.rollback()
        _flash_all(errors)
        return redirect(url_for("auth.edit_profile"))

    if remove_ids:
        links_to_delete = db.session.execute(
            db.select(model.ExternalLink).where(
                model.ExternalLink.user_id == user.id,
                model.ExternalLink.id.in_(remove_ids),
            )
        ).scalars().all()
        for row in links_to_delete:
            db.session.delete(row)

    if new_link_row is not None:
        db.session.add(new_link_row)

    if new_photo_key and old_photo_key and old_photo_key != new_photo_key:
        ImageService.discard(old_photo_key)

    db.session.commit()
    flash("Profile updated.")
    return redirect(url_for("main.profile", user_id=user.id))