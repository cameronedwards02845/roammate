"""account invitations

FR-PE-011: an organizer can invite an account found by name, in-app,
alongside email and link invites. A third kind, ACCOUNT, addressed by
invitee_id; and declined_at, so an invitee can say no to a personal
(EMAIL or ACCOUNT) invite. Additive: existing rows are untouched.

Revision ID: d5f9b2a1c3e4
Revises: c4e8a1f0b2d3
Create Date: 2026-11-30 06:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd5f9b2a1c3e4'
down_revision = 'c4e8a1f0b2d3'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('invitations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('invitee_id', sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column('declined_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.create_foreign_key('fk_invitation_invitee', 'users', ['invitee_id'], ['id'],
                                    ondelete='CASCADE')
        batch_op.create_index('ix_invitation_invitee', ['invitee_id'], unique=False)
        batch_op.drop_constraint('ck_invitation_kind', type_='check')
        batch_op.create_check_constraint('ck_invitation_kind',
                                         "kind IN ('EMAIL', 'LINK', 'ACCOUNT')")


def downgrade():
    op.execute("DELETE FROM invitations WHERE kind = 'ACCOUNT'")
    with op.batch_alter_table('invitations', schema=None) as batch_op:
        batch_op.drop_constraint('ck_invitation_kind', type_='check')
        batch_op.create_check_constraint('ck_invitation_kind', "kind IN ('EMAIL', 'LINK')")
        batch_op.drop_index('ix_invitation_invitee')
        batch_op.drop_constraint('fk_invitation_invitee', type_='foreignkey')
        batch_op.drop_column('declined_at')
        batch_op.drop_column('invitee_id')
