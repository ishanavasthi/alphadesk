"""manual investments

Adds `manual_investments` (issue #55): the rest of the user-supplied holdings
after B10's fixed deposits — physical gold, unlisted equity, real estate, an EPF
account held elsewhere. Unlike an FD, none of these has terms that determine a
value, so the row stores the figure the user states (`current_value`) and the
day it was true (`valued_on`). AlphaDesk never re-prices it.

`invested_amount` is nullable because the cost basis is genuinely optional: when
it is unknown the normalized `Holding` carries no P&L at all (M1 rule 2) rather
than a fabricated 100% gain. It is `Numeric`, never float, like every money
column in this schema.

**No Fernet.** These are user-owned financial records, not credentials, and an
encrypted column cannot be summed, filtered or ordered.

`user_id` is a FK onto `users` with `ON DELETE CASCADE`, so L1's delete-my-data
takes a user's manual holdings with them inside Postgres and needs no code.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-16

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = '0010'
down_revision: str | None = '0009'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'manual_investments',
        # uuid4 hex, generated server-side: two properties may share a label, and
        # the id must survive an edit that changes every other field.
        sa.Column('id', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=False),
        sa.Column('user_id', sqlmodel.sql.sqltypes.AutoString(length=255), nullable=False),
        sa.Column('kind', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=False),
        sa.Column('label', sqlmodel.sql.sqltypes.AutoString(length=120), nullable=False),
        sa.Column('invested_amount', sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column('current_value', sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column('valued_on', sa.Date(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    # Every read is "this user's rows" — the list, the holdings merge and the
    # summary block all filter on it and nothing else.
    op.create_index(
        op.f('ix_manual_investments_user_id'), 'manual_investments', ['user_id'], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_manual_investments_user_id'), table_name='manual_investments')
    op.drop_table('manual_investments')
