"""allocation targets

Adds `allocation_targets` (issue #59): the user's target share per allocation
bucket, and the band each bucket may drift within before the dashboard calls it
an alert.

`bucket_key` is the bucket vocabulary the snapshot already speaks -- an
`AssetType` value, the same string `snapshot_holdings.asset_type` carries -- so
a target can be compared with a captured day without a translation table.
`UNIQUE (user_id, bucket_key)` makes the set a set: the PUT replaces it
wholesale, and the same bucket cannot be targeted twice.

`Numeric(5,2)`, never float: a percentage is read at two decimals and 100.00 has
to fit. `band_pct` is nullable on purpose -- NULL means "the reader left the
default band", which is a different fact from a band of 0.

`user_id` is a FK onto `users` with `ON DELETE CASCADE`, so L1's delete-my-data
takes a user's targets with them inside Postgres and needs no code of its own.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-16

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = '0011'
down_revision: str | None = '0010'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'allocation_targets',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sqlmodel.sql.sqltypes.AutoString(length=255), nullable=False),
        sa.Column('bucket_key', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=False),
        sa.Column('target_pct', sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column('band_pct', sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'user_id', 'bucket_key', name='uq_allocation_targets_user_bucket'
        ),
    )
    # Every read is "this user's targets" -- the set, the replace and the drift
    # comparison all filter on it and nothing else.
    op.create_index(
        op.f('ix_allocation_targets_user_id'), 'allocation_targets', ['user_id'], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_allocation_targets_user_id'), table_name='allocation_targets')
    op.drop_table('allocation_targets')
