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

"""Add rejection state and a bounded search lookup index.

Revision ID: 76a239b0e1fc
Revises: 9ec340c34bf0
"""

from alembic import op

revision = "76a239b0e1fc"
down_revision = "9ec340c34bf0"
branch_labels = None
depends_on = None

INDEX = "ix_ai_search_index_entity_type_embedding_hash"
TABLE = "ai_search_index"


def upgrade() -> None:
    # Preview versions of the previous revision may already contain the column and wider index.
    op.execute("ALTER TABLE ai_search_index ADD COLUMN IF NOT EXISTS embedding_rejection_hash VARCHAR(64)")
    op.drop_index(INDEX, table_name=TABLE, if_exists=True)
    op.create_index(INDEX, TABLE, ["entity_type", "embedding_hash", "entity_id"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE, if_exists=True)
    op.create_index(INDEX, TABLE, ["entity_type", "embedding_hash"])
    op.drop_column(TABLE, "embedding_rejection_hash")
