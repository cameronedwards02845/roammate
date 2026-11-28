import logging
import os
from logging.config import fileConfig

from flask import current_app

import sqlalchemy as sa
from sqlalchemy import pool

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
# disable_existing_loggers=False: the default turns off every logger already
# created -- including the app's own -- for the rest of the process. That is
# harmless for `flask db upgrade`, but the test suite runs migrations in the
# same process as everything else and lost the app's log output after them.
fileConfig(config.config_file_name, disable_existing_loggers=False)
logger = logging.getLogger('alembic.env')


def get_engine():
    # Flask-SQLAlchemy 3.x exposes `engine`; the template's db.get_engine()
    # is deprecated and goes away in 3.2.
    return current_app.extensions['migrate'].db.engine


def get_engine_url():
    """The URL migrations run over.

    Prefer DATABASE_URL_UNPOOLED when it is set. Neon's pooled endpoint runs
    PgBouncer in transaction mode, which does not keep session state, and
    Alembic needs it: it takes advisory locks, issues multi-statement DDL and
    relies on SET. Running a migration through the pooler fails in ways that
    never mention pooling -- a SET search_path that does not survive its own
    transaction, or a write landing on a connection another client left
    read-only. The application keeps using the pooled DATABASE_URL.
    """
    direct_url = os.environ.get("DATABASE_URL_UNPOOLED")
    if direct_url:
        return direct_url.replace('%', '%%')

    try:
        return get_engine().url.render_as_string(hide_password=False).replace(
            '%', '%%')
    except AttributeError:
        return str(get_engine().url).replace('%', '%%')


# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
config.set_main_option('sqlalchemy.url', get_engine_url())
target_db = current_app.extensions['migrate'].db

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def get_metadata():
    if hasattr(target_db, 'metadatas'):
        return target_db.metadatas[None]
    return target_db.metadata


def run_migrations_offline():
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url, target_metadata=get_metadata(), literal_binds=True
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    # this callback is used to prevent an auto-migration from being generated
    # when there are no changes to the schema
    # reference: http://alembic.zzzcomputing.com/en/latest/cookbook.html
    def process_revision_directives(context, revision, directives):
        if getattr(config.cmd_opts, 'autogenerate', False):
            script = directives[0]
            if script.upgrade_ops.is_empty():
                directives[:] = []
                logger.info('No changes in schema detected.')

    conf_args = current_app.extensions['migrate'].configure_args
    if conf_args.get("process_revision_directives") is None:
        conf_args["process_revision_directives"] = process_revision_directives

    # The generated template connects with get_engine() -- the application's
    # engine -- which ignores the URL set above. That matters once the
    # application connects as the restricted role: migrations then run as a
    # non-owner and fail with "must be owner of relation users". Build the
    # connection from the same URL the offline path uses.
    direct_url = os.environ.get("DATABASE_URL_UNPOOLED")
    if direct_url:
        connectable = sa.create_engine(direct_url, poolclass=pool.NullPool)
    else:
        connectable = get_engine()

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=get_metadata(),
            **conf_args
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
