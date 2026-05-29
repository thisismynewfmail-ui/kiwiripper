"""Per-project SQLite store.

One database == one archive project.  It holds:
  * meta      key/value project metadata (base url, branding, status, stats)
  * pages     cleaned page HTML + extracted text (for search) + nav info
  * assets    image/video/css BLOBs, de-duplicated by sha256
  * page_assets   which asset appears on which page (gallery / counting)
  * links     navigation graph (from_page -> to_url) for simple nav lists
  * queue     crawl frontier — the key to reliable resume

The store is safe to use from multiple threads: each thread gets its own
connection via thread-local storage.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from . import util

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS pages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    url          TEXT UNIQUE,        -- normalized url
    orig_url     TEXT,
    title        TEXT,
    kind         TEXT,               -- wiki / thread / member / forum / page
    html         TEXT,               -- cleaned content fragment
    text         TEXT,               -- plain text for search
    depth        INTEGER,
    saved_at     REAL
);

CREATE TABLE IF NOT EXISTS assets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256       TEXT UNIQUE,
    url          TEXT,
    content_type TEXT,
    kind         TEXT,               -- image / video / css / other
    bytes        INTEGER,
    data         BLOB
);

CREATE TABLE IF NOT EXISTS asset_urls (
    url      TEXT PRIMARY KEY,       -- normalized source url -> asset id
    asset_id INTEGER
);

CREATE TABLE IF NOT EXISTS page_assets (
    page_id  INTEGER,
    asset_id INTEGER,
    PRIMARY KEY (page_id, asset_id)
);

CREATE TABLE IF NOT EXISTS links (
    from_page INTEGER,
    to_url    TEXT,
    label     TEXT
);

CREATE TABLE IF NOT EXISTS queue (
    url       TEXT PRIMARY KEY,
    depth     INTEGER,
    status    TEXT DEFAULT 'pending',  -- pending / done / failed / skipped
    attempts  INTEGER DEFAULT 0,
    error     TEXT,
    added_at  REAL
);

CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);
CREATE INDEX IF NOT EXISTS idx_pages_kind   ON pages(kind);
CREATE INDEX IF NOT EXISTS idx_links_from   ON links(from_page);
"""


class Storage:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._fts = False
        self._ensure_schema()

    # -- connection management ---------------------------------------------
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self._local.conn = conn
        return conn

    def _ensure_schema(self) -> None:
        with self._init_lock:
            conn = self._conn()
            conn.executescript(SCHEMA)
            # Try to enable full-text search; gracefully degrade to LIKE.
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts "
                    "USING fts5(title, text)"
                )
                self._fts = True
            except sqlite3.OperationalError:
                self._fts = False
            conn.commit()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.commit()
            conn.close()
            self._local.conn = None

    # -- meta ---------------------------------------------------------------
    def set_meta(self, key: str, value: Any) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )
        conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self._conn().execute(
            "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return default

    def all_meta(self) -> dict:
        out = {}
        for row in self._conn().execute("SELECT key,value FROM meta"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except Exception:
                out[row["key"]] = row["value"]
        return out

    # -- pages --------------------------------------------------------------
    def upsert_page(self, url: str, orig_url: str, title: str, kind: str,
                    html: str, text: str, depth: int) -> int:
        conn = self._conn()
        conn.execute(
            "INSERT INTO pages(url,orig_url,title,kind,html,text,depth,saved_at) "
            "VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(url) DO UPDATE SET "
            "  orig_url=excluded.orig_url, title=excluded.title, "
            "  kind=excluded.kind, html=excluded.html, text=excluded.text, "
            "  depth=excluded.depth, saved_at=excluded.saved_at",
            (url, orig_url, title, kind, html, text, depth, time.time()),
        )
        row = conn.execute("SELECT id FROM pages WHERE url=?", (url,)).fetchone()
        pid = row["id"]
        if self._fts:
            # FTS5 virtual tables don't support UPSERT — delete then insert.
            conn.execute("DELETE FROM pages_fts WHERE rowid=?", (pid,))
            conn.execute("INSERT INTO pages_fts(rowid,title,text) VALUES(?,?,?)",
                         (pid, title, text))
        conn.commit()
        return pid

    def get_page(self, page_id: int) -> Optional[sqlite3.Row]:
        return self._conn().execute(
            "SELECT * FROM pages WHERE id=?", (page_id,)).fetchone()

    def page_id_for_url(self, url: str) -> Optional[int]:
        row = self._conn().execute(
            "SELECT id FROM pages WHERE url=?", (url,)).fetchone()
        return row["id"] if row else None

    def page_count(self) -> int:
        return self._conn().execute(
            "SELECT COUNT(*) c FROM pages").fetchone()["c"]

    def url_to_pageid_map(self) -> dict:
        return {r["url"]: r["id"]
                for r in self._conn().execute("SELECT url,id FROM pages")}

    def iter_pages(self, kind: str | None = None, order: str = "title"):
        q = "SELECT id,url,title,kind,depth FROM pages"
        params: tuple = ()
        if kind:
            q += " WHERE kind=?"
            params = (kind,)
        q += f" ORDER BY {('title' if order=='title' else 'saved_at')} COLLATE NOCASE"
        return self._conn().execute(q, params).fetchall()

    def kinds_summary(self) -> list[sqlite3.Row]:
        return self._conn().execute(
            "SELECT kind, COUNT(*) c FROM pages GROUP BY kind ORDER BY c DESC"
        ).fetchall()

    # -- assets -------------------------------------------------------------
    def add_asset(self, url: str, data: bytes, content_type: str,
                  kind: str) -> int:
        conn = self._conn()
        sha = util.sha256_bytes(data)
        row = conn.execute("SELECT id FROM assets WHERE sha256=?",
                           (sha,)).fetchone()
        if row:
            asset_id = row["id"]
        else:
            cur = conn.execute(
                "INSERT INTO assets(sha256,url,content_type,kind,bytes,data) "
                "VALUES(?,?,?,?,?,?)",
                (sha, url, content_type, kind, len(data), data),
            )
            asset_id = cur.lastrowid
        if url:
            conn.execute(
                "INSERT INTO asset_urls(url,asset_id) VALUES(?,?) "
                "ON CONFLICT(url) DO UPDATE SET asset_id=excluded.asset_id",
                (url, asset_id),
            )
        conn.commit()
        return asset_id

    def asset_id_for_url(self, url: str) -> Optional[int]:
        row = self._conn().execute(
            "SELECT asset_id FROM asset_urls WHERE url=?", (url,)).fetchone()
        return row["asset_id"] if row else None

    def get_asset(self, asset_id: int) -> Optional[sqlite3.Row]:
        return self._conn().execute(
            "SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()

    def link_page_asset(self, page_id: int, asset_id: int) -> None:
        conn = self._conn()
        conn.execute("INSERT OR IGNORE INTO page_assets(page_id,asset_id) "
                     "VALUES(?,?)", (page_id, asset_id))
        conn.commit()

    def asset_count(self) -> int:
        return self._conn().execute(
            "SELECT COUNT(*) c FROM assets").fetchone()["c"]

    def asset_bytes_total(self) -> int:
        return self._conn().execute(
            "SELECT COALESCE(SUM(bytes),0) s FROM assets").fetchone()["s"]

    def gallery(self, limit: int = 600, offset: int = 0) -> list[sqlite3.Row]:
        return self._conn().execute(
            "SELECT a.id, a.kind, a.content_type, "
            "  (SELECT page_id FROM page_assets pa WHERE pa.asset_id=a.id "
            "   LIMIT 1) AS page_id "
            "FROM assets a WHERE a.kind='image' "
            "ORDER BY a.id LIMIT ? OFFSET ?", (limit, offset)).fetchall()

    # -- links --------------------------------------------------------------
    def add_link(self, from_page: int, to_url: str, label: str) -> None:
        conn = self._conn()
        conn.execute("INSERT INTO links(from_page,to_url,label) VALUES(?,?,?)",
                     (from_page, to_url, (label or "")[:200]))
        conn.commit()

    # -- search -------------------------------------------------------------
    def search(self, query: str, limit: int = 100) -> list[sqlite3.Row]:
        query = (query or "").strip()
        if not query:
            return []
        conn = self._conn()
        if self._fts:
            try:
                safe = '"' + query.replace('"', '""') + '"'
                return conn.execute(
                    "SELECT p.id, p.url, p.title, p.kind, "
                    "  snippet(pages_fts,1,'<mark>','</mark>','…',12) AS snip "
                    "FROM pages_fts f JOIN pages p ON p.id=f.rowid "
                    "WHERE pages_fts MATCH ? ORDER BY rank LIMIT ?",
                    (safe, limit)).fetchall()
            except sqlite3.OperationalError:
                pass  # fall through to LIKE
        like = f"%{query}%"
        return conn.execute(
            "SELECT id, url, title, kind, "
            "  substr(text,1,180) AS snip FROM pages "
            "WHERE title LIKE ? OR text LIKE ? "
            "ORDER BY title COLLATE NOCASE LIMIT ?",
            (like, like, limit)).fetchall()

    # -- queue (resume engine) ---------------------------------------------
    def queue_seed(self, url: str, depth: int) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO queue(url,depth,status,added_at) VALUES(?,?, 'pending', ?) "
            "ON CONFLICT(url) DO NOTHING", (url, depth, time.time()))
        conn.commit()

    def queue_add_many(self, items: Iterable[tuple[str, int]]) -> int:
        conn = self._conn()
        added = 0
        for url, depth in items:
            cur = conn.execute(
                "INSERT INTO queue(url,depth,status,added_at) "
                "VALUES(?,?, 'pending', ?) ON CONFLICT(url) DO NOTHING",
                (url, depth, time.time()))
            added += cur.rowcount if cur.rowcount > 0 else 0
        conn.commit()
        return added

    def queue_known(self, url: str) -> bool:
        return self._conn().execute(
            "SELECT 1 FROM queue WHERE url=?", (url,)).fetchone() is not None

    def queue_next(self) -> Optional[sqlite3.Row]:
        return self._conn().execute(
            "SELECT url,depth,attempts FROM queue WHERE status='pending' "
            "ORDER BY depth ASC, added_at ASC LIMIT 1").fetchone()

    def queue_mark(self, url: str, status: str, error: str = "") -> None:
        conn = self._conn()
        conn.execute(
            "UPDATE queue SET status=?, attempts=attempts+1, error=? WHERE url=?",
            (status, error[:500], url))
        conn.commit()

    def queue_requeue_inflight(self) -> None:
        """On resume, reset anything stuck mid-flight back to pending."""
        conn = self._conn()
        conn.execute("UPDATE queue SET status='pending' WHERE status='inflight'")
        conn.commit()

    def queue_counts(self) -> dict:
        rows = self._conn().execute(
            "SELECT status, COUNT(*) c FROM queue GROUP BY status").fetchall()
        out = {"pending": 0, "done": 0, "failed": 0, "skipped": 0}
        for r in rows:
            out[r["status"]] = r["c"]
        out["total"] = sum(out.values())
        return out
