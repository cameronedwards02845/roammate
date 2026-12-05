"""activity feed keyset index

FR-AD-006: the home feed and browse page through activities newest first by
(created_at, id) within one university (app/pagination.py). This index
serves that order, so each page is an index range scan rather than a sort.

Revision ID: b7c1e0d9a4f2
Revises: 03e836fd8f8e
Create Date: 2026-11-29 18:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = 'b7c1e0d9a4f2'
down_revision = '03e836fd8f8e'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('activities', schema=None) as batch_op:
        batch_op.create_index('ix_activity_university_created',
                              ['university_id', 'created_at', 'id'], unique=False)


def downgrade():
    with op.batch_alter_table('activities', schema=None) as batch_op:
        batch_op.drop_index('ix_activity_university_created')
