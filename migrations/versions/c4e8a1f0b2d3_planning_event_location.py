"""planning event location

EXT-CAL-001: a planning event gets its own location (a packing meetup at
someone's dorm), instead of showing the activity's meeting point. Nullable:
existing events have none.

Revision ID: c4e8a1f0b2d3
Revises: b7c1e0d9a4f2
Create Date: 2026-11-30 05:10:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c4e8a1f0b2d3'
down_revision = 'b7c1e0d9a4f2'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('calendar_events', schema=None) as batch_op:
        batch_op.add_column(sa.Column('location', sa.String(length=300), nullable=True))


def downgrade():
    with op.batch_alter_table('calendar_events', schema=None) as batch_op:
        batch_op.drop_column('location')
