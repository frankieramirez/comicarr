#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.


"""Series tools."""

from collections import Counter
from typing import Annotated, Literal

from mcp_types import CallToolResult, ToolAnnotations
from pydantic import Field

from comicarr.app.activity import producers as activity
from comicarr.app.common import series_kind
from comicarr.app.mcp.contracts import (
    ContractError,
    IssueId,
    IssuesStatusChange,
    IssueStatusChange,
    Limit,
    Offset,
    Provider,
    SeriesAdded,
    SeriesGroup,
    SeriesId,
    SeriesKind,
    SeriesPage,
    SeriesRefreshQueued,
    SeriesStatus,
    SeriesStatusChange,
    SeriesSummary,
    paging,
    tool_result,
)
from comicarr.app.mcp.tools.activity import page_summary
from comicarr.app.mcp.tools.issue_selection import SETTABLE_STATUSES, NumberSelection, is_settable, issue_state
from comicarr.app.search import service as search_service
from comicarr.app.series import service as series_service

ACTOR = "mcp"


def _kind(row) -> str:
    if series_kind.is_manga(row):
        return "manga"
    if series_kind.is_magazine(row):
        return "magazine"
    return "comic"


def _summary(row) -> SeriesSummary:
    year = row.get("ComicYear")
    return SeriesSummary(
        series_id=str(row["ComicID"]),
        name=row.get("ComicName") or "",
        year=str(year) if year not in (None, "") else None,
        publisher=row.get("ComicPublisher"),
        kind=_kind(row),
        status=row.get("Status"),
        have=int(row.get("Have") or 0),
        total=int(row.get("Total") or 0),
        latest_issue=row.get("LatestIssue"),
    )


def _refuse_ended(status):
    if status == "Ended":
        raise ContractError("invalid_argument", "Comicarr does not store which series have ended.")


def _series_group(name, rows) -> SeriesGroup:
    counts = [(int(row.get("Have") or 0), int(row.get("Total") or 0)) for row in rows]
    return SeriesGroup(
        name=name,
        series=len(rows),
        have=sum(have for have, _total in counts),
        total=sum(total for _have, total in counts),
        wanted=sum(int(row.get("Wanted") or 0) for row in rows),
        complete=sum(1 for have, total in counts if 0 < total <= have),
    )


def _series_groups(rows, group_by, limit, offset) -> SeriesPage:
    group_of = {
        "publisher": lambda row: str(row.get("ComicPublisher") or "").strip(),
        "kind": _kind,
        "status": lambda row: row.get("Status"),
    }[group_by]
    grouped = {}
    for row in rows:
        grouped.setdefault(group_of(row) or "Unknown", []).append(row)
    groups = sorted(
        (_series_group(name, members) for name, members in grouped.items()),
        key=lambda group: (-group.series, group.name),
    )
    page = groups[offset : offset + limit]
    return SeriesPage(
        series=[], groups=page, totals=_series_group("all", rows), **paging(offset, len(page), len(groups))
    )


def register(server, get_ctx):
    """Add the series tools to ``server``; ``get_ctx`` returns the live AppContext."""

    @server.tool(
        name="list_series",
        title="List series",
        description=(
            "List the series in the library, filtered by name, kind, status and publisher. With group_by, "
            "count them instead: series, issues on disk, Wanted issues and complete series, by group and in all."
        ),
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def list_series(
        name: Annotated[
            str | None, Field(description="Part of the series name, any case. The year may follow it.")
        ] = None,
        kind: Annotated[SeriesKind | None, Field(description="comic (includes magazines), manga or magazine.")] = None,
        status: Annotated[
            SeriesStatus | None, Field(description="Series status. Comicarr does not store Ended.")
        ] = None,
        publisher: Annotated[str | None, Field(min_length=1, description="Part of the publisher, any case.")] = None,
        group_by: Annotated[
            Literal["publisher", "kind", "status"] | None, Field(description="Count by publisher, kind or status.")
        ] = None,
        limit: Limit = 25,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, SeriesPage]:
        filters = {"name": name, "kind": kind, "status": status, "publisher": publisher}
        if group_by:
            page = _series_groups(series_service.list_matching_comics(get_ctx(), **filters), group_by, limit, offset)
            if not page.totals.series:
                _refuse_ended(status)
            return tool_result(
                page,
                "%d series, %d of %d issues on disk, %d Wanted, %d complete; %s"
                % (
                    page.totals.series,
                    page.totals.have,
                    page.totals.total,
                    page.totals.wanted,
                    page.totals.complete,
                    page_summary("groups", len(page.groups), page),
                ),
            )
        result = series_service.list_comics(get_ctx(), limit=limit, offset=offset, **filters)
        rows = result["comics"]
        if not result["pagination"]["total"]:
            _refuse_ended(status)
        page = SeriesPage(
            series=[_summary(row) for row in rows],
            **paging(offset, len(rows), result["pagination"]["total"]),
        )
        return tool_result(page, page_summary("series", len(rows), page))

    @server.write_tool(
        name="set_issue_status",
        title="Set issue status",
        description="Mark one issue or annual Wanted (Comicarr searches for it) or Skipped (it stops).",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
    )
    def set_issue_status(
        issue_id: IssueId,
        status: Annotated[Literal["wanted", "skipped"], Field(description="wanted or skipped.")],
    ) -> Annotated[CallToolResult, IssueStatusChange]:
        ctx = get_ctx()
        current = series_service.get_issue_status(ctx, issue_id)
        if current is None:
            raise ContractError("not_found", "No issue or annual has id %s." % issue_id)
        wanted = status.capitalize()
        changed = current["status"] != wanted
        # Always write: the service also records operator intent, which can
        # differ from Status (a Skipped row may still carry search intent).
        result = series_service.set_issue_status(ctx, issue_id, status, ACTOR, entity_type=current["entity_type"])
        if not result.get("success"):
            raise ContractError("not_found", "No issue or annual has id %s." % issue_id)
        if changed:
            activity.emit_status_change(current["entity_type"], issue_id, wanted, actor=ACTOR)
        change = IssueStatusChange(
            issue_id=issue_id, entity_type=current["entity_type"], status=wanted, changed=changed
        )
        verb = "Marked" if changed else "Already"
        return tool_result(change, "%s %s %s %s." % (verb, current["entity_type"], issue_id, wanted))

    @server.write_tool(
        name="set_issues_status",
        title="Set the status of several issues",
        description=(
            "Mark issues of one series Wanted or Skipped by number, such as 1-20, or all of them. Only Wanted and "
            "Skipped issues change; issues on disk, on their way, Failed or Ignored, and annuals, are left alone."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
    )
    def set_issues_status(
        series_id: SeriesId,
        status: Annotated[Literal["wanted", "skipped"], Field(description="wanted or skipped.")],
        numbers: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2000,
                description="Issue numbers and ranges, such as 12 or 1-20, 25; or all for the whole series.",
            ),
        ],
        max_changes: Annotated[
            int,
            Field(
                ge=1,
                description="Change nothing when more issues than this would change. Raise it only if the operator agrees.",
            ),
        ] = 100,
    ) -> Annotated[CallToolResult, IssuesStatusChange]:
        ctx = get_ctx()
        selection = None if numbers.strip().lower() == "all" else NumberSelection(numbers)
        found = series_service.list_series_issues(
            ctx,
            series_id,
            only=lambda row: not row.get("annual") and (selection is None or selection.matches(row)),
            limit=None,
        )
        if found is None:
            raise ContractError("not_found", "No series has id %s." % series_id)
        rows = found["issues"][::-1]  # the oldest first
        if not rows:
            raise ContractError("not_found", "Series %s has no such issue. Nothing was changed." % series_id)
        target = status.capitalize()
        settable = [row for row in rows if is_settable(row)]
        changing = [row for row in settable if row["legacyStatus"] != target or issue_state(row) != target]
        if len(changing) > max_changes:
            raise ContractError(
                "invalid_argument",
                "This would mark %d issues %s, more than max_changes (%d). Nothing was changed. "
                "Ask the operator, then name fewer issues or raise max_changes." % (len(changing), target, max_changes),
            )
        written = series_service.bulk_set_issue_status(
            ctx,
            [str(row["id"]) for row in changing],
            status,
            ACTOR,
            entity_type="issue",
            # An issue can have been grabbed or imported since it was read.
            only_from_status=SETTABLE_STATUSES,
        )
        done = {result["id"] for result in written["results"] if result["success"]}
        changed = [row for row in changing if str(row["id"]) in done]
        for row in changed:
            activity.emit_status_change("issue", str(row["id"]), target, actor=ACTOR)
        left_alone = Counter(issue_state(row) for row in rows if not is_settable(row))
        if len(changed) < len(changing):
            left_alone["Changed meanwhile"] = len(changing) - len(changed)
        change = IssuesStatusChange(
            series_id=series_id,
            status=target,
            matched=len(rows),
            changed=len(changed),
            changed_numbers=[str(row["number"]) for row in changed if row.get("number")],
            already=len(settable) - len(changing),
            left_alone=dict(left_alone),
            unknown_numbers=selection.unknown(rows) if selection else [],
        )
        return tool_result(
            change,
            "Marked %d of %d issues of series %s %s; %d were already, %d left alone."
            % (change.changed, change.matched, series_id, target, change.already, sum(left_alone.values())),
        )

    def _set_series_status(series_id, target, write):
        ctx = get_ctx()
        current = series_service.get_series_status(ctx, series_id)
        if current is None:
            raise ContractError("not_found", "No series has id %s." % series_id)
        changed = current != target
        if changed:
            if not write(ctx, series_id).get("success"):
                raise ContractError("not_found", "No series has id %s." % series_id)
            activity.emit_status_change("series", series_id, target, actor=ACTOR)
        change = SeriesStatusChange(series_id=series_id, status=target, changed=changed)
        verb = "Series %s is now %s." if changed else "Series %s was already %s."
        return tool_result(change, verb % (series_id, target))

    series_write = ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )

    @server.write_tool(
        name="pause_series",
        title="Pause series",
        description="Stop automatic searching for one series. Its issues keep their status.",
        annotations=series_write,
    )
    def pause_series(series_id: SeriesId) -> Annotated[CallToolResult, SeriesStatusChange]:
        return _set_series_status(series_id, "Paused", series_service.pause_comic)

    @server.write_tool(
        name="resume_series",
        title="Resume series",
        description="Restart automatic searching for a paused series.",
        annotations=series_write,
    )
    def resume_series(series_id: SeriesId) -> Annotated[CallToolResult, SeriesStatusChange]:
        return _set_series_status(series_id, "Active", series_service.resume_comic)

    @server.write_tool(
        name="add_series",
        title="Add series",
        description=(
            "Add a series to the library by its provider and provider id, as find_series returns them. "
            "Returns the series id at once; the add finishes in the background."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
        ),
    )
    def add_series(
        provider: Annotated[
            Provider, Field(description="comicvine or metron for comics; mangadex or myanimelist for manga.")
        ],
        provider_id: Annotated[str, Field(min_length=1, description="The series id on that provider.")],
        kind: Annotated[Literal["comic", "manga"], Field(description="comic or manga; must match the provider.")],
        want: Annotated[bool, Field(description="Mark every issue Wanted once the series is added.")] = False,
    ) -> Annotated[CallToolResult, SeriesAdded]:
        manga_provider = provider in search_service.MANGA_PROVIDERS
        if manga_provider != (kind == "manga"):
            raise ContractError(
                "invalid_argument",
                "%s is a %s provider; kind must match it." % (provider, "manga" if manga_provider else "comic"),
            )
        result = search_service.add_series_from_provider(get_ctx(), provider, provider_id, want=want)
        if not result.get("success"):
            if result.get("reason") in ("unavailable", "disabled"):
                raise ContractError(
                    "provider_unavailable", result["error"], retryable=result["reason"] == "unavailable"
                )
            raise ContractError("invalid_argument", result["error"])
        added = SeriesAdded(
            series_id=result["series_id"], already_in_library=result["already"], want_queued=result["want_queued"]
        )
        if added.already_in_library:
            return tool_result(added, "Series %s is already in the library; nothing was added." % added.series_id)
        activity.emit_series_activity("add", "started", added.series_id, actor=ACTOR)
        tail = " Its issues will be marked Wanted." if added.want_queued else ""
        return tool_result(added, "Adding series %s in the background.%s" % (added.series_id, tail))

    @server.write_tool(
        name="refresh_series",
        title="Refresh series",
        description="Re-read one series' metadata and issue list from its provider, in the background.",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
        ),
    )
    def refresh_series(series_id: SeriesId) -> Annotated[CallToolResult, SeriesRefreshQueued]:
        ctx = get_ctx()
        if series_service.get_series_status(ctx, series_id) is None:
            raise ContractError("not_found", "No series has id %s." % series_id)
        result = series_service.refresh_comic(ctx, series_id)
        if not result.get("success"):
            raise ContractError("busy", "The refresh could not be queued. Try again.", retryable=True)
        already = "Already queued" in str(result.get("message"))
        if not already:
            activity.emit_series_activity("refresh", "started", series_id, actor=ACTOR)
        queued = SeriesRefreshQueued(series_id=series_id, already_queued=already)
        verb = "was already queued" if already else "is queued"
        return tool_result(queued, "A refresh of series %s %s." % (series_id, verb))
