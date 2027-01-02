#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Record which release dates came from a MangaDex fallback.

Revision ID: 0027_mangadex_fallback_dates
Revises: 0026_issue_page_indexes
"""

import sqlalchemy as sa

from alembic import op

revision = "0027_mangadex_fallback_dates"
down_revision = "0026_issue_page_indexes"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("issues")}
    if "MangaDexFallbackDate" not in columns:
        op.add_column("issues", sa.Column("MangaDexFallbackDate", sa.String(10), nullable=True))


def downgrade():
    op.drop_column("issues", "MangaDexFallbackDate")
