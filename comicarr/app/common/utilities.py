#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
General-purpose utilities extracted from helpers.py.

"""

import hashlib
import re


def extract_logline(s):
    """Parse a log line into (timestamp, level, thread, message) tuple."""
    pattern = re.compile(
        r"(?P<timestamp>.*?)\s\-\s(?P<level>.*?)\s*\:\:\s(?P<thread>.*?)\s\:\s(?P<message>.*)", re.VERBOSE
    )
    match = pattern.match(s)
    if match:
        timestamp = match.group("timestamp")
        level = match.group("level")
        thread = match.group("thread")
        message = match.group("message")
        return (timestamp, level, thread, message)
    else:
        return None


def conversion(value):
    """Decode byte string to unicode using utf-8 or windows-1252."""
    if type(value) == str:
        try:
            value = value.decode("utf-8")
        except Exception:
            value = value.decode("windows-1252")
    return value


def chunker(seq, size):
    """Split a sequence into chunks of given size."""
    return [seq[pos : pos + size] for pos in range(0, len(seq), size)]


def crc(filename, sys_encoding=None):
    """Return MD5 hex digest of a filename string (not file contents).

    sys_encoding: system encoding string (passed from runtime.current().sys_encoding)
    """
    if sys_encoding is None:
        sys_encoding = "utf-8"
    try:
        filename = filename.encode(sys_encoding)
    except UnicodeEncodeError:
        filename = "invalid"
        filename = filename.encode(sys_encoding)

    return hashlib.md5(filename).hexdigest()


def get_the_hash(filepath):
    """Return SHA-1 hash from a torrent file as uppercase hex string."""
    import logging

    from comicarr.app.common.torrent_hash import info_hash_of_file

    log = logging.getLogger("comicarr")

    thehash = info_hash_of_file(filepath)
    log.info("Hash of file : " + thehash)
    return {"hash": thehash}


def log_that_exception(except_info, db=None, now_func=None, log_dir=None, tail_func=None):
    """Format and store exception info to db and log file.

    Takes dependencies as parameters to stay free of global state.
    """
    import os

    leadup = tail_func()

    gather_info = {
        "comicname": except_info.get("comicname", None),
        "issuenumber": except_info.get("issuenumber", None),
        "seriesyear": except_info.get("seriesyear", None),
        "issueid": except_info.get("issueid", None),
        "comicid": except_info.get("comicid", None),
        "searchmode": except_info.get("mode", None),
        "booktype": except_info.get("booktype", None),
        "filename": except_info.get("filename", None),
        "line_num": except_info.get("line_num", None),
        "func_name": except_info.get("func_name", None),
        "error_text": except_info.get("err_text", None),
        "error": except_info.get("err", None),
        "traceback": except_info.get("traceback", None),
    }

    logdate = now_func()
    db.upsert("exceptions_log", gather_info, {"date": logdate})

    from sqlalchemy import select, text

    from comicarr.app.core.tables import exceptions_log

    if db.get_dialect() == "sqlite":
        fileline = db.select_one(
            select(text("rowid"), exceptions_log.c.date)
            .select_from(exceptions_log)
            .where(exceptions_log.c.date == logdate)
        )
        number = str(fileline["rowid"])
    else:
        # Only SQLite numbers its rows. The time is the key of the row, so it names the file.
        number = re.sub(r"\D", "", logdate)
    with open(os.path.join(log_dir, "specific_" + number + ".log"), "w") as f:
        f.writelines(leadup)
        f.write(except_info.get("traceback", None))
