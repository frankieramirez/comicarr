#  Copyright (C) 2025-2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
OPDS domain router -- Atom XML catalog feeds for OPDS-compatible readers.

"""

import glob
import io
import os
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape, quoteattr

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, select

from comicarr.app.common import dates as common_dates
from comicarr.app.common.library_roots import is_servable_library_file
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.file_response import ComicFileResponse
from comicarr.app.core.security import require_opds_auth
from comicarr.app.core.tables import annuals, comics, issues, manga_volumes, readlist, snatched, storyarcs
from comicarr.app.imports.scanutil import COMIC_EXTENSIONS
from comicarr.app.manga.manga_parser import plain_letters
from comicarr.app.manga.volumes import COVERING
from comicarr.app.metadata import service as metadata_service
from comicarr.app.metadata.cover_thumbs import CoverWidth, cover_response
from comicarr.app.opds import solid_pages
from comicarr.app.opds.service import (
    MOST_PAGES_AT_ONCE,
    comic_pages,
    mark_issue_read,
    open_archive,
    page_count,
    resize_page,
)
from comicarr.app.series import service as series_service
from comicarr.app.storyarcs import service as storyarcs_service

router = APIRouter(prefix="/opds", tags=["opds"])

# Pages waiting to be resized must not use up the threads that the rest of the app is served from.
_resized_pages = CapacityLimiter(MOST_PAGES_AT_ONCE)

OPDS_MEDIA = "application/atom+xml; profile=opds-catalog"
SEARCH_MEDIA = "application/opensearchdescription+xml"
_MAX_SEARCH_LENGTH = 200
_MAX_PAGE_SIZE = 1000


def _opds_base():
    """Return the path the OPDS router is served under, without a trailing slash.

    The router is always mounted at ``router.prefix``; HTTP_ROOT is kept as a
    leading segment for installs behind a reverse proxy that strips it.
    """
    http_root = (runtime.current().config.HTTP_ROOT or "/").strip("/")
    return ("/" + http_root if http_root else "") + router.prefix


def _opds_root():
    """Return the OPDS catalog root path (the registered ``/`` route)."""
    return _opds_base() + "/"


def _opds_url(*segments, **params):
    """Build a link to a registered OPDS route.

    Each segment is percent-encoded as a single path segment, and params become
    a query string. Values are not XML-escaped here: the feed renderer escapes
    attribute values exactly once with ``quoteattr()``.
    """
    path = _opds_base()
    for segment in segments:
        path += "/" + quote(str(segment), safe="")
    query = [(key, value) for key, value in params.items() if value is not None]
    if query:
        path += "?" + urlencode(query)
    return path


def _page_links(segments, index, page_size, total, **params):
    """Return next/previous links for a paged feed at the given route."""
    links = []
    if total > index + page_size:
        links.append(_next_link(_opds_url(*segments, index=index + page_size, **params)))
    if index >= page_size:
        # The first page's canonical URL carries no index, matching its self link.
        links.append(_prev_link(_opds_url(*segments, index=(index - page_size) or None, **params)))
    return links


# About 4 MB of paths and counts, or more than 300 feed pages.
_MAX_PAGE_COUNTS = 10_000


def _pse_count(fileloc):
    """Page count for the OPDS-PSE stream link; 0 when the archive can't be read.

    Counting reads the start of a CBZ's index, but one place per page in a CBR,
    which has no index: about 1,000 for a feed of 30. So a count is kept until
    the file's size or times change. A failure is not: the disk can recover.
    """
    counts = runtime.current().opds_page_counts
    # Taken before the read, so a file replaced during it is counted again.
    try:
        info = os.stat(fileloc)
    except OSError:
        return 0
    identity = info.st_size, info.st_mtime_ns, info.st_ctime_ns
    known = counts.get(fileloc)
    if known and known[0] == identity:
        return known[1]
    count = _read_page_count(fileloc)
    if count:
        if len(counts) >= _MAX_PAGE_COUNTS:
            counts.clear()
        counts[fileloc] = identity, count
    return count


def _read_page_count(fileloc):
    """Open an archive and count its pages; 0 when it can't be read.

    One missing or corrupt file must not take down the whole feed it is listed in.
    """
    try:
        cb, _ = open_archive(fileloc)
    except Exception as e:
        logger.fdebug("[OPDS] Cannot open %s for page streaming: %s" % (fileloc, e))
        return 0
    if cb is None:
        return 0
    try:
        return page_count(cb)
    except Exception as e:
        logger.fdebug("[OPDS] Cannot count pages in %s: %s" % (fileloc, e))
        return 0
    finally:
        cb.close()


def _issue_links(issue_id, filename):
    """Return the acquisition and page-stream hrefs for an issue file."""
    href = _opds_url("issues", issue_id, file=filename)
    # OPDS-PSE: the reader substitutes {pageNumber}; braces must stay literal.
    stream = _opds_url("stream", issue_id, file=filename) + "&page={pageNumber}"
    return href, stream


def _volume_pages(volume_id, path):
    """The page count and page-stream link of a manga volume, or nothing for one that is only downloaded.

    A CBZ lists its pages in one place. A CBR has to be read at each of about
    200 pages to count them, and again at each page turn.
    """
    pages = _pse_count(path) if path.lower().endswith(".cbz") else 0
    if not pages:
        return {}
    return {"pse_count": pages, "stream": _opds_url("stream", volume_id) + "?page={pageNumber}"}


def _reading_order(name):
    """Sort key that puts page 2 before page 10; names whose numbers are equally long keep their plain order."""
    *before, end = re.split("([0-9]+)", name)
    key = []
    for text, digits in zip(before[::2], before[1::2], strict=True):
        number = digits.lstrip("0")
        key += [text + "0", len(number), number]  # The 0 compares the place of a number with other characters.
    return [*key, end], name


def _get_link(href=None, ltype=None, rel=None, title=None):
    parts = []
    if href:
        parts.append("href=%s" % quoteattr(href))
    if ltype:
        parts.append("type=%s" % quoteattr(ltype))
    if rel:
        parts.append("rel=%s" % quoteattr(rel))
    if title:
        parts.append("title=%s" % quoteattr(title))
    return "<link %s/>" % " ".join(parts)


def _file_media_type(extension):
    return {
        ".cbr": "application/x-cbr",
        ".rar": "application/x-cbr",
        ".cbz": "application/x-cbz",
        ".zip": "application/x-cbz",
        ".pdf": "application/pdf",
    }.get(extension, "application/octet-stream")


def _entry_xml(entry):
    """Render a single OPDS <entry> element.

    All text content is escaped via xml.sax.saxutils.escape() and all
    href attribute values via quoteattr() to prevent XML injection.
    """
    lines = ["<entry>"]
    lines.append("  <title>%s</title>" % escape(str(entry.get("title", ""))))
    lines.append("  <id>%s</id>" % escape(str(entry.get("id", ""))))
    lines.append("  <updated>%s</updated>" % escape(str(entry.get("updated", ""))))
    if entry.get("author"):
        lines.append("  <author><name>%s</name></author>" % escape(str(entry["author"])))
    if entry.get("content"):
        lines.append('  <content type="text">%s</content>' % escape(str(entry["content"])))
    href = entry.get("href", "")
    kind = entry.get("kind", "navigation")
    rel = entry.get("rel", "subsection")
    if kind == "acquisition":
        link_type = "application/atom+xml; profile=opds-catalog; kind=acquisition"
    else:
        link_type = "application/atom+xml; profile=opds-catalog; kind=navigation"
    if rel == "file":
        ext = os.path.splitext(href.split("file=")[-1] if "file=" in href else href)[1].lower()
        mime = entry.get("file_media_type") or _file_media_type(ext)
        lines.append(
            '  <link href=%s type=%s rel="http://opds-spec.org/acquisition"/>' % (quoteattr(href), quoteattr(mime))
        )
    else:
        lines.append("  <link href=%s type=%s rel=%s/>" % (quoteattr(href), quoteattr(link_type), quoteattr(rel)))
    if entry.get("stream"):
        lines.append(
            '  <link href=%s type="image/jpeg"'
            ' rel="http://vaemendis.net/opds-pse/stream"'
            ' pse:count="%s"/>' % (quoteattr(entry["stream"]), entry.get("pse_count", 0))
        )
    if entry.get("image"):
        lines.append('  <link href=%s type="image/jpeg" rel="http://opds-spec.org/image"/>' % quoteattr(entry["image"]))
    if entry.get("thumbnail"):
        lines.append(
            '  <link href=%s type="image/jpeg" rel="http://opds-spec.org/image/thumbnail"/>'
            % quoteattr(entry["thumbnail"])
        )
    lines.append("</entry>")
    return "\n".join(lines)


def _feed_xml(feed):
    """Render a complete Atom/OPDS feed document from a feed dict.

    Text content is escaped; attribute values use quoteattr().
    """
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom"'
        ' xmlns:opds="http://opds-spec.org/2010/catalog"'
        ' xmlns:pse="http://vaemendis.net/opds-pse/ns">',
        "  <title>%s</title>" % escape(str(feed.get("title", ""))),
        "  <id>%s</id>" % escape(str(feed.get("id", ""))),
        "  <updated>%s</updated>" % escape(str(feed.get("updated", ""))),
    ]
    for link in feed.get("links", []):
        lines.append(
            "  "
            + _get_link(
                href=link.get("href"),
                ltype=link.get("type"),
                rel=link.get("rel"),
                title=link.get("title"),
            )
        )
    for entry in feed.get("entries", []):
        lines.append(_entry_xml(entry))
    lines.append("</feed>")
    return "\n".join(lines)


def _xml_response(feed):
    """Return a Response with the correct OPDS content type."""
    return Response(content=_feed_xml(feed), media_type=OPDS_MEDIA)


def _error_xml(message):
    """Return an XML error response."""
    xml = "<feed><error>%s</error></feed>" % escape(message)
    return Response(content=xml, media_type="text/xml", status_code=400)


def _page_size():
    # With 0 every page would be empty and link to itself as the next one.
    return max(1, min(runtime.current().config.OPDS_PAGESIZE, _MAX_PAGE_SIZE))


def _nav_link(ltype="application/atom+xml; profile=opds-catalog; kind=navigation"):
    return ltype


def _start_link(opdsroot):
    return {"href": opdsroot, "type": _nav_link(), "rel": "start", "title": "Home"}


def _self_link(href):
    return {"href": href, "type": _nav_link(), "rel": "self"}


def _search_link():
    return {"href": _opds_url("opensearch.xml"), "type": SEARCH_MEDIA, "rel": "search", "title": "Search"}


def _next_link(href):
    return {"href": href, "type": _nav_link(), "rel": "next"}


def _prev_link(href):
    return {"href": href, "type": _nav_link(), "rel": "previous"}


def _with_issue_name(title, name):
    """Add the issue's own title, which many issues lack. Adding a series stores that as the text "None"."""
    return title if name in (None, "", "None") else "%s - %s" % (title, name)


def _owned_volume_files():
    return (
        manga_volumes.c.Status.in_(COVERING) & manga_volumes.c.Location.is_not(None) & (manga_volumes.c.Location != "")
    )


def _series_with_owned_volumes():
    stmt = (
        select(manga_volumes.c.ComicID, func.max(manga_volumes.c.updated_at).label("updated_at"))
        .where(_owned_volume_files())
        .group_by(manga_volumes.c.ComicID)
    )
    return {row["ComicID"]: row["updated_at"] for row in db.select_all(stmt)}


def _volume_file(series_dir, location):
    if not series_dir or not location or os.path.splitext(location)[1].lower() not in COMIC_EXTENSIONS:
        return None
    path = os.path.join(series_dir, location)
    if is_servable_library_file(path, runtime.current().config) and os.path.isfile(path):
        return path
    return None


def _owned_volume_path(volume_id):
    volume = db.select_one(
        select(manga_volumes.c.Location, comics.c.ComicLocation)
        .join(comics, comics.c.ComicID == manga_volumes.c.ComicID)
        .where(manga_volumes.c.VolumeID == volume_id, _owned_volume_files())
    )
    return _volume_file(volume["ComicLocation"], volume["Location"]) if volume else None


def _volume_order(row):
    number = row["VolumeNumber"]
    try:
        numeric = Decimal(number)
        if numeric.is_finite():
            return (0, -numeric, row["VolumeID"])
    except InvalidOperation:
        pass
    return (1, Decimal(0), row["VolumeID"])


def _volume_media_type(path):
    extension = os.path.splitext(path)[1].lower()
    return "application/x-cb7" if extension == ".cb7" else _file_media_type(extension)


def _series_covers(comic_id):
    """The full and the small cover that Comicarr keeps for a series, or nothing before it has one."""
    cache_dir = getattr(runtime.current().config, "CACHE_DIR", None)
    if not cache_dir or not os.path.isfile(os.path.join(cache_dir, "%s.jpg" % comic_id)):
        return {}
    return {
        "image": _opds_url("covers", comic_id),
        "thumbnail": _opds_url("covers", comic_id, w=CoverWidth.LARGE.value),
    }


def _with_series_covers(entries):
    return [{**entry, **_series_covers(entry["comic_id"])} for entry in entries]


def _issue_covers(issue):
    """An issue's own cover at its provider, or else the cover of its series.

    A chapter and an annual have none. An issue without a picture is stored with the text "None".
    """
    image, thumbnail = (None if url == "None" else url for url in (issue.get("ImageURL_ALT"), issue.get("ImageURL")))
    if not image and not thumbnail:
        return _series_covers(issue["ComicID"])
    return {"image": image, "thumbnail": thumbnail}


def _volume_entry(comic, volume, path):
    """The feed entry of an owned manga volume whose file is at ``path``."""
    return {
        "title": f"{comic['ComicName']} Volume {volume['VolumeNumber']}",
        "id": "urn:comicarr:manga-volume:" + volume["VolumeID"],
        "updated": volume["updated_at"],
        "href": _opds_url("volumes", volume["VolumeID"]),
        "file_media_type": _volume_media_type(volume["Location"]),
        "kind": "acquisition",
        "rel": "file",
        **_series_covers(comic["ComicID"]),
        **_volume_pages(volume["VolumeID"], path),
    }


# Count groups including one group for NULL. COUNT(DISTINCT column) would
# drop that group. Reuse the statement, reading fresh counts on every visit.
_PUBLISHERS = select(comics.c.ComicPublisher).group_by(comics.c.ComicPublisher).subquery()
_ARC_IDS = select(storyarcs.c.CV_ArcID).distinct().subquery()
_NAVIGATION_COUNTS = select(
    select(func.count()).select_from(_PUBLISHERS).scalar_subquery().label("publishers"),
    select(func.count()).select_from(_ARC_IDS).scalar_subquery().label("arcs"),
    select(func.count()).select_from(readlist).scalar_subquery().label("readlist"),
)


# Without its own route, an address typed without the last slash gets the web page.
@router.get("", dependencies=[Depends(require_opds_auth)])
@router.get("/", dependencies=[Depends(require_opds_auth)])
def opds_root(request: Request, ctx: AppContext = Depends(get_context)):
    """OPDS catalog root -- navigation feed."""
    opdsroot = _opds_root()
    feed = {}
    feed["title"] = "Comicarr OPDS"
    feed["id"] = str(request.url).replace("/", ":")
    feed["updated"] = common_dates.now()
    links = []
    entries = []

    links.append(_start_link(opdsroot))
    links.append(_search_link())
    links.append(_self_link(opdsroot))

    counts = db.select_one(_NAVIGATION_COUNTS)

    entries.append(
        {
            "title": "Recent Additions",
            "id": "Recent",
            "updated": common_dates.now(),
            "content": "Recently Added Issues",
            "href": _opds_url("recent"),
            "kind": "acquisition",
            "rel": "subsection",
        }
    )

    if counts["publishers"] > 0:
        entries.append(
            {
                "title": "Publishers (%s)" % counts["publishers"],
                "id": "Publishers",
                "updated": common_dates.now(),
                "content": "List of Comic Publishers",
                "href": _opds_url("publishers"),
                "kind": "navigation",
                "rel": "subsection",
            }
        )

    comics_list = series_service.havetotals()
    owned_volumes = _series_with_owned_volumes()
    count = sum(1 for c in comics_list if (c["haveissues"] or 0) > 0 or c["ComicID"] in owned_volumes)
    if count > -1:
        entries.append(
            {
                "title": "All Titles (%s)" % count,
                "id": "AllTitles",
                "updated": common_dates.now(),
                "content": "List of All Comics",
                "href": _opds_url("titles"),
                "kind": "navigation",
                "rel": "subsection",
            }
        )

    if counts["arcs"] > 0:
        entries.append(
            {
                "title": "Story Arcs (%s)" % counts["arcs"],
                "id": "StoryArcs",
                "updated": common_dates.now(),
                "content": "List of Story Arcs",
                "href": _opds_url("storyarcs"),
                "kind": "navigation",
                "rel": "subsection",
            }
        )

    if counts["readlist"] > 0:
        entries.append(
            {
                "title": "Read List (%s)" % counts["readlist"],
                "id": "ReadList",
                "updated": common_dates.now(),
                "content": "Current Read List",
                "href": _opds_url("readlist"),
                "kind": "navigation",
                "rel": "subsection",
            }
        )

    grabbag = runtime.current().config.GRABBAG_DIR
    oneofflist = glob.glob(os.path.join(grabbag, "*")) if grabbag else []
    if len(oneofflist) > 0:
        entries.append(
            {
                "title": "One-Offs (%s)" % len(oneofflist),
                "id": "OneOffs",
                "updated": common_dates.now(),
                "content": "OneOffs",
                "href": _opds_url("oneoffs"),
                "kind": "navigation",
                "rel": "subsection",
            }
        )

    feed["links"] = links
    feed["entries"] = entries
    return _xml_response(feed)


@router.get("/publishers", dependencies=[Depends(require_opds_auth)])
def opds_publishers(
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS publishers list."""
    opdsroot = _opds_root()
    page_size = _page_size()
    feed = {}
    feed["title"] = "Comicarr OPDS - Publishers"
    feed["id"] = "Publishers"
    feed["updated"] = common_dates.now()
    links = [_start_link(opdsroot), _self_link(_opds_url("publishers", index=index or None))]
    entries = []

    with db.get_engine().connect() as conn:
        stmt = select(comics.c.ComicPublisher).group_by(comics.c.ComicPublisher)
        publishers = [dict(row._mapping) for row in conn.execute(stmt)]

    comics_list = series_service.havetotals()
    owned_volumes = _series_with_owned_volumes()
    for publisher in publishers:
        lastupdated = "0000-00-00"
        totaltitles = 0
        for comic in comics_list:
            if comic["ComicPublisher"] == publisher["ComicPublisher"] and (
                (comic["haveissues"] or 0) > 0 or comic["ComicID"] in owned_volumes
            ):
                totaltitles += 1
                updated = comic["DateAdded"] or owned_volumes.get(comic["ComicID"])
                if updated:
                    lastupdated = max(lastupdated, updated)
        if totaltitles > 0:
            entries.append(
                {
                    "title": "%s (%s)" % (publisher["ComicPublisher"], totaltitles),
                    "id": "publisher:%s" % publisher["ComicPublisher"],
                    "updated": lastupdated,
                    "content": "%s (%s)" % (publisher["ComicPublisher"], totaltitles),
                    "href": _opds_url("publishers", publisher["ComicPublisher"]),
                    "kind": "navigation",
                    "rel": "subsection",
                }
            )

    links.extend(_page_links(["publishers"], index, page_size, len(entries)))

    feed["links"] = links
    feed["entries"] = entries[index : (index + page_size)]
    return _xml_response(feed)


@router.get("/titles", dependencies=[Depends(require_opds_auth)])
def opds_all_titles(
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS all titles list."""
    return _series_feed("titles", "All Titles", "AllTitles", index, series_service.havetotals())


@router.get("/opensearch.xml", dependencies=[Depends(require_opds_auth)])
def opds_search_description():
    """Tell a reading app the address to search at."""
    template = _opds_url("search") + "?q={searchTerms}"  # The app fills in the braces, so they stay literal.
    return Response(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">\n'
        "  <ShortName>Comicarr</ShortName>\n"
        "  <Description>Search the series in your library</Description>\n"
        "  <InputEncoding>UTF-8</InputEncoding>\n"
        "  <OutputEncoding>UTF-8</OutputEncoding>\n"
        "  <Url type=%s template=%s/>\n"
        "</OpenSearchDescription>" % (quoteattr("application/atom+xml;profile=opds-catalog"), quoteattr(template)),
        media_type=SEARCH_MEDIA,
    )


_OTHER_NAMES = select(comics.c.ComicID, comics.c.AlternateSearch).where(comics.c.AlternateSearch.is_not(None))


@router.get("/search", dependencies=[Depends(require_opds_auth)])
def opds_search(
    q: str = Query("", max_length=_MAX_SEARCH_LENGTH),
    index: int = Query(0, ge=0),
):
    """The series whose names, other names or year hold every word of ``q``; every series without a word."""
    wanted = _search_text(q)
    words = wanted.split()
    other_names = {row["ComicID"]: row["AlternateSearch"] for row in db.select_all(_OTHER_NAMES)}
    first, others = [], []
    for comic in series_service.havetotals():
        name = _search_text(comic["ComicName"])
        names = "%s %s" % (name, _search_text(other_names.get(comic["ComicID"])))
        text = "%s %s %s" % (names, comic["ComicYear"], names.replace(" ", ""))  # "spiderman" finds Spider-Man.
        if all(word in text for word in words):
            (first if (name + " ").startswith(wanted + " ") else others).append(comic)
    # Not ``q`` itself: it can hold characters that XML has no way to write.
    return _series_feed("search", "Search: %s" % wanted, "Search:%s" % wanted, index, first + others, q=q)


def _search_text(name):
    """``name`` in small letters and single spaces, without accents and punctuation."""
    name = str(name or "")
    if not name.isascii():
        name = plain_letters(name).replace("\u2019", "'")
    name = name.lower().replace("'", "").replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", name))


def _series_feed(route, title, feed_id, index, comics_list, **params):
    """One page of those series that have files."""
    opdsroot = _opds_root()
    page_size = _page_size()
    feed = {}
    feed["title"] = "Comicarr OPDS - %s" % title
    feed["id"] = feed_id
    feed["updated"] = common_dates.now()
    links = [
        _start_link(opdsroot),
        _search_link(),
        _self_link(_opds_url(route, index=index or None, **params)),
    ]
    entries = []

    owned_volumes = _series_with_owned_volumes()
    for comic in comics_list:
        if (comic["haveissues"] or 0) > 0 or comic["ComicID"] in owned_volumes:
            entries.append(
                {
                    "title": "%s (%s) (comicID: %s)" % (comic["ComicName"], comic["ComicYear"], comic["ComicID"]),
                    "id": "comic:%s (%s) [%s]" % (comic["ComicName"], comic["ComicYear"], comic["ComicID"]),
                    "updated": comic["DateAdded"] or owned_volumes.get(comic["ComicID"]) or common_dates.now(),
                    "content": "%s (%s)" % (comic["ComicName"], comic["ComicYear"]),
                    "href": _opds_url("comics", comic["ComicID"]),
                    "kind": "acquisition",
                    "rel": "subsection",
                    "comic_id": comic["ComicID"],
                }
            )

    links.extend(_page_links([route], index, page_size, len(entries), **params))

    feed["links"] = links
    feed["entries"] = _with_series_covers(entries[index : (index + page_size)])
    return _xml_response(feed)


@router.get("/publishers/{publisher:path}", dependencies=[Depends(require_opds_auth)])
def opds_publisher(
    publisher: str,
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS publisher detail -- comics from a specific publisher."""
    opdsroot = _opds_root()
    page_size = _page_size()
    links = [_start_link(opdsroot), _self_link(_opds_url("publishers", publisher, index=index or None))]
    entries = []

    allcomics = series_service.havetotals()
    owned_volumes = _series_with_owned_volumes()
    for comic in allcomics:
        if comic["ComicPublisher"] == publisher and (
            (comic["haveissues"] or 0) > 0 or comic["ComicID"] in owned_volumes
        ):
            entries.append(
                {
                    "title": "%s (%s)" % (comic["ComicName"], comic["ComicYear"]),
                    "id": "comic:%s (%s)" % (comic["ComicName"], comic["ComicYear"]),
                    "updated": comic["DateAdded"] or owned_volumes.get(comic["ComicID"]) or common_dates.now(),
                    "content": "%s (%s)" % (comic["ComicName"], comic["ComicYear"]),
                    "href": _opds_url("comics", comic["ComicID"]),
                    "kind": "acquisition",
                    "rel": "subsection",
                    "comic_id": comic["ComicID"],
                }
            )

    feed = {}
    pubname = "%s (%s)" % (publisher, len(entries))
    feed["title"] = "Comicarr OPDS - %s" % pubname
    feed["id"] = "publisher:%s" % publisher
    feed["updated"] = common_dates.now()

    links.extend(_page_links(["publishers", publisher], index, page_size, len(entries)))

    feed["links"] = links
    feed["entries"] = _with_series_covers(entries[index : (index + page_size)])
    return _xml_response(feed)


@router.get("/comics/{comic_id}", dependencies=[Depends(require_opds_auth)])
def opds_comic(
    comic_id: str,
    index: int = Query(0, ge=0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS series detail with manga volumes and individual issues."""
    opdsroot = _opds_root()
    page_size = _page_size()
    links = []
    entries = []

    with db.get_engine().connect() as conn:
        stmt = select(comics).where(comics.c.ComicID == comic_id)
        result = [dict(row._mapping) for row in conn.execute(stmt)]
        comic = result[0] if result else None
    if not comic:
        return _error_xml("Comic Not Found")

    with db.get_engine().connect() as conn:
        stmt = select(issues).where(issues.c.ComicID == comic_id).order_by(issues.c.Int_IssueNumber.desc())
        issues_list = [dict(row._mapping) for row in conn.execute(stmt)]

    if runtime.current().config.ANNUALS_ON:
        with db.get_engine().connect() as conn:
            stmt = select(annuals).where(annuals.c.ComicID == comic_id)
            annuals_list = [dict(row._mapping) for row in conn.execute(stmt)]
    else:
        annuals_list = []

    for annual in annuals_list:
        issues_list.append(annual)

    volumes = db.select_all(select(manga_volumes).where(manga_volumes.c.ComicID == comic_id, _owned_volume_files()))
    available_volumes = [
        (volume, path)
        for volume in sorted(volumes, key=_volume_order)
        if (path := _volume_file(comic["ComicLocation"], volume["Location"]))
    ]
    volume_locations = {volume["Location"] for volume, _ in available_volumes}
    issues_list = [issue for issue in issues_list if issue["Location"] and issue["Location"] not in volume_locations]
    for volume, path in available_volumes[index : index + page_size]:
        entries.append(_volume_entry(comic, volume, path))
    volume_count = len(available_volumes)
    issue_start = max(0, index - volume_count)
    if issue_start <= len(issues_list):
        subset = issues_list[issue_start : issue_start + page_size - len(entries)]
        for issue in subset:
            if "DateAdded" in issue and issue["DateAdded"]:
                updated = issue["DateAdded"]
            else:
                updated = issue["ReleaseDate"]
            if "ReleaseComicID" not in issue:
                title = "%s (%s) #%s" % (issue["ComicName"], comic["ComicYear"], issue["Issue_Number"])
            else:
                title = "Annual %s" % issue["Issue_Number"]
            title = _with_issue_name(title, issue["IssueName"])

            fileloc = os.path.join(comic["ComicLocation"], issue["Location"])
            if not os.path.isfile(fileloc):
                logger.debug("Missing File: %s" % fileloc)
                continue

            pse_count = _pse_count(fileloc)

            href, stream = _issue_links(issue["IssueID"], issue["Location"])
            entries.append(
                {
                    "title": title,
                    "id": "comic:%s (%s) [%s] - %s"
                    % (issue["ComicName"], comic["ComicYear"], comic["ComicID"], issue["Issue_Number"]),
                    "updated": updated,
                    "href": href,
                    "stream": stream,
                    "pse_count": pse_count,
                    "kind": "acquisition",
                    "rel": "file",
                    **_issue_covers(issue),
                }
            )

    feed = {}
    comicname = "%s" % comic["ComicName"]
    feed["title"] = "Comicarr OPDS - %s" % comicname
    feed["id"] = "comic:%s (%s)" % (comic["ComicName"], comic["ComicYear"])
    feed["updated"] = comic["DateAdded"]
    links.append(_start_link(opdsroot))
    links.append(_self_link(_opds_url("comics", comic_id, index=index or None)))
    links.extend(_page_links(["comics", comic_id], index, page_size, volume_count + len(issues_list)))

    feed["links"] = links
    feed["entries"] = entries
    return _xml_response(feed)


_MOST_RECENTS = 120


def _with_files_not_downloaded_here(downloads):
    """Add the newest of the other files in the library, as far as there is room beside the downloads.

    An imported library has no download history. When a file arrived is not
    recorded, only when its issue or series was added. A volume's own date is
    that of the last rescan. Dates can be NULL, which some databases sort first.
    """
    room = _MOST_RECENTS - len(downloads)
    if room <= 0:
        return downloads
    issue_added = func.coalesce(issues.c.DateAdded, "")
    series_added = func.coalesce(comics.c.DateAdded, "")
    owned = db.select_all(
        select(issues.c.IssueID, issues.c.ComicID, issues.c.Location, issue_added.label("DateAdded"))
        .where(issues.c.Status.in_(sorted(COVERING)), issues.c.Location.is_not(None), issues.c.Location != "")
        .order_by(issue_added.desc(), func.coalesce(issues.c.ReleaseDate, "").desc(), issues.c.IssueID)
        .limit(_MOST_RECENTS)
    )
    volumes = db.select_all(
        select(
            manga_volumes.c.VolumeID,
            manga_volumes.c.VolumeNumber,
            manga_volumes.c.ComicID,
            manga_volumes.c.Location,
            series_added.label("DateAdded"),
        )
        .join(comics, comics.c.ComicID == manga_volumes.c.ComicID)
        .where(_owned_volume_files())
        .order_by(series_added.desc(), manga_volumes.c.VolumeID)
        .limit(_MOST_RECENTS)
    )
    owned += [{**row, "IssueID": row["VolumeID"]} for row in sorted(volumes, key=_volume_order)]

    # A manga volume from ComicVine is an issue and a volume with one file.
    ids = {row["IssueID"] for row in downloads if row["IssueID"]}
    listed = db.select_all(select(issues.c.ComicID, issues.c.Location).where(issues.c.IssueID.in_(ids)))
    listed += db.select_all(
        select(manga_volumes.c.ComicID, manga_volumes.c.Location).where(manga_volumes.c.VolumeID.in_(ids))
    )
    files = {(row["ComicID"], row["Location"]) for row in listed}

    def day(row):
        return str(row["DateAdded"] or "")[:10]

    others = []
    for row in sorted(owned, key=day, reverse=True):
        file = row["ComicID"], row["Location"]
        if row["IssueID"] not in ids and file not in files:
            files.add(file)
            others.append(row)
    # Within a day the downloads come first.
    return sorted([*downloads, *others[:room]], key=day, reverse=True)


@router.get("/recent", dependencies=[Depends(require_opds_auth)])
def opds_recent(
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS recent additions feed."""
    opdsroot = _opds_root()
    page_size = _page_size()
    links = []
    entries = []

    # One row per issue: a re-grab or a manual post-process leaves several
    # history rows for the same IssueID, and each would list it again.
    latest = func.max(snatched.c.DateAdded).label("DateAdded")
    with db.get_engine().connect() as conn:
        stmt = (
            select(snatched.c.IssueID, snatched.c.ComicID, latest)
            .where(snatched.c.Status.in_(["Post-Processed", "Downloaded"]))
            .group_by(snatched.c.IssueID, snatched.c.ComicID)
            .order_by(latest.desc(), snatched.c.IssueID)
            .limit(_MOST_RECENTS)
        )
        recents = [dict(row._mapping) for row in conn.execute(stmt)]
    recents = _with_files_not_downloaded_here(recents)

    if index <= len(recents):
        number = 1
        subset = recents[index : (index + page_size)]

        issue_ids = [r["IssueID"] for r in subset if r.get("IssueID")]
        comic_ids = [r["ComicID"] for r in subset if r.get("ComicID")]

        issues_lookup = {}
        annuals_lookup = {}
        comics_lookup = {}

        if issue_ids:
            with db.get_engine().connect() as conn:
                rows = [
                    dict(row._mapping) for row in conn.execute(select(issues).where(issues.c.IssueID.in_(issue_ids)))
                ]
                for row in rows:
                    issues_lookup[row["IssueID"]] = row

                missing_ids = [iid for iid in issue_ids if iid not in issues_lookup]
                if missing_ids:
                    rows = [
                        dict(row._mapping)
                        for row in conn.execute(select(annuals).where(annuals.c.IssueID.in_(missing_ids)))
                    ]
                    for row in rows:
                        annuals_lookup[row["IssueID"]] = row

        if comic_ids:
            with db.get_engine().connect() as conn:
                rows = [
                    dict(row._mapping) for row in conn.execute(select(comics).where(comics.c.ComicID.in_(comic_ids)))
                ]
                for row in rows:
                    comics_lookup[row["ComicID"]] = row

        volumes_lookup = {
            row["VolumeID"]: row
            for row in db.select_all(
                select(manga_volumes).where(manga_volumes.c.VolumeID.in_(issue_ids), _owned_volume_files())
            )
        }

        for issue_rec in subset:
            volume = volumes_lookup.get(issue_rec["IssueID"])
            if volume:
                comic = comics_lookup.get(issue_rec["ComicID"])
                path = _volume_file(comic["ComicLocation"], volume["Location"]) if comic else None
                if path:
                    entry = _volume_entry(comic, volume, path)
                    entry["title"] = "%03d: %s" % (index + number, entry["title"])
                    entry["updated"] = issue_rec["DateAdded"]
                    entries.append(entry)
                number += 1
                continue
            issuebook = issues_lookup.get(issue_rec["IssueID"])
            if not issuebook:
                issuebook = annuals_lookup.get(issue_rec["IssueID"])
            comic = comics_lookup.get(issue_rec["ComicID"])

            updated = issue_rec["DateAdded"]

            if issuebook:
                if "ReleaseComicID" not in list(issuebook.keys()):
                    title = "%03d: %s #%s" % (index + number, issuebook["ComicName"], issuebook["Issue_Number"])
                    if issuebook["DateAdded"] is None:
                        dates = "In stores %s" % issuebook["ReleaseDate"]
                    else:
                        dates = "Added to Comicarr %s, in stores %s" % (
                            issuebook["DateAdded"],
                            issuebook["ReleaseDate"],
                        )
                else:
                    title = "%03d: %s Annual %s" % (index + number, issuebook["ComicName"], issuebook["Issue_Number"])
                    dates = "In stores %s" % issuebook["ReleaseDate"]
                title = "%s (%s)" % (_with_issue_name(title, issuebook["IssueName"]), dates)

                number += 1
                if not issuebook["Location"] or comic is None:
                    continue
                location = issuebook["Location"]
                fileloc = os.path.join(comic["ComicLocation"], issuebook["Location"])
                if not os.path.isfile(fileloc):
                    logger.debug("Missing File: %s" % fileloc)
                    continue

                pse_count = _pse_count(fileloc)

                href, stream = _issue_links(issuebook["IssueID"], location)
                entries.append(
                    {
                        "title": title,
                        "id": "comic:%s (%s) - %s"
                        % (issuebook["ComicName"], comic["ComicYear"], issuebook["Issue_Number"]),
                        "updated": updated,
                        "href": href,
                        "stream": stream,
                        "pse_count": pse_count,
                        "kind": "acquisition",
                        "rel": "file",
                        **_issue_covers(issuebook),
                    }
                )

    feed = {}
    feed["title"] = "Comicarr OPDS - New Arrivals"
    feed["id"] = "New Arrivals"
    feed["updated"] = common_dates.now()
    links.append(_start_link(opdsroot))
    links.append(_self_link(_opds_url("recent", index=index or None)))
    links.extend(_page_links(["recent"], index, page_size, len(recents)))

    feed["links"] = links
    feed["entries"] = entries
    return _xml_response(feed)


@router.api_route("/issues/{issue_id}", methods=["GET", "HEAD"], dependencies=[Depends(require_opds_auth)])
def opds_issue(
    request: Request,
    issue_id: str,
    file: str = Query(None),
    ctx: AppContext = Depends(get_context),
):
    """OPDS issue detail -- resolve file location for download."""
    file_path, filename, resolved_issue_id = _resolve_issue_file(issue_id)
    if file_path is None:
        return _error_xml("Issue Not Found")

    if not is_servable_library_file(file_path, runtime.current().config):
        return Response(status_code=403)

    if request.method != "HEAD":  # Asks for the size or name only.
        mark_issue_read(resolved_issue_id, filename)

    return ComicFileResponse(
        path=file_path,
        filename=filename,
        media_type="application/octet-stream",
    )


@router.get("/covers/{comic_id}", dependencies=[Depends(require_opds_auth)])
async def opds_series_cover(
    comic_id: str,
    request: Request,
    w: CoverWidth | None = Query(None),
    ctx: AppContext = Depends(get_context),
):
    """The cover that Comicarr keeps for a series. Never asks a provider."""
    path = await to_thread.run_sync(metadata_service.cached_artwork, ctx, comic_id)
    if path is None:
        raise HTTPException(404, "Cover unavailable.")
    return await cover_response(request, path, w)


@router.api_route("/volumes/{volume_id:path}", methods=["GET", "HEAD"], dependencies=[Depends(require_opds_auth)])
def opds_volume(volume_id: str):
    """Serve the registered file of an owned manga volume."""
    path = _owned_volume_path(volume_id)
    if path is None:
        raise HTTPException(404, "Manga volume unavailable.")
    return ComicFileResponse(path, filename=os.path.basename(path), media_type=_volume_media_type(path))


@router.get("/stream/{issue_id:path}", dependencies=[Depends(require_opds_auth)])
async def opds_stream(
    issue_id: str,
    file: str = Query(None),
    page: int = Query(None),
    width: int = Query(None),
    ctx: AppContext = Depends(get_context),
):
    """OPDS Page Streaming Extension 1.0 endpoint.

    Streams individual pages from a comic archive for compatible readers.
    """
    limiter = None if width is None else _resized_pages
    return await to_thread.run_sync(_page_response, issue_id, page, width, limiter=limiter)


def _page_response(issue_id, page, width):
    file_path = _resolve_issue_file(issue_id)[0]
    is_volume = file_path is None
    if is_volume:
        file_path = _owned_volume_path(issue_id)
    if file_path is None:
        return _error_xml("Issue Not Found")

    if not is_servable_library_file(file_path, runtime.current().config):
        return Response(status_code=403)

    if page is None:
        return _error_xml("No page number specified")

    try:
        cb, _ = open_archive(file_path)
    except Exception as e:
        logger.fdebug("[OPDS] Cannot open %s for page streaming: %s" % (file_path, e))
        cb = None
    if cb is None:
        return _error_xml("Can't open archive")

    page_names = comic_pages(cb)
    if is_volume:
        # A reading app that opened the whole volume put "Chapter 2" before "Chapter 10" itself.
        page_names.sort(key=_reading_order)
    if page < 0 or page >= len(page_names):
        return _error_xml("Page out of range")

    page_name = page_names[page]
    kept = solid_pages.read_page(cb, file_path, page_name)
    with cb.open(page_name) if kept is None else io.BytesIO(kept) as ifile:
        if width is not None:
            from PIL import Image

            img = Image.open(ifile)
            img_width, img_height = img.size
            if width < img_width:
                iformat = "jpeg"
                data = resize_page(img, iformat, width)
            else:
                ifile.seek(0)
                iformat = img.format.lower() if img.format else "jpeg"
                data = ifile.read()
        else:
            ext = os.path.splitext(page_name)[1][1:]
            iformat = ext if ext else "jpeg"
            data = ifile.read()

    return Response(content=data, media_type="image/%s" % iformat)


# Match the catalog IDs to StoryArcID even when an issue's own CV_ArcID
# differs. The old per-ID lookup included rows with NULL IDs.
_CATALOG_ARCS = select(storyarcs.c.CV_ArcID).distinct().subquery()
_ARC_DOWNLOADS = (
    select(_CATALOG_ARCS.c.CV_ArcID, storyarcs.c.StoryArc, storyarcs.c.IssueDate, storyarcs.c.Status)
    .select_from(_CATALOG_ARCS.join(storyarcs, storyarcs.c.StoryArcID.is_not_distinct_from(_CATALOG_ARCS.c.CV_ArcID)))
    .where(storyarcs.c.Status == "Downloaded")
)


@router.get("/storyarcs", dependencies=[Depends(require_opds_auth)])
def opds_storyarcs(
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS story arcs listing."""
    from operator import itemgetter

    opdsroot = _opds_root()
    page_size = _page_size()
    links = []
    entries = []
    # Keep the catalog ID order for ties when sorting by name.
    arc_ids = storyarcs_service.listStoryArcs()
    by_id = {}
    if arc_ids:
        with db.get_engine().connect() as conn:
            for arc_id, name, date, status in conn.execute(_ARC_DOWNLOADS):
                if status != "Downloaded":  # Some databases compare strings case-insensitively.
                    continue
                if arc_id not in by_id:
                    by_id[arc_id] = {"StoryArcID": arc_id, "IssueCount": 0, "updated": "0000-00-00"}
                arc = by_id[arc_id]
                arc["StoryArcName"] = name
                arc["IssueCount"] += 1
                arc["updated"] = max(arc["updated"], date)

    arcs = sorted((by_id[key] for key in arc_ids if key in by_id), key=itemgetter("StoryArcName"))
    subset = arcs[index : (index + page_size)]
    for arc in subset:
        entries.append(
            {
                "title": "%s (%s)" % (arc["StoryArcName"], arc["IssueCount"]),
                "id": "storyarc:%s" % arc["StoryArcID"],
                "updated": arc["updated"],
                "content": "%s (%s)" % (arc["StoryArcName"], arc["IssueCount"]),
                "href": _opds_url("storyarcs", arc["StoryArcID"]),
                "kind": "acquisition",
                "rel": "subsection",
            }
        )

    feed = {}
    feed["title"] = "Comicarr OPDS - Story Arcs"
    feed["id"] = "StoryArcs"
    feed["updated"] = common_dates.now()
    links.append(_start_link(opdsroot))
    links.append(_self_link(_opds_url("storyarcs", index=index or None)))
    links.extend(_page_links(["storyarcs"], index, page_size, len(arcs)))

    feed["links"] = links
    feed["entries"] = entries
    return _xml_response(feed)


@router.get("/storyarcs/{arc_id}", dependencies=[Depends(require_opds_auth)])
def opds_storyarc(
    arc_id: str,
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS story arc detail -- issues in reading order."""
    opdsroot = _opds_root()
    page_size = _page_size()
    links = []
    entries = []

    with db.get_engine().connect() as conn:
        stmt = select(storyarcs).where(storyarcs.c.StoryArcID == arc_id).order_by(storyarcs.c.ReadingOrder)
        arclist = [dict(row._mapping) for row in conn.execute(stmt)]

    all_issue_ids = [b["IssueID"] for b in arclist if b.get("IssueID")]
    issues_lookup = {}
    annuals_lookup = {}
    comics_lookup = {}

    if all_issue_ids:
        with db.get_engine().connect() as conn:
            rows = [
                dict(row._mapping) for row in conn.execute(select(issues).where(issues.c.IssueID.in_(all_issue_ids)))
            ]
            for row in rows:
                issues_lookup[row["IssueID"]] = row

            missing_ids = [iid for iid in all_issue_ids if iid not in issues_lookup]
            if missing_ids:
                rows = [
                    dict(row._mapping)
                    for row in conn.execute(select(annuals).where(annuals.c.IssueID.in_(missing_ids)))
                ]
                for row in rows:
                    annuals_lookup[row["IssueID"]] = row

        all_comic_ids = set()
        for row in issues_lookup.values():
            if row.get("ComicID"):
                all_comic_ids.add(row["ComicID"])
        for row in annuals_lookup.values():
            if row.get("ComicID"):
                all_comic_ids.add(row["ComicID"])

        if all_comic_ids:
            with db.get_engine().connect() as conn:
                rows = [
                    dict(row._mapping)
                    for row in conn.execute(select(comics).where(comics.c.ComicID.in_(list(all_comic_ids))))
                ]
                for row in rows:
                    comics_lookup[row["ComicID"]] = row

    newarclist = []
    arcname = ""
    for book in arclist:
        arcname = book["StoryArc"]
        fileexists = False
        issue = {}
        issue["ReadingOrder"] = book["ReadingOrder"]
        issue["Title"] = "%s #%s" % (book["ComicName"], book["IssueNumber"])
        issue["IssueID"] = book["IssueID"]
        issue["fileloc"] = ""
        if book["Location"]:
            issue["fileloc"] = book["Location"]
            fileexists = True
            issue["filename"] = os.path.split(book["Location"])[1]
            issue["image"] = None
            issue["thumbnail"] = None
            issue["updated"] = book["IssueDate"]
        else:
            bookentry = issues_lookup.get(book["IssueID"])
            if bookentry:
                if bookentry["Location"]:
                    comic = comics_lookup.get(bookentry["ComicID"])
                    if comic:
                        fileexists = True
                        issue["fileloc"] = os.path.join(comic["ComicLocation"], bookentry["Location"])
                        issue["filename"] = bookentry["Location"]
                        issue["image"] = bookentry["ImageURL_ALT"]
                        issue["thumbnail"] = bookentry["ImageURL"]
                if bookentry["DateAdded"]:
                    issue["updated"] = bookentry["DateAdded"]
                else:
                    issue["updated"] = bookentry["IssueDate"]
            else:
                annualentry = annuals_lookup.get(book["IssueID"])
                if annualentry:
                    if annualentry["Location"]:
                        comic = comics_lookup.get(annualentry["ComicID"])
                        if comic:
                            fileexists = True
                            issue["fileloc"] = os.path.join(comic["ComicLocation"], annualentry["Location"])
                            issue["filename"] = annualentry["Location"]
                            issue["image"] = None
                            issue["thumbnail"] = None
                            issue["updated"] = annualentry["IssueDate"]

        if issue["fileloc"] and not os.path.isfile(issue["fileloc"]):
            fileexists = False
        if fileexists:
            newarclist.append(issue)

    if len(newarclist) > 0:
        if index <= len(newarclist):
            subset = newarclist[index : (index + page_size)]
            for issue in subset:
                fileloc = issue["fileloc"]
                pse_count = _pse_count(fileloc)
                href, stream = _issue_links(issue["IssueID"], issue["filename"])
                entries.append(
                    {
                        "title": "%s - %s" % (issue["ReadingOrder"], issue["Title"]),
                        "id": "comic:%s" % issue["IssueID"],
                        "updated": issue["updated"],
                        "href": href,
                        "stream": stream,
                        "pse_count": pse_count,
                        "kind": "acquisition",
                        "rel": "file",
                        "image": issue["image"],
                        "thumbnail": issue["thumbnail"],
                    }
                )

    feed = {}
    feed["title"] = "Comicarr OPDS - %s" % arcname
    feed["id"] = "storyarc:%s" % arc_id
    feed["updated"] = common_dates.now()
    links.append(_start_link(opdsroot))
    links.append(_self_link(_opds_url("storyarcs", arc_id, index=index or None)))
    links.extend(_page_links(["storyarcs", arc_id], index, page_size, len(newarclist)))

    feed["links"] = links
    feed["entries"] = entries
    return _xml_response(feed)


@router.get("/readlist", dependencies=[Depends(require_opds_auth)])
def opds_readlist(
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS reading list feed."""
    opdsroot = _opds_root()
    page_size = _page_size()
    links = []
    entries = []

    with db.get_engine().connect() as conn:
        stmt = select(readlist).where(readlist.c.Status != "Read")
        rlist = [dict(row._mapping) for row in conn.execute(stmt)]

    rl_issue_ids = [b["IssueID"] for b in rlist if b.get("IssueID")]
    rl_comic_ids = [b["ComicID"] for b in rlist if b.get("ComicID")]

    rl_issues_lookup = {}
    rl_annuals_lookup = {}
    rl_comics_lookup = {}

    if rl_issue_ids:
        with db.get_engine().connect() as conn:
            rows = [
                dict(row._mapping) for row in conn.execute(select(issues).where(issues.c.IssueID.in_(rl_issue_ids)))
            ]
            for row in rows:
                rl_issues_lookup[row["IssueID"]] = row

            missing_ids = [iid for iid in rl_issue_ids if iid not in rl_issues_lookup]
            if missing_ids:
                rows = [
                    dict(row._mapping)
                    for row in conn.execute(select(annuals).where(annuals.c.IssueID.in_(missing_ids)))
                ]
                for row in rows:
                    rl_annuals_lookup[row["IssueID"]] = row

    if rl_comic_ids:
        with db.get_engine().connect() as conn:
            rows = [
                dict(row._mapping) for row in conn.execute(select(comics).where(comics.c.ComicID.in_(rl_comic_ids)))
            ]
            for row in rows:
                rl_comics_lookup[row["ComicID"]] = row

    readlist_items = []
    for book in rlist:
        fileexists = False
        issue = {}
        issue["Title"] = "%s #%s" % (book["ComicName"], book["Issue_Number"])
        issue["IssueID"] = book["IssueID"]
        comic = rl_comics_lookup.get(book["ComicID"])
        bookentry = rl_issues_lookup.get(book["IssueID"])
        if bookentry:
            if bookentry["Location"] and comic:
                fileexists = True
                issue["fileloc"] = os.path.join(comic["ComicLocation"], bookentry["Location"])
                issue["filename"] = bookentry["Location"]
                issue["image"] = bookentry["ImageURL_ALT"]
                issue["thumbnail"] = bookentry["ImageURL"]
            if bookentry["DateAdded"]:
                issue["updated"] = bookentry["DateAdded"]
            else:
                issue["updated"] = bookentry["IssueDate"]
        else:
            annualentry = rl_annuals_lookup.get(book["IssueID"])
            if annualentry:
                if annualentry["Location"] and comic:
                    fileexists = True
                    issue["fileloc"] = os.path.join(comic["ComicLocation"], annualentry["Location"])
                    issue["filename"] = annualentry["Location"]
                    issue["image"] = None
                    issue["thumbnail"] = None
                    issue["updated"] = annualentry["IssueDate"]
        if fileexists and not os.path.isfile(issue.get("fileloc", "")):
            fileexists = False
        if fileexists:
            readlist_items.append(issue)

    if len(readlist_items) > 0:
        if index <= len(readlist_items):
            subset = readlist_items[index : (index + page_size)]
            for issue in subset:
                fileloc = issue["fileloc"]
                if not os.path.isfile(fileloc):
                    logger.debug("Missing File: %s" % fileloc)
                    continue
                pse_count = _pse_count(fileloc)
                href, stream = _issue_links(issue["IssueID"], issue["filename"])
                entries.append(
                    {
                        "title": issue["Title"],
                        "id": "comic:%s" % issue["IssueID"],
                        "updated": issue["updated"],
                        "href": href,
                        "stream": stream,
                        "pse_count": pse_count,
                        "kind": "acquisition",
                        "rel": "file",
                        "image": issue["image"],
                        "thumbnail": issue["thumbnail"],
                    }
                )

    feed = {}
    feed["title"] = "Comicarr OPDS - ReadList"
    feed["id"] = "ReadList"
    feed["updated"] = common_dates.now()
    links.append(_start_link(opdsroot))
    links.append(_self_link(_opds_url("readlist", index=index or None)))
    links.extend(_page_links(["readlist"], index, page_size, len(readlist_items)))

    feed["links"] = links
    feed["entries"] = entries
    return _xml_response(feed)


@router.get("/oneoffs", dependencies=[Depends(require_opds_auth)])
def opds_oneoffs(
    index: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """OPDS one-offs / grab bag listing."""
    opdsroot = _opds_root()
    page_size = _page_size()
    links = []
    entries = []

    grabbag = runtime.current().config.GRABBAG_DIR
    flist = glob.glob(os.path.join(grabbag, "*")) if grabbag else []
    readlist_items = []
    for book in flist:
        issue = {}
        issue["Title"] = book
        issue["IssueID"] = book
        issue["fileloc"] = book
        issue["updated"] = common_dates.now()
        if os.path.isfile(issue["fileloc"]):
            readlist_items.append(issue)

    if len(readlist_items) > 0:
        if index <= len(readlist_items):
            subset = readlist_items[index : (index + page_size)]
            for issue in subset:
                entries.append(
                    {
                        "title": issue["Title"],
                        "id": "comic:%s" % issue["IssueID"],
                        "updated": issue["updated"],
                        "href": _opds_url("oneoffs", os.path.basename(issue["fileloc"])),
                        "kind": "acquisition",
                        "rel": "file",
                    }
                )

    feed = {}
    feed["title"] = "Comicarr OPDS - One-Offs"
    feed["id"] = "OneOffs"
    feed["updated"] = common_dates.now()
    links.append(_start_link(opdsroot))
    links.append(_self_link(_opds_url("oneoffs", index=index or None)))
    links.extend(_page_links(["oneoffs"], index, page_size, len(readlist_items)))

    feed["links"] = links
    feed["entries"] = entries
    return _xml_response(feed)


@router.get("/oneoffs/{filename}", dependencies=[Depends(require_opds_auth)])
def opds_oneoff_file(
    filename: str,
    ctx: AppContext = Depends(get_context),
):
    """Download one file from the grab-bag (one-offs) folder by its name."""
    grabbag = runtime.current().config.GRABBAG_DIR
    if not grabbag or not os.path.isdir(grabbag):
        return _error_xml("Issue Not Found")

    # Serve only a name the folder listing itself returns, so the request
    # never contributes to the path: no separators, no "..", no other folder.
    listed = next((name for name in os.listdir(grabbag) if name == filename), None)
    if listed is None:
        return _error_xml("Issue Not Found")

    file_path = os.path.join(grabbag, listed)
    if not os.path.isfile(file_path):
        return _error_xml("Issue Not Found")
    if not is_servable_library_file(file_path, runtime.current().config):
        return Response(status_code=403)

    return ComicFileResponse(path=file_path, filename=listed, media_type="application/octet-stream")


def _resolve_issue_file(issue_id):
    """Resolve the file path for an issue ID.

    Checks storyarcs, issues, then annuals -- mirroring the original
    _Issue method. Returns (file_path, filename, issue_id) or
    (None, None, None) if not found.
    """

    with db.get_engine().connect() as conn:
        stmt = select(storyarcs).where(
            storyarcs.c.IssueID == issue_id,
            storyarcs.c.Location.isnot(None),
        )
        result = [dict(row._mapping) for row in conn.execute(stmt)]
        issue = result[0] if result else None

    if issue:
        return issue["Location"], os.path.split(issue["Location"])[1], issue["IssueID"]

    with db.get_engine().connect() as conn:
        stmt = select(issues).where(issues.c.IssueID == issue_id)
        result = [dict(row._mapping) for row in conn.execute(stmt)]
        issue = result[0] if result else None

    if not issue:
        with db.get_engine().connect() as conn:
            stmt = select(annuals).where(annuals.c.IssueID == issue_id)
            result = [dict(row._mapping) for row in conn.execute(stmt)]
            issue = result[0] if result else None
        if not issue:
            return None, None, None

    with db.get_engine().connect() as conn:
        stmt = select(comics).where(comics.c.ComicID == issue["ComicID"])
        result = [dict(row._mapping) for row in conn.execute(stmt)]
        comic = result[0] if result else None

    if not comic:
        return None, None, None

    if not comic["ComicLocation"] or not issue["Location"]:
        return None, None, None

    file_path = os.path.join(comic["ComicLocation"], issue["Location"])
    return file_path, os.path.basename(issue["Location"]), issue["IssueID"]
