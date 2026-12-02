"""lab3: energy_hourly

Revision ID: a3c1e5f0b2d4
Revises: dd373714b922
Create Date: 2026-12-01 23:40:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a3c1e5f0b2d4"
down_revision: Union[str, Sequence[str], None] = "dd373714b922"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "energy_hourly",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("luminaire_id", sa.UUID(), nullable=False),
        sa.Column("hour_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("profile_id", sa.UUID(), nullable=True),
        sa.Column("overridden", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("covered_seconds", sa.REAL(), nullable=False),
        sa.Column("on_seconds", sa.REAL(), nullable=False),
        sa.Column("brightness_seconds", sa.REAL(), nullable=False),
        sa.Column("energy_wh", sa.REAL(), nullable=False),
        sa.Column("baseline_wh", sa.REAL(), nullable=False),
        sa.Column("motion_events", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["luminaire_id"], ["luminaires.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["profile_id"], ["brightness_profiles.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_energy_lum_hour", "energy_hourly", ["luminaire_id", "hour_start"])


def downgrade() -> None:
    op.drop_index("ix_energy_lum_hour", table_name="energy_hourly")
    op.drop_table("energy_hourly")
