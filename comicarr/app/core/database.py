#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Shared pagination for SQLAlchemy domain queries."""

from sqlalchemy import func, select

from comicarr.app.core import db


def paginated_query(stmt, limit=None, offset=None, count_stmt=None):
    """Execute a statement with optional pagination. Returns dict with results/total/has_more.

    ``count_stmt`` replaces the count of ``stmt``'s rows when a cheaper statement gives the same number.
    """
    current_limit = int(limit) if limit is not None else None
    current_offset = int(offset) if offset else 0
    page = stmt
    if current_limit is not None:
        page = page.limit(current_limit)
        if current_offset > 0:
            page = page.offset(current_offset)

    with db.get_engine().connect() as conn:
        results = db.fetch_at_once(conn, page)
        # A short page reaches the end, except when an empty page may be
        # past the end. In that case the offset cannot tell us the total.
        if current_limit is None:
            total = current_limit = len(results)
        elif len(results) < current_limit and (results or current_offset <= 0):
            total = max(0, current_offset) + len(results)
        else:
            if count_stmt is None:
                count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
            total = conn.execute(count_stmt).scalar() or 0

    has_more = (current_offset + len(results)) < total

    return {
        "results": results,
        "total": total,
        "limit": current_limit,
        "offset": current_offset,
        "has_more": has_more,
    }
