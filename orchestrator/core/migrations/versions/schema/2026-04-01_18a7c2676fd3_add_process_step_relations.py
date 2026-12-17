# Copyright 2019-2026 SURF, GÉANT.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Add process_step_relations table and parallel columns on process_steps.

Revision ID: 18a7c2676fd3
Revises: 9ec340c34bf0
Create Date: 2026-05-27 10:00:00.000000

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy_utils import UUIDType

# revision identifiers, used by Alembic.
revision = "18a7c2676fd3"
down_revision = "9ec340c34bf0"
branch_labels = None
depends_on = None

CONSTRAINT_NAME = "ck_process_steps_branch_kind_count_set_together"


def upgrade() -> None:
    op.add_column("process_steps", sa.Column("branch_count", sa.Integer(), nullable=True))
    op.add_column("process_steps", sa.Column("branch_kind", sa.String(length=50), nullable=True))
    op.add_column(
        "process_steps",
        sa.Column("branches_completed", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    # NOT VALID, so that no scan of process_steps is needed: both columns are new and NULL on every existing row,
    # and the constraint still applies to every new row.
    op.create_check_constraint(
        CONSTRAINT_NAME,
        "process_steps",
        "(branch_kind IS NULL) = (branch_count IS NULL)",
        postgresql_not_valid=True,
    )
    op.create_table(
        "process_step_relations",
        sa.Column(
            "parent_step_id", UUIDType(), sa.ForeignKey("process_steps.stepid", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "child_step_id", UUIDType(), sa.ForeignKey("process_steps.stepid", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("order_id", sa.Integer(), primary_key=True),
        sa.Column("branch_index", sa.Integer(), nullable=False),
        sa.Column("seed_state", postgresql.JSONB(), nullable=True),
        sa.UniqueConstraint(
            "parent_step_id", "branch_index", "order_id", name="uq_process_step_relations_branch_position"
        ),
    )


def downgrade() -> None:
    op.drop_constraint(CONSTRAINT_NAME, "process_steps", type_="check")
    op.drop_table("process_step_relations")
    op.drop_column("process_steps", "branches_completed")
    op.drop_column("process_steps", "branch_count")
    op.drop_column("process_steps", "branch_kind")
