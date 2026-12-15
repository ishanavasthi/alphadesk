"""mutual-fund reference data: fund_reference + fund_nav

Adds our own MF reference database (issue #43, card B4), filled by the daily
AMFI NAV file:

- `fund_reference` — one row per AMFI scheme code: ISINs, name, AMC, the raw
  AMFI category header and its normalized SEBI bucket, plan and option.
- `fund_nav` — the dated NAV history per scheme, `UNIQUE (scheme_code,
  nav_date)` so the daily append is an idempotent upsert.

Both are **cross-user market data**: no `user_id`, no FK into `users`, and
deliberately absent from `DELETE /account`'s cascade. One person's erasure must
not delete the fund universe everyone else is grouped against.

`fund_nav` deliberately has **no FK to `fund_reference`**: it is append-only
history that cannot be re-acquired, and an FK cascade from a rebuildable
reference table would be able to erase it.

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
        'fund_reference',
        sa.Column('scheme_code', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=False),
        sa.Column('isin_growth', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=True),
        sa.Column(
            'isin_reinvestment', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=True
        ),
        sa.Column('scheme_name', sa.Text(), nullable=False),
        sa.Column('amc', sqlmodel.sql.sqltypes.AutoString(length=255), nullable=False),
        sa.Column('category_raw', sa.Text(), nullable=False),
        sa.Column(
            'category_normalized', sqlmodel.sql.sqltypes.AutoString(length=255), nullable=True
        ),
        sa.Column('plan', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=True),
        sa.Column('option', sqlmodel.sql.sqltypes.AutoString(length=64), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('scheme_code'),
    )
    op.create_index(
        op.f('ix_fund_reference_isin_growth'), 'fund_reference', ['isin_growth'], unique=False
    )
    op.create_index(
        op.f('ix_fund_reference_isin_reinvestment'),
        'fund_reference',
        ['isin_reinvestment'],
        unique=False,
    )
    op.create_index(op.f('ix_fund_reference_amc'), 'fund_reference', ['amc'], unique=False)
    op.create_index(
        op.f('ix_fund_reference_category_normalized'),
        'fund_reference',
        ['category_normalized'],
        unique=False,
    )
    op.create_index(op.f('ix_fund_reference_plan'), 'fund_reference', ['plan'], unique=False)

    op.create_table(
        'fund_nav',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('scheme_code', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=False),
        sa.Column('nav_date', sa.Date(), nullable=False),
        sa.Column('nav', sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column('source', sqlmodel.sql.sqltypes.AutoString(length=16), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('scheme_code', 'nav_date', name='uq_fund_nav_scheme_date'),
    )
    op.create_index(op.f('ix_fund_nav_nav_date'), 'fund_nav', ['nav_date'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_fund_nav_nav_date'), table_name='fund_nav')
    op.drop_table('fund_nav')
    op.drop_index(op.f('ix_fund_reference_plan'), table_name='fund_reference')
    op.drop_index(op.f('ix_fund_reference_category_normalized'), table_name='fund_reference')
    op.drop_index(op.f('ix_fund_reference_amc'), table_name='fund_reference')
    op.drop_index(op.f('ix_fund_reference_isin_reinvestment'), table_name='fund_reference')
    op.drop_index(op.f('ix_fund_reference_isin_growth'), table_name='fund_reference')
    op.drop_table('fund_reference')
