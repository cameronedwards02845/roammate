"""scripts/vercel_build.py: production deployments migrate before going live.

Run as a subprocess, the way Vercel runs it, with an environment built from
scratch so nothing from a developer's shell or .env reaches it.
"""

import os
import pathlib
import sqlite3
import subprocess
import sys

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "vercel_build.py"


def build(**env):
    keep = {k: v for k, v in os.environ.items()
            if k in ("PATH", "HOME", "SYSTEMROOT", "LANG")}
    return subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, env={**keep, **env},
                          capture_output=True, text=True, timeout=120)


def head():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


def test_preview_builds_do_not_migrate():
    result = build(VERCEL_ENV="preview")
    assert result.returncode == 0, result.stderr
    assert "not migrating" in result.stdout


def test_a_production_build_without_the_direct_url_fails():
    result = build(VERCEL_ENV="production")
    assert result.returncode == 1
    assert "DATABASE_URL_UNPOOLED" in result.stderr


def test_a_production_build_migrates_to_head(tmp_path):
    database = tmp_path / "prod.sqlite"
    url = f"sqlite:///{database}"

    result = build(VERCEL_ENV="production", DATABASE_URL=url, DATABASE_URL_UNPOOLED=url)

    assert result.returncode == 0, result.stderr
    with sqlite3.connect(database) as db:
        assert db.execute("select version_num from alembic_version").fetchone()[0] == head()

    # A second build finds nothing to do and still succeeds.
    assert build(VERCEL_ENV="production", DATABASE_URL=url,
                 DATABASE_URL_UNPOOLED=url).returncode == 0
