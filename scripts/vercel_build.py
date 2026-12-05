#!/usr/bin/env python
"""Vercel's build step: apply database migrations before a deployment goes live.

    python scripts/vercel_build.py        # run by Vercel (vercel.json buildCommand)

Vercel runs this after installing requirements.txt and before the new
deployment receives traffic, so code never serves against a schema it does
not know. A failed migration fails the build, and the previous deployment
keeps serving.

Only production deployments migrate. Preview builds (every pushed branch)
check that the migration tooling imports and stop there, so an unmerged
pull request can never change the production schema. Locally, run
`flask db upgrade` as the README describes.

Migrations connect through DATABASE_URL_UNPOOLED, as migrations/env.py does:
the direct endpoint (the pooler breaks Alembic) and the owner role (the
app role is subject to RLS and cannot alter tables).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask_migrate import upgrade               # noqa: E402
import sqlalchemy as sa                         # noqa: E402

from app import create_app                      # noqa: E402

MIGRATIONS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "migrations")

# Two production builds can overlap (a merge, then another). The second waits
# here and then finds nothing left to apply, instead of both racing to run
# the same DDL. Any constant works; it only has to be the same every time.
MIGRATION_LOCK = 393001


def main():
    environment = os.environ.get("VERCEL_ENV")
    if environment != "production":
        print(f"vercel_build: VERCEL_ENV={environment or 'unset'}, not migrating "
              "(only production deployments apply migrations).")
        return 0

    direct_url = os.environ.get("DATABASE_URL_UNPOOLED")
    if not direct_url:
        print("vercel_build: DATABASE_URL_UNPOOLED is not set for Production. It must be "
              "the owner role's direct (non-pooler) URL; see README, 'Deploying'.",
              file=sys.stderr)
        return 1

    app = create_app()
    lock_engine = sa.create_engine(direct_url, poolclass=sa.pool.NullPool)
    # Advisory locks are PostgreSQL's; the tests run this against SQLite.
    locking = lock_engine.dialect.name == "postgresql"
    with lock_engine.connect() as lock:
        if locking:
            lock.execute(sa.text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK})
        try:
            with app.app_context():
                upgrade(directory=MIGRATIONS)
        finally:
            if locking:
                lock.execute(sa.text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK})
    print("vercel_build: migrations applied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
