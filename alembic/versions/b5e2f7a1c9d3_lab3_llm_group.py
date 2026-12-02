"""lab3: llm_drafts.group_id

Revision ID: b5e2f7a1c9d3
Revises: a3c1e5f0b2d4
Create Date: 2026-12-02 20:30:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b5e2f7a1c9d3"
down_revision: Union[str, Sequence[str], None] = "a3c1e5f0b2d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("llm_drafts", sa.Column("group_id", sa.UUID(), nullable=True))
    op.create_foreign_key("llm_drafts_group_id_fkey", "llm_drafts", "luminaire_groups",
                          ["group_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("llm_drafts_group_id_fkey", "llm_drafts", type_="foreignkey")
    op.drop_column("llm_drafts", "group_id")
