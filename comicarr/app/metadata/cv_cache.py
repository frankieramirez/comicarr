#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
ComicVine API Response Cache

This module provides a SQLite-based cache for ComicVine API responses with TTL support.
It significantly reduces API calls by caching search results, comic metadata, and story arc info.
"""

import hashlib
import sqlite3
import threading
import time

from comicarr.app.core import logger


class CVCache:
    """
    SQLite-based cache for ComicVine API responses with TTL (time-to-live) expiry.

    The cache stores API responses keyed by URL hash, with configurable TTLs for
    different types of data (search results, metadata, story arcs).
    """

    def __init__(self, db_path):
        """
        Initialize the cache database.

        Args:
            db_path (str): Path to the SQLite database file
        """
        self.db_path = db_path
        self.lock = threading.Lock()
        self._init_db()

    def _connect(self):
        """Open a cache database connection with SQLite settings matching the main DB."""
        conn = sqlite3.connect(self.db_path, timeout=15)
        pragmas = [
            "PRAGMA busy_timeout = 15000",
            "PRAGMA synchronous = NORMAL",
            "PRAGMA journal_size_limit = 67108864",
            "PRAGMA journal_mode = WAL",
            "PRAGMA cache_size = -64000",
        ]

        cursor = conn.cursor()
        try:
            for pragma in pragmas:
                try:
                    cursor.execute(pragma)
                except Exception as e:
                    logger.warn("[CV_CACHE] Unable to apply SQLite setting '%s': %s" % (pragma, e))
        finally:
            cursor.close()

        return conn

    def _init_db(self):
        """Create the cache table if it doesn't exist."""
        with self.lock:
            conn = self._connect()
            try:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS cv_metadata_cache (
                        cache_key TEXT PRIMARY KEY,
                        response_data BLOB,
                        cached_at INTEGER,
                        expires_at INTEGER
                    )
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_expires_at
                    ON cv_metadata_cache(expires_at)
                """)
                conn.commit()
                logger.info("[CV_CACHE] Cache database initialized at: %s" % self.db_path)
            except Exception as e:
                logger.error("[CV_CACHE] Error initializing cache database: %s" % e)
            finally:
                conn.close()

    def _get_cache_key(self, url):
        """
        Generate a cache key from URL.

        Args:
            url (str): The API URL

        Returns:
            str: SHA256 hash of the URL
        """
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def get(self, url, not_before=None):
        """
        Retrieve cached response for a URL if not expired.

        Args:
            url (str): The API URL
            not_before (float): Leave out a response cached before this epoch time

        Returns:
            bytes: Cached response data, or None if not found or expired
        """
        cache_key = self._get_cache_key(url)

        with self.lock:
            conn = self._connect()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT response_data, expires_at, cached_at
                    FROM cv_metadata_cache
                    WHERE cache_key = ?
                """,
                    (cache_key,),
                )

                row = cursor.fetchone()
                if row:
                    response_data, expires_at, cached_at = row
                    if not_before is not None and cached_at < int(not_before):
                        return None
                    current_time = int(time.time())

                    if current_time < expires_at:
                        return response_data
                    else:
                        cursor.execute("DELETE FROM cv_metadata_cache WHERE cache_key = ?", (cache_key,))
                        conn.commit()
                        return None

                return None
            except Exception as e:
                logger.error("[CV_CACHE] Error retrieving from cache: %s" % e)
                return None
            finally:
                conn.close()

    def set(self, url, response_data, ttl):
        """
        Store a response in the cache with TTL.

        Args:
            url (str): The API URL
            response_data (bytes): The response data to cache
            ttl (int): Time-to-live in seconds
        """
        cache_key = self._get_cache_key(url)
        current_time = int(time.time())
        expires_at = current_time + ttl

        with self.lock:
            conn = self._connect()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO cv_metadata_cache
                    (cache_key, response_data, cached_at, expires_at)
                    VALUES (?, ?, ?, ?)
                """,
                    (cache_key, response_data, current_time, expires_at),
                )
                conn.commit()
            except Exception as e:
                logger.error("[CV_CACHE] Error storing to cache: %s" % e)
            finally:
                conn.close()
