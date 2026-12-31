#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Index what the Library, Wanted and Releases pages look for in the issues.

Library and Wanted read the row of every Wanted issue only to count them for
each series. Releases read the row of every Wanted, snatched and downloaded
issue to find the few of one week. Those rows lie all over the issues table, so
the first visit after a restart waited for most of the table to come from the
disk.

SQLite only. The conditions are Status = 'Wanted' and ReleaseDate IS NOT NULL,
written so that only a query that repeats them uses the index (WANTED_ISSUES and
DATED_ISSUES in tables.py). MySQL has no partial indexes, and full indexes there
and on PostgreSQL could change the plan and the order of other lists.

Revision ID: 0026_issue_page_indexes
Revises: 0025_storyarcs_empty_rows
"""

import sqlalchemy as sa

from alembic import op

revision = "0026_issue_page_indexes"
down_revision = "0025_storyarcs_empty_rows"
branch_labels = None
depends_on = None

_INDEXES = (
    ("issues_wanted", ["Status", "ComicID"], "(\"Status\" || '') = 'Wanted'"),
    ("issues_release_date", ["ReleaseDate"], "(\"ReleaseDate\" || '') IS NOT NULL"),
)


def _existing(bind):
    """Names of the indexes on issues, or None where this revision has nothing to do."""
    inspector = sa.inspect(bind)
    if bind.dialect.name != "sqlite" or "issues" not in inspector.get_table_names():
        return None
    return {index["name"] for index in inspector.get_indexes("issues")}


def upgrade():
    # A fresh database has them from the baseline, which creates today's schema. A start
    # that was cut off can have one of them.
    existing = _existing(op.get_bind())
    if existing is None:
        return
    for name, columns, condition in _INDEXES:
        if name not in existing:
            op.create_index(name, "issues", columns, sqlite_where=sa.text(condition))


def downgrade():
    existing = _existing(op.get_bind()) or ()
    for name, _columns, _condition in _INDEXES:
        if name in existing:
            op.drop_index(name, table_name="issues")
