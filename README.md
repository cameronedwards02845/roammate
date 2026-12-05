# roammate

Flask app with authentication delegated to [Clerk](https://clerk.com).

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`ClerkAdapter` is written against `clerk-backend-api` 7.x: the request
verification helpers live in `clerk_backend_api.security`, and
`authenticate_request` takes the secret key per call rather than from the
client. Older 1.x/2.x releases put them in `clerk_backend_api.jwks_helpers`,
so the pin in `requirements.txt` matters. `tests/test_clerk_adapter.py`
asserts the symbols we call still exist.

Create a Clerk application, then export its keys:

```bash
export CLERK_PUBLISHABLE_KEY=pk_test_...
export CLERK_SECRET_KEY=sk_test_...
export SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
```

Verify the wiring and print the dashboard checklist:

```bash
.venv/bin/python scripts/check_clerk.py
```

Run it:

```bash
.venv/bin/flask --app app run --debug
```

Set `COOKIE_SECURE=1` in any deployment served over HTTPS.

## Clerk instance settings

Several requirements are satisfied by Clerk configuration rather than by code
here. They are declared in `app/providers.py` (`CLERK_REQUIRED_SETTINGS`) as
(config path, operator, expected value, requirement) and are **asserted**, not
just documented:

```bash
npx -y clerk@latest auth login          # once; dashboard sign-in is separate
npx -y clerk@latest link --app <app_id> # once per checkout
npx -y clerk@latest config pull | .venv/bin/python scripts/check_clerk_config.py
```

That exits non-zero if anything drifts, so it works as a pre-submission gate.
The Backend API does not expose instance settings for reading, which is why
this goes through the CLI rather than `scripts/check_clerk.py`.

To change a setting, patch it rather than clicking through the dashboard:

```bash
npx -y clerk@latest config patch --file patch.json --dry-run
```

Current state of the settings that matter:

| Setting | Value | Requirement |
|---|---|---|
| `user_model.first_name.required` / `last_name.required` | `true` | FR-AUTH-001 |
| `auth_password.min_length` | `15` | FR-AUTH-015 |
| `auth_password.require_lowercase` / `uppercase` / `numbers` / `special_char` | `true` | FR-AUTH-015 |
| `auth_email.verify_at_sign_up` | `true` | FR-AUTH-014 |
| `connection_oauth_google.enabled` | `true` | FR-AUTH-016 |
| `session_settings.maximum_lifetime.duration_seconds` | `2592000` (30 days) | FR-AUTH-008 |
| `auth_attack_protection.bot_protection.captcha_enabled` | `true` | FR-AUTH-018 |
| `auth_attack_protection.user_lockout.enabled` | `true` (10 attempts / 60 min) | FR-AUTH-018 |

Three things worth knowing about those values:

- **`min_length` is 15, not the 12 of FR-AUTH-015.** Deliberate: stricter, and
  every accepted password still satisfies "12 or longer". The check asserts
  `>= 12` rather than `== 12` for that reason.
- **Email verification uses `email_code`, not a link.** Clerk emails a 6-digit
  code that its component collects inline, which is what
  `templates/auth/verify_email.html` tells the user to expect.
- **Captcha can block sign-ups in an automated browser.** For scripted
  testing, create a user with
  `npx -y clerk@latest users create --email <you>+clerk_test@example.com ...`
  and use verification code `424242`.

## Activity calendars

Activity calendars, calendar feeds and clash flags are in
`app/scheduling.py`, tagged `EXT-CAL-001`…`003` since they go beyond the
SRS (`grep -rn "EXT-CAL" app/`).

| | Feature | Where |
|---|---|---|
| EXT-CAL-001 | Calendar on the activity page: the activity plus planning events added by Admin/Editors | `CalendarService`; `model.CalendarEvent`; panel in `activity.html` |
| EXT-CAL-002 | A private subscription feed of every activity you're in, and a one-off `.ics` download per activity | `CalendarFeed`; `app/ics.py`; `/settings/calendar` |
| EXT-CAL-003 | Clash flags on activity cards, and "Hide clashes with my plans" on browse | `ConflictChecker` |

**No OAuth.** Google, Apple and Outlook all subscribe to an iCalendar URL,
so there is no Google Cloud project, no consent screen and no app
verification, and it works with every calendar app. The feed URL is the
credential, since calendar apps fetch it with no session. Its token is an
HMAC of the user id and `user_preferences.calendar_feed_version`, so nothing
secret is stored. "Make a new link" and "Turn off" both bump the version,
which kills every earlier URL. Rotating `SECRET_KEY` invalidates every
feed link, so users would need to subscribe again.

The feed route is public (`auth.PUBLIC_ENDPOINTS`) and keyed by the Clerk
user id. That is the identity row-level security scopes by, so the lookup
can see the one user the URL names, and nothing is returned unless the token
checks out.

**Clashes** are checked against what RoamMate already knows: the
activities you're in and their planning events. They cost no external
call and are always current.

Things to know for a demo:

- **Google refreshes subscribed calendars every few hours**, and on its own
  schedule. To show an activity landing in a calendar on the spot, use
  **Add to my calendar (.ics)** on the activity page, which imports
  immediately.
- **Google and Outlook fetch the feed from their own servers**, so they
  can't reach `localhost`. Apple Calendar on the same machine can. A
  subscription to Google needs the deployed site; the settings page says so
  when it is served from localhost.
- `CALENDAR_TIMEZONE` (default `America/New_York`): activity times are
  wall-clock with no zone, and the feed sends UTC, so this sets the
  conversion.

## Requirement traceability in the code## Requirement traceability in the code

Every module tags the SRS requirements it implements inline, so a requirement
can be traced to code with grep rather than by reading:

```bash
grep -rn "FR-AUTH-005" app/          # where one requirement is implemented
grep -rn "GAP" app/                  # every known shortfall, with its requirement
```

`GAP (<requirement>)` marks a requirement that is only partly met, recorded
next to the code responsible. `app/main.py` carries 10 of them and
`app/participation.py` one; each module's docstring lists the design-doc
deviations that apply to it.

The activity and participation routes are thin controllers over the services
the design specifies:

| Module | Classes |
|---|---|
| `app/activities.py` | `ActivityService`, `MembershipManager` |
| `app/participation.py` | `ParticipationService`, `WaitlistService`, `SuccessionService` |
| `app/events.py` | `EventBus` (transactional outbox) |

Each public method returns `(errors, result)`, commits once, and locks the
activity row before writing (NFR-REL-005). `MembershipManager` is the only
code that writes memberships or `attendee_count`.

The rules those routes enforce live in `app/activity_rules.py` instead of
inline, which is what the design doc specifies (`ActivityValidator`,
`ActivityStatusMachine`, `RolePolicy`, `EligibilityChecker`) and what makes
them testable without a database per NFR-SOFT-002. `tests/test_activity_rules.py`
covers them with 49 tests and no app context.

## Where each requirement lives

| | Requirement | Where |
|---|---|---|
| FR-AUTH-001 | Two-step registration | Step 1 Clerk sign-up component; step 2 `auth.signup2_post` → `AuthService.complete_profile` |
| FR-AUTH-002 | Passwords only as hashes | Clerk. `model.User` has no password column |
| FR-AUTH-003 | Password confirmation match | Clerk sign-up component |
| FR-AUTH-004 | One account per email | Clerk, plus `unique=True` on `User.email` and the merge in `AuthService.sync_from_provider` |
| FR-AUTH-005 | No future birthdays, 18+ | `RegistrationValidator.parse_birthday` |
| FR-AUTH-006 | 500-character description | `RegistrationValidator.check_description` |
| FR-AUTH-007 | Email + password login | Clerk sign-in component |
| FR-AUTH-008 | 30-day cookie | `session_settings.maximum_lifetime`; `SessionManager`; `static/js/session.js` keeps Clerk's minute-long token fresh, and `auth.refresh` renews a lapsed one and returns to the page |
| FR-AUTH-009 | Manual logout | `auth.logout_post` → `SessionManager.end` (revokes the Clerk session) |
| FR-AUTH-010 | Protected routes by default | `auth.require_authentication`, registered via `app.before_request` |
| FR-AUTH-011 | One click between login and signup | Links in `signup.html` / `login.html`, plus Clerk's own |
| FR-AUTH-012 | Default and changeable photo | `model.DEFAULT_PROFILE_PIC`; `auth.edit_profile_post` |
| FR-PROF-002 | Editable profile, minus email/university/birthday | `auth.edit_profile_post` |
| FR-PROF-003 | Age derived from birthday | `model.age_from_birthday` |
| FR-ACE-001 | Activity creation and types | `ActivityService.create`; types in `app/activity_types.py` |
| FR-ACE-004 | Activity field validation | `activity_rules.ActivityValidator`, run over the merged values by `ActivityService.update` |
| FR-ACE-007 | Role permission matrix | `activity_rules.RolePolicy`; `ActivityService.set_editor` / `transfer_admin`; `SuccessionService` |
| FR-ACE-008 | One-way finalization | `ActivityService.finalize`; finalized fields render disabled |
| FR-ACE-009 | Status transitions | `activity_rules.ActivityStatusMachine`; side effects in `ActivityService.apply_status` |
| FR-PE-001, 002 | Join, request, approve | `ParticipationService.join` / `request_to_join` / `decide_request` |
| FR-PE-003…009 | Join eligibility | `activity_rules.EligibilityChecker`, applied by `ParticipationService` |
| FR-PE-006, 010 | Leave, waitlist | `ParticipationService.leave`, `WaitlistService.promote` |
| FR-PE-011 | Invite by email or shareable link | `InvitationService` in `app/invitations.py`; landing page `main.invite` |
| FR-AUTH-013 | Filterable university dropdown | `app/universities.py`, `auth.university_options`, `static/js/signup2.js` |
| FR-AUTH-014 | Email verification before access | Clerk; gated by `VERIFICATION_EXEMPT` in `auth.require_authentication` |
| FR-AUTH-015 | Password complexity | `auth_password.*`, asserted by `scripts/check_clerk_config.py` |
| FR-AUTH-016 | Google OAuth | Clerk social connection; `auth.oauth_google_callback` |
| FR-AUTH-017 | Deletion and GDPR export | `AccountDeletionService`, `DataExportService`; activities are left via `ParticipationService.leave_all` |
| FR-AUTH-018 | Rate limiting | Clerk for sign-in/sign-up; `app/ratelimit.py` for our own endpoints |
| FR-PROF-009 | Cross-university isolation | `main._university_scoped`, plus RLS policies in migration `4de96d5e2e95` |
| NFR-REL-004 | Outbox events | `events.EventBus` |
| NFR-REL-005 | Atomic multi-record changes | `ActivityService.get_visible(lock=True)`, one commit per method |
| FR-AD-005 | Save activities for later | `SavedActivityService` in `app/saved.py`; listed on `main.index` |

## Tests

pytest. The test-only dependencies are separate from the app's, because the
app does not import them:

```bash
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest
```

`pytest.ini` holds the configuration, so `pytest` with no arguments is the
whole command: it collects `tests/` and reports line coverage of `app/` to
the terminal and to `htmlcov/index.html`.

```bash
.venv/bin/python -m pytest -v                       # one line per test
.venv/bin/python -m pytest tests/test_auth.py       # one file
.venv/bin/python -m pytest -k university            # by name
.venv/bin/python -m pytest -x -q --no-cov           # stop at first failure
```

The suite needs no credentials, no network and no database server: the Clerk
adapter is stubbed in `tests/conftest.py` and each test gets a fresh
in-memory SQLite schema built from the models.

One thing the `app` fixture has to correct deliberately. It holds a single app
context open for the whole test, and `g` lives on the app context, so Flask
reuses it for every client request rather than pushing a fresh one -- which
left Flask-Login's cached user in place between requests and ran the request
loader once per test instead of once per request. A `teardown_request` hook
drops that cache so each request re-authenticates the way it does in
production. Two real bugs were invisible until it did; see the docstring in
`tests/test_session_contents.py`. `.github/workflows/tests.yml`
runs it on every push for that reason -- if it ever needs a secret, something
started reaching the network and should be stubbed instead.

What the files cover:

| File | Covers |
| --- | --- |
| `test_auth.py` | registration, the onboarding gate, verification, login, logout, deletion, export |
| `test_model.py` | the design doc's schema -- tables, derived fields, database-enforced constraints |
| `test_activity_rules.py` | activity capacity, membership and permission rules |
| `test_migrations.py` | the migrations apply, downgrade, and describe the models |
| `test_clerk_adapter.py` | the `clerk-backend-api` symbols the adapter calls still exist |
| `test_clerk_settings.py` | the instance-settings checker |
| `test_rls_scope.py` | the RLS identity is in force for every transaction of a request |
| `test_session_contents.py` | everything cached in the Flask session stays JSON-serialisable |
| `test_db_pool.py` | the pool survives Neon suspending an idle compute |
| `test_notifications.py` | who hears about what, the emails, @mention matching, the tab and its badge |
| `test_images.py` | uploads are stored in and served from the database, type-checked by content, and never written to disk |
| `test_static_assets.py` | every stylesheet has balanced braces and no merge markers |
| `test_message_edit_delete.py` | FR-MESS-007: editing and deleting your own messages, scrubbing deleted text, other boards catching up |
| `test_ics.py` | iCalendar output: escaping, line folding, UTC times |
| `test_calendar.py` | EXT-CAL-001…003: planning events, the feed and its revocation, downloads, clashes |
| `test_invitations.py` | email invites and shareable links: who can use them, how often, and what joining does |
| `test_saved_activities.py` | FR-AD-005: saving and unsaving, what the list shows, university scoping |

Two limits worth knowing before relying on the number:

- Nothing in the suite exercises `activities.py`, `participation.py`,
  `events.py` or the activity routes yet; they were checked by hand-run
  scripts that are not in the repo. Coverage of those files is near zero.
  The auth half of the app is covered well.
- Row-level security is a PostgreSQL feature, so **no test in this suite
  exercises a policy**: on SQLite the policies are absent and
  `_scope_connection` returns early. `test_rls_scope.py` pins the wiring that
  caused the one RLS bug we hit in practice, not the policies themselves.
  Testing those needs the suite pointed at a throwaway Neon branch.

## Schema changes

Managed by Flask-Migrate. The schema is **not** created by `create_all` any
more, because that creates missing tables and never alters existing ones — a
model change then fails on a database that already has the old tables.

```bash
.venv/bin/flask --app app db upgrade                     # apply migrations
.venv/bin/flask --app app db migrate -m "what changed"   # after editing model.py
.venv/bin/flask --app app db upgrade                     # then apply it
.venv/bin/flask --app app seed-universities              # FR-AUTH-013 reference data
.venv/bin/flask --app app seed-activity-types            # FR-ACE-001 reference data
```

Services record domain events (`JoinRequestDecided`, `WaitlistPromoted`, …)
in the `outbox_events` table in the same transaction as the change. Each
request delivers the events it published once it has committed (see
"Notifications and email" below). `flask --app app dispatch-events` retries
anything that failed.

Always read the generated migration before applying it; autogenerate misses
CHECK constraint changes and renames (it sees a rename as a drop plus an add,
which loses data).

`tests/test_migrations.py` fails if `model.py` and the migrations disagree, so
a forgotten `db migrate` is caught by the suite rather than in deployment.
`render_as_batch` is on, which SQLite needs for anything beyond adding a
column.

### Deploying

Production applies its own migrations. `vercel.json` makes Vercel's build
step run `scripts/vercel_build.py`, which runs `db upgrade` after the
dependencies install and before the deployment takes traffic. A failed
migration fails the build, and the previous deployment keeps serving.

- **Only production migrates.** Preview builds (every pushed branch) skip
  it, so an unmerged pull request never changes the production schema.
- **`DATABASE_URL_UNPOOLED` must be set for Production in Vercel**: the
  owner role's direct (non-pooler) URL, the same one `migrations/env.py`
  prefers. Without it the production build fails on purpose rather than
  deploy code ahead of its schema.
- **Migrations must work with the code already live.** The old deployment
  serves until the new one is promoted, so it briefly runs against the new
  schema. Adding a nullable column or an index is safe; removing or
  renaming one takes two deploys (stop using it, then drop it).
- **Rolling back a deployment does not roll back the schema.**

To apply migrations to production by hand, point `DATABASE_URL_UNPOOLED` at it;
`.env` may name a dev branch:

```bash
DATABASE_URL_UNPOOLED="$(neon connection-string production --role-name roammate-db_owner)" \
  .venv/bin/flask --app app db upgrade
```

The local database is **`instance/roammate.sqlite`** — gitignored, created by
`db upgrade`.

## Database

PostgreSQL on Neon (project **RoamMate**, `curly-tooth-86278910`). The design
doc specifies PostgreSQL and the schema depends on it: the partial unique
indexes behind FR-ACE-007's "exactly one Admin" and FR-PE-002's "one pending
request" have no MySQL equivalent, and neither does the row-level security
NFR-SECU-010 calls for.

`neon link` wrote a gitignored `.neon` holding the org, project and branch, so
branch-scoped CLI commands need no flags. `neon env pull` writes two URLs:

| Variable | Endpoint | Used by |
|---|---|---|
| `DATABASE_URL` | `...-pooler...` | the application; `create_app` reads this |
| `DATABASE_URL_UNPOOLED` | direct | migrations; `migrations/env.py` prefers it |

That split matters. The pooled endpoint is PgBouncer in transaction mode and
keeps no session state, while Alembic takes advisory locks, issues
multi-statement DDL and relies on `SET`. A migration run through the pooler
fails in ways that never mention pooling.

The driver is **psycopg 3** (`psycopg[binary]`), not psycopg2: SQLAlchemy 2.1
resolves a bare `postgresql://` URL to psycopg 3, so Neon's connection string
works without rewriting its scheme.

Leave `DATABASE_URL` unset to fall back to SQLite at
`instance/roammate.sqlite`. Tests always use in-memory SQLite and never reach
Neon.

Neon's free tier suspends an idle compute after about 5 minutes; the first
request afterwards pays a cold start of a few hundred milliseconds. Worth
warming before a live demo.

### Row-level security (NFR-SECU-010)

Migration `4de96d5e2e95` enables RLS on the 17 university-scoped tables.
`app_current_university_id()` reads the `app.auth_provider_id` setting, which
`AuthService._apply_university_scope` publishes per transaction from the
verified Clerk token, and resolves it to a university. With the setting absent
no rows are visible, so unauthenticated access fails closed.

**RLS never applies to a table's owner**, and Neon's generated owner role also
has `BYPASSRLS`. So the policies only bite when the application connects as a
separate role:

```bash
APP_DB_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))') \
  .venv/bin/python scripts/setup_app_role.py --write-env
```

`APP_DB_PASSWORD` is a **new** secret you generate, not any existing
credential: the script creates `roammate_app` (no superuser, no BYPASSRLS)
with that password, grants it per-table access, and `--write-env` points
`DATABASE_URL` at it. Without the flag the URL is only printed.

Re-running rotates the password, so any URL issued earlier stops working.

**Re-run it after every branch switch.** `neon env pull` — which `neon link`
and `neon checkout` both perform — resets `DATABASE_URL` to the owner role,
which silently makes RLS inert because the owner bypasses it. The symptom is
no error at all, just isolation that is no longer enforced. Check with:

```bash
psql "$DATABASE_URL" -c 'select current_user, (select rolbypassrls from pg_roles where rolname=current_user)'
```

`DATABASE_URL_UNPOOLED` stays on the owner: migrations have to bypass RLS, and
running as the owner is what lets them.

Verified on Neon: the app role sees only its own university's rows, 0 rows with
the setting unset, and a cross-university `INSERT` is refused by the policy's
`WITH CHECK`.

`_university_scoped()` in `main.py` stays. It is the application half; RLS is
what holds when a query forgets to call it.

### Production Security & Configuration

In production environments (when `FLASK_DEBUG` is disabled), **Roammate** automatically enforces security best practices at the applicaiton level:

* **HTTP to HTTPS Redirection:** Incoming requests over plain `http://` behind a proxy or load balancer receive a permanent `301` redirect to `https://`
* **HSTS Header:** All responses include the `Strict-Transport-Security` header
* **Secure Cookies:** Session cookies default to `secure=True` outside of debug and testing modes

### Branches

The schema is applied to the `production` branch. For ongoing work prefer a
branch per developer or per PR, so a migration meets production-like data
before production does:

```bash
neon checkout dev --create    # create, pin in .neon, pull its env
.venv/bin/flask --app app db upgrade
```

`neon checkout production` switches back. See the `neon-postgres-branches`
skill in `.claude/skills/`.

## Editing and deleting messages

Authors can edit or delete their own messages while still in the activity
(FR-MESS-007, `app/messaging.py`):

- **Edits** follow the posting rules (1–500 characters) and show
  "(edited)". Editing in a new @mention notifies that person; nobody is
  notified twice.
- **Deleting** asks for confirmation first, then leaves "Message deleted by
  author". The text is overwritten, not just hidden, so it can't be read
  back through the board, the data export or a mention notification's
  excerpt. The body can't be emptied, because `ck_message_body_length`
  requires at least one character.

Other open boards catch up within a poll: each poll also returns messages
edited or deleted since the previous one (`since`, the server's own `now`).

## Notifications and email

`app/notifications.py` subscribes to the outbox and turns events into
in-app notifications (the bell in the header, `/notifications`) and emails:

| Event | Who hears | Email? |
|---|---|---|
| Someone requests to join (FR-PE-002) | the Admin and Editors | yes |
| A request is approved, denied, or closed/cancelled out (FR-PE-002) | the requester | yes |
| Promoted off the waitlist (FR-PE-010) | that user | yes |
| @mentioned on a message board (FR-MESS-008) | that member | no |
| Someone you follow posts an activity (FR-PROF-006) | their accepted followers | no |
| Invited to an activity (FR-PE-011) | the invited address, and that account if it exists here | yes |

**Delivery happens at the end of the request** that published the event
(`EventBus.dispatch_published`, an `after_request` hook), because nothing
runs alongside the deployment as a worker. It delivers only that request's
own events: row-level security scopes the request to one university.

**Email is SMTP** (`app/mailer.py`, standard library only), so any provider
works: Gmail with an app password, or the SMTP endpoint of Resend,
SendGrid, Mailgun or Postmark.

```bash
export MAIL_SERVER=smtp.gmail.com MAIL_PORT=587
export MAIL_USERNAME=you@gmail.com MAIL_PASSWORD=<app password>
export MAIL_FROM="RoamMate <you@gmail.com>"   # optional; defaults to MAIL_USERNAME
```

With `MAIL_SERVER` unset (local development, tests) each email is written
to the log instead, so you can see what would have gone out.

A failed send is logged, not retried, so a broken mail setup never stops
in-app notifications. Emails go out only for events under an hour old, so
delivering an old backlog fills the notifications tab without flooding
inboxes. @mentions match `@First Last`, or `@First` when no other member
shares that first name.

## Invitations

Admins and Editors invite from the activity page (FR-PE-011,
`app/invitations.py`):

- **By email**: up to 10 addresses at a time. Each gets a single-use link
  that only the account with that address can accept, valid for 14 days.
  Re-inviting an address replaces its earlier invite. Sending is
  rate-limited, because each address is an email this server sends.
- **Shareable link**: one live link per activity, reusable for 7 days, with
  an optional use cap. "New link" and "Turn off" kill the old one.

Accepting **skips approval** and nothing else: the age, gender,
school-year and university rules still apply, and a full activity puts the
invitee on the waitlist. Invites never cross universities; another
university's link looks like a dead one.

Opening a link never uses it. Chat apps fetch links to build previews, so
only the Join button's POST does. Someone signed out is sent to sign up or
log in with the invite kept in their session, and `main.index` brings them
back to it.

Tokens are stored only as hashes (NFR-SECU-007). Each token is an HMAC of
the invitation id rather than random, so the shareable link can be shown to
organizers again, and the invite email is built from the outbox without the
token ever being written there.

## Known gaps

- The rate limiter in `app/ratelimit.py` is in-process, so each worker keeps
  its own counter; a multi-worker deployment needs Redis behind it.
- New messages reach other participants by polling every few seconds
  (FR-MESS-009), not over a WebSocket. The design's WebSocket plus Redis
  pub/sub is the path for scaling out.
- Invite tokens are derived from `SECRET_KEY`, so rotating it invalidates
  every outstanding invite and shareable link.
- Sending email inside the request adds the SMTP round trip to it (about a
  second for a join request). A worker draining the outbox would remove
  that.
- There is no per-user email opt-out yet.
- `flask dispatch-events` connects as whatever `DATABASE_URL` names. Under
  the RLS app role with no request identity it sees no rows, so run it with
  the owner URL.
- No test exercises a row-level security policy, because the suite runs on
  SQLite. See the limits under "Tests".
- Message timestamps display in UTC, while activity times are the
  wall-clock time the creator typed.
- One `CALENDAR_TIMEZONE` for the whole deployment, the same limitation
  activity times already have.
- Clash flags only know about RoamMate plans, not the rest of someone's
  calendar. Reading their real calendar needs Google OAuth, which needs
  Google's app verification before the public can use it.
- Uploaded images (profile photos, activity images) are stored in the
  `images` table rather than on disk (`app/images.py`), because the
  deployment's filesystem is read-only. They count toward the database's
  storage (0.5 GB on Neon's free plan); each is capped at 5 MB and
  re-encoded as WEBP, which strips EXIF including GPS (NFR-SECU-008).
  Images uploaded before that change keep their original bytes.
- `roammate.js`, `resources/logo.png`, `logo-full.png` and the default
  profile photo `Defaultpfp.png` are referenced but not in the repo, so those
  requests 404.
