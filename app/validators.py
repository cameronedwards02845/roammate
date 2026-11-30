"""RegistrationValidator.

The design doc assigns this class password match, password complexity,
unique email, birthday rules and description length. With Clerk as the
provider, the first three are enforced before any request reaches us:

  FR-AUTH-003  password match      -> Clerk sign-up form
  FR-AUTH-015  password complexity -> Clerk password policy
  FR-AUTH-004  unique email        -> Clerk, plus the unique constraint on
                                      User.email in model.py

See providers.CLERK_REQUIRED_SETTINGS for the exact dashboard values those
depend on. What is left here is the profile data Clerk knows nothing about.
"""

from datetime import date, datetime
from urllib.parse import urlparse

from .activity_rules import SCHOOL_YEARS

ALLOWED_LINK_SCHEMES = {"http", "https"}
BLOCKED_LINK_SCHEMES = {"javascript", "data", "vbscript", "file"}
ALLOWED_PREF_GENDERS = {"Woman", "Man", "Non-binary", "Other", "Prefer not to say"}

from . import db
from . import model
from . import universities

MAX_DESC_LENGTH = 500
MIN_AGE = 18


class RegistrationValidator:
    """Every method returns a list of messages; empty means acceptable."""

    @staticmethod
    def normalize_email(email):
        """Emails are case-insensitive identities, so store one canonical form."""
        return (email or "").strip().lower()

    @staticmethod
    def email_is_registered(email):
        query = db.select(model.User).where(model.User.email == email)
        return db.session.execute(query).scalar_one_or_none() is not None

    @staticmethod
    def parse_birthday(birthday_raw):
        """Return (birthday, errors) -- FR-AUTH-005.

        An unparseable date is a validation error, not a 500.
        """
        if not birthday_raw:
            return None, ["Please provide your birthday."]
        try:
            birthday = datetime.strptime(birthday_raw, "%Y-%m-%d").date()
        except ValueError:
            return None, ["Please provide a birthday in YYYY-MM-DD format."]

        today = date.today()
        if birthday > today:
            return None, ["Provided birthday is invalid."]

        # One age calculation for the whole system; see model.age_from_birthday.
        if model.age_from_birthday(birthday, today) < MIN_AGE:
            return None, [f"You must be at least {MIN_AGE} years old to use this site."]

        return birthday, []

    @staticmethod
    def check_description(description):
        """FR-AUTH-006."""
        if description and len(description) > MAX_DESC_LENGTH:
            return [f"Maximum description length is {MAX_DESC_LENGTH} characters."]
        return []

    @staticmethod
    def resolve_university(name):
        """Return (university, errors) for a submitted university name.

        FR-AUTH-013 / FR-PROF-009: the name has to resolve to a real
        University row, because its id is the isolation boundary every
        activity query is scoped by.
        """
        if not (name or "").strip():
            return None, ["Please select your university."]
        university = universities.get_by_name(name)
        if university is None:
            return None, ["Please choose a university from the list."]
        return university, []

    @classmethod
    def validate_profile(cls, gender, school_year, university, birthday_raw, description):
        """Step 2 of registration (FR-AUTH-001).

        Returns (errors, birthday, university) -- the resolved University row,
        since the caller needs its id.
        """
        errors = []
        if not (gender or "").strip():
            errors.append("Please select your gender.")
        if not (school_year or "").strip():
            errors.append("Please select your school year.")

        resolved_university, university_errors = cls.resolve_university(university)
        errors.extend(university_errors)

        birthday, birthday_errors = cls.parse_birthday(birthday_raw)
        errors.extend(birthday_errors)
        errors.extend(cls.check_description(description))

        return errors, birthday, resolved_university


class ProfileExtrasValidator:
    """Validation for FR-PROF-007 (preferences), FR-PROF-008 (external links), and NFR-SECU-005 (safe URL schemes and escaping)"""

    @staticmethod
    def validate_preferences(genders_raw, min_age_raw, max_age_raw,
                             min_year_raw, max_year_raw, interests_raw):
        """Return (errors, cleaned_dict) for UserPreference fields."""
        errors = []

        genders = [g for g in (genders_raw or []) if g in ALLOWED_PREF_GENDERS]

        min_age = None
        max_age = None
        if min_age_raw not in (None, ""):
            try:
                min_age = int(min_age_raw)
                if min_age < MIN_AGE:
                    errors.append(f"Preferred minimum age must be at least {MIN_AGE}.")
            except (TypeError, ValueError):
                errors.append("Preferred minimum age must be a valid number.")

        if max_age_raw not in (None, ""):
            try:
                max_age = int(max_age_raw)
                if max_age < MIN_AGE:
                    errors.append(f"Preferred maximum age must be at least {MIN_AGE}.")
            except (TypeError, ValueError):
                errors.append("Preferred maximum age must be a valid number.")

        if min_age is not None and max_age is not None and min_age > max_age:
            errors.append("Preferred minimum age cannot be greater than maximum age.")

        min_year = (min_year_raw or "").strip() or None
        max_year = (max_year_raw or "").strip() or None
        if min_year and min_year not in SCHOOL_YEARS:
            errors.append("Invalid preferred minimum school year.")
        if max_year and max_year not in SCHOOL_YEARS:
            errors.append("Invalid preferred maximum school year.")
        if (
            min_year in SCHOOL_YEARS
            and max_year in SCHOOL_YEARS
            and SCHOOL_YEARS.index(min_year) > SCHOOL_YEARS.index(max_year)
        ):
            errors.append("Preferred minimum school year cannot come after maximum school year.")

        interests_list = [
            item.strip() for item in (interests_raw or "").split(",") if item.strip()
        ]
        if any(len(item) > 50 for item in interests_list):
            errors.append("Each interest tag must be 50 characters or fewer.")

        cleaned = {
            "preferred_genders": ",".join(genders),
            "min_age": min_age,
            "max_age": max_age,
            "min_year": min_year,
            "max_year": max_year,
            "interests": ", ".join(interests_list),
        }
        return errors, cleaned

    @staticmethod
    def validate_external_link(platform_raw, value_raw):
        """Return (errors, (platform, cleaned_value)).

        Rejects javascript:/data:/vbscript:/file: and non-http(s) URLs.
        Allows plain handles (e.g. '@handle' or 'username') when no URI
        scheme is present.
        """
        errors = []
        platform = (platform_raw or "").strip()
        value = (value_raw or "").strip()

        if not platform:
            errors.append("Platform name is required for an external link.")
        if len(platform) > 50:
            errors.append("Platform name must be 50 characters or fewer.")
        if not value:
            errors.append("URL or handle is required for an external link.")
            return errors, (platform, "")
        if len(value) > 255:
            errors.append("Link or handle must be 255 characters or fewer.")

        parsed = urlparse(value)
        if parsed.scheme:
            scheme = parsed.scheme.lower()
            if scheme in BLOCKED_LINK_SCHEMES or scheme not in ALLOWED_LINK_SCHEMES:
                errors.append(
                    f"URL scheme '{parsed.scheme}:' is not allowed. Use http:// or https://, or enter a handle."
                )
                return errors, (platform, "")
            if not parsed.netloc:
                errors.append("Please enter a valid URL with a host (e.g. https://...).")
                return errors, (platform, "")
            return errors, (platform, value)

        # Guard against malformed scheme-like strings such as "javascript :alert(1)"
        lowered_compact = "".join(value.lower().split())
        if any(lowered_compact.startswith(f"{s}:") for s in BLOCKED_LINK_SCHEMES):
            errors.append("Unsafe link value is not allowed.")
            return errors, (platform, "")

        return errors, (platform, value)