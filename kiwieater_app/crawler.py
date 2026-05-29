"""The crawler + a CrawlManager that runs jobs in a background thread.

Design goals that directly answer the brief:
  * Skeletal, structured backups — we keep the main content region and drop
    site chrome / ads / external junk.
  * Navigation preserved — breadcrumbs, pagination, thread/member links are
    followed and the link graph is stored so the archive navigates like the
    real site.
  * Images & video saved as de-duplicated BLOBs in SQLite.
  * Reliable resume — the frontier lives in the `queue` table, so a cancelled
    run continues exactly where it stopped.
  * Polite + evasive — randomised delays, retries/backoff, rotating headers,
    and automatic browser escalation for KiwiFlare (handled in fetcher.py).
"""
from __future__ import annotations

import re
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup

from . import util
from .fetcher import Fetcher
from .storage import Storage

# Content containers we prefer, most-specific first (XenForo + generic wiki).
CONTENT_SELECTORS = [
    "div.p-body-content",
    "div.block-container .block-body",
    "article.message-body",
    "div.bbWrapper",
    "div.message-content",
    "main",
    "div#content",
    "div.contentRow",
    "div.wiki-content",
    "article",
]

# Containers we harvest navigational links from (so we don't drag in the whole
# site-wide menu, which made old archives sprawling and broken).
NAV_LINK_SELECTORS = [
    ".p-breadcrumbs", ".pageNav", ".pageNavWrapper", ".block-body",
    ".p-body-content", ".structItem-title", "article", ".contentRow-title",
    ".node-title", "main", "#content",
]

IMAGE_EXT = re.compile(r"\.(?:png|jpe?g|gif|webp|bmp|svg|avif)(?:[?#]|$)", re.I)
VIDEO_EXT = re.compile(r"\.(?:mp4|webm|ogg|mov|m4v)(?:[?#]|$)", re.I)


def classify(url: str) -> str:
    u = url.lower()
    if "/members/" in u or "/member/" in u:
        return "member"
    if "/threads/" in u or "/posts/" in u or "/goto/" in u:
        return "thread"
    if "/forums/" in u or "/categories/" in u or "/whats-new" in u:
        return "forum"
    if "/wiki" in u or "/index.php/" in u or "/page/" in u:
        return "wiki"
    return "page"


class Crawler:
    def __init__(self, manager: "CrawlManager", storage: Storage,
                 fetcher: Fetcher, options: dict):
        self.m = manager
        self.db = storage
        self.fetcher = fetcher
        self.opt = options
        self.base_url = options["base_url"]
        self.root_host = util.registrable_host(self.base_url).split(":")[0]
        self.allowed_sub = options.get("allowed_subdomains", [])
        self.include_pat = [p for p in options.get("include_patterns", []) if p]
        self.exclude_pat = [p for p in options.get("exclude_patterns", []) if p]
        self.max_pages = int(options.get("max_pages", 5000))
        self.max_depth = int(options.get("max_depth", 6))
        self.delay_min = float(options.get("delay_min", 1.5))
        self.delay_max = float(options.get("delay_max", 4.0))
        self.include_images = bool(options.get("include_images", True))
        self.include_video = bool(options.get("include_video", True))
        self.max_asset_bytes = int(options.get("max_asset_mb", 64)) * 1024 * 1024
        self.strip_selectors = options.get("strip_selectors", [])

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        m = self.m
        if not self.fetcher.warmup(self.base_url):
            m.set_status("error")
            m.log("error", "Could not establish a clear session — aborting. "
                           "See the KiwiFlare guidance above.")
            return

        # Seed (only on a fresh project; resume keeps the existing frontier).
        self.db.queue_requeue_inflight()
        if self.db.queue_counts()["total"] == 0:
            self.db.queue_seed(util.normalize_url(self.base_url), 0)
            m.log("info", f"Seeded frontier with {self.base_url}")
        else:
            counts = self.db.queue_counts()
            m.log("info", f"Resuming project — {counts['done']} done, "
                          f"{counts['pending']} pending.")

        m.set_status("running")
        processed_this_run = 0

        while not m.should_stop():
            if self.db.page_count() >= self.max_pages:
                m.log("info", f"Reached max_pages={self.max_pages}.")
                break
            item = self.db.queue_next()
            if item is None:
                m.log("info", "Queue empty — archive complete.")
                break

            url, depth, attempts = item["url"], item["depth"], item["attempts"]
            self.db.queue_mark(url, "inflight")
            m.set_current(url, depth)
            m.log("info", f"[{self.db.page_count()+1}/{self.max_pages} "
                          f"depth={depth}] {url}")
            try:
                self._process(url, depth)
                self.db.queue_mark(url, "done")
                processed_this_run += 1
            except Exception as exc:
                tb = traceback.format_exc(limit=2)
                if attempts + 1 >= 3:
                    self.db.queue_mark(url, "failed", str(exc))
                    m.log("error", f"Giving up on {url}: {exc}")
                else:
                    self.db.queue_mark(url, "pending", str(exc))
                    m.log("warn", f"Error on {url} (will retry): {exc}")
                m.log("debug", tb)

            m.update_counts(self.db.queue_counts(), self.db.page_count(),
                            self.db.asset_count(), self.db.asset_bytes_total())
            self._polite_delay()

        # finalize
        if m.should_stop():
            m.set_status("stopped")
            m.log("info", "Run stopped by user. Resume any time to continue.")
        else:
            m.set_status("done")
            m.log("info", f"=== Crawl complete. {self.db.page_count()} pages, "
                          f"{self.db.asset_count()} assets stored. ===")
        self.db.set_meta("last_run", datetime.utcnow().isoformat())
        self.db.set_meta("status", m.status)

    # -------------------------------------------------------------- process
    def _process(self, url: str, depth: int) -> None:
        res = self.fetcher.fetch(url, is_document=True)
        if not res.ok:
            if res.challenged:
                raise RuntimeError("blocked by challenge (KiwiFlare)")
            raise RuntimeError(res.error or f"HTTP {res.status}")
        ctype = res.content_type.lower()
        if "html" not in ctype and "xml" not in ctype:
            # A non-HTML document landed in the page queue — store as asset.
            self._store_asset(url, res.content, res.content_type)
            return

        # A real challenge wall slips through with status 200 sometimes — never
        # store it as a page, and never let it look like a "successful" save.
        if util.looks_like_challenge(res.text, res.status):
            raise RuntimeError("blocked by challenge (KiwiFlare) — not saved")

        soup = BeautifulSoup(res.text, "lxml")
        title = self._extract_title(soup)

        # Discover navigation FIRST and independently of content extraction.
        # This is the fix for "can't crawl past the home page": even a thin
        # index/landing page still seeds the frontier with its links.
        links = self._discover_links(soup, url, depth)

        content = self._extract_content(soup)
        if content is None:
            # No usable body at all — treat as a soft failure so it can retry.
            raise RuntimeError("empty document (no body)")

        self._clean(content)
        kind = classify(url)
        text = content.get_text(" ", strip=True)[:200000]
        page_id = self.db.upsert_page(
            url=util.normalize_url(url), orig_url=url, title=title,
            kind=kind, html=str(content), text=text, depth=depth)

        # store assets referenced inside the content
        self._collect_assets(content, url, page_id)

        # record navigation graph + enqueue
        new_urls = []
        for nurl, label in links:
            self.db.add_link(page_id, nurl, label)
            if depth + 1 <= self.max_depth and not self.db.queue_known(nurl):
                new_urls.append((nurl, depth + 1))
        if new_urls:
            added = self.db.queue_add_many(new_urls)
            if added:
                self.m.log("debug", f"  +{added} new links queued")

    # ------------------------------------------------------------ extraction
    def _extract_title(self, soup: BeautifulSoup) -> str:
        for sel in ("h1.p-title-value", "h1", "title"):
            el = soup.select_one(sel)
            if el and el.get_text(strip=True):
                t = el.get_text(strip=True)
                # trim "... | KiwiFarms" style site suffixes
                t = re.split(r"\s+[|–—-]\s+", t)[0]
                return t[:300]
        return "Untitled"

    def _extract_content(self, soup: BeautifulSoup):
        # Prefer the richest matching content region.
        best = None
        best_len = -1
        for sel in CONTENT_SELECTORS:
            for el in soup.select(sel):
                n = len(el.get_text(strip=True))
                if n > best_len:
                    best, best_len = el, n
            if best is not None and best_len > 60:
                return best  # a clearly substantial region wins immediately
        if best is not None and best_len > 0:
            return best
        # fallback: body with obvious chrome removed (still returned even when
        # short, so thin index pages are saved rather than dropped).
        body = soup.body
        if body is None:
            return None
        for sel in (".p-nav", "header", "footer", "nav", ".p-footer"):
            for junk in body.select(sel):
                junk.decompose()
        return body

    def _clean(self, node) -> None:
        for sel in self.strip_selectors:
            try:
                for junk in node.select(sel):
                    junk.decompose()
            except Exception:
                continue
        # drop inline event handlers and style/scripts entirely
        for tag in node.find_all(True):
            for attr in list(tag.attrs):
                if attr.startswith("on") or attr in ("style",):
                    del tag.attrs[attr]

    # --------------------------------------------------------------- links
    def _discover_links(self, soup, base, depth) -> list[tuple[str, str]]:
        seen = {}
        containers = []
        for sel in NAV_LINK_SELECTORS:
            containers.extend(soup.select(sel))
        if not containers:
            containers = [soup]
        for cont in containers:
            for a in cont.find_all("a", href=True):
                href = a.get("href", "").strip()
                if not href or href.startswith(("#", "mailto:", "javascript:",
                                                "tel:")):
                    continue
                nurl = util.normalize_url(href, base)
                if not nurl.startswith("http"):
                    continue
                if not util.same_site(nurl, self.root_host, self.allowed_sub):
                    continue
                if not self._allowed(nurl):
                    continue
                label = a.get_text(strip=True)[:120] or a.get("title", "")
                seen.setdefault(nurl, label)
        return list(seen.items())

    def _allowed(self, url: str) -> bool:
        low = url.lower()
        for pat in self.exclude_pat:
            if pat.lower() in low:
                return False
        if self.include_pat:
            return any(pat.lower() in low for pat in self.include_pat)
        return True

    # -------------------------------------------------------------- assets
    def _collect_assets(self, content, base, page_id) -> None:
        # images
        if self.include_images:
            for img in content.find_all("img"):
                src = (img.get("src") or img.get("data-src")
                       or img.get("data-url") or "")
                # XenForo lazy-load: srcset fallback
                if not src and img.get("srcset"):
                    src = img["srcset"].split(",")[0].split()[0]
                if not src:
                    continue
                self._save_referenced(src, base, page_id, "image")
        # video / source
        if self.include_video:
            for vid in content.find_all(["video", "source"]):
                src = vid.get("src") or ""
                if src:
                    self._save_referenced(src, base, page_id, "video")

    def _save_referenced(self, src, base, page_id, kind) -> None:
        nurl = util.normalize_url(src, base)
        if not nurl.startswith("http"):
            return
        # only same-site assets (skip external CDNs/avatars off-domain unless
        # they are clearly the site's own attachment host)
        if not util.same_site(nurl, self.root_host, self.allowed_sub):
            return
        existing = self.db.asset_id_for_url(nurl)
        if existing:
            self.db.link_page_asset(page_id, existing)
            return
        if self.m.should_stop():
            return
        res = self.fetcher.fetch(nurl, is_document=False)
        if not res.ok:
            self.m.log("debug", f"  asset miss {nurl} ({res.status})")
            return
        if len(res.content) > self.max_asset_bytes:
            self.m.log("debug", f"  asset too big, skipped {nurl}")
            return
        aid = self._store_asset(nurl, res.content, res.content_type, kind)
        if aid:
            self.db.link_page_asset(page_id, aid)

    def _store_asset(self, url, data, content_type, kind=None) -> Optional[int]:
        if not data:
            return None
        ct = (content_type or "").split(";")[0].strip().lower()
        if kind is None:
            if ct.startswith("image/") or IMAGE_EXT.search(url):
                kind = "image"
            elif ct.startswith("video/") or VIDEO_EXT.search(url):
                kind = "video"
            elif "css" in ct:
                kind = "css"
            else:
                kind = "other"
        try:
            return self.db.add_asset(url, data, ct or "application/octet-stream",
                                     kind)
        except Exception as exc:
            self.m.log("debug", f"  asset store failed {url}: {exc}")
            return None

    # --------------------------------------------------------------- delay
    def _polite_delay(self) -> None:
        import random
        lo, hi = self.delay_min, max(self.delay_min, self.delay_max)
        self.fetcher._interruptible_sleep(random.uniform(lo, hi))


# ===========================================================================
# Crawl manager — owns the lifecycle, status, and live log for the web UI.
# ===========================================================================
class CrawlManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread: Optional[threading.Thread] = None
        self.status = "idle"          # idle/running/awaiting_challenge/done/...
        self.project_id: Optional[str] = None
        self.project_name: str = ""
        self.base_url: str = ""
        self.current_url: str = ""
        self.current_depth: int = 0
        self.counts = {"pending": 0, "done": 0, "failed": 0, "total": 0}
        self.pages = 0
        self.assets = 0
        self.asset_bytes = 0
        self.started_at: Optional[float] = None
        self._stop = threading.Event()
        self._log = deque(maxlen=600)
        self._log_seq = 0
        self._log_file: Optional[Path] = None
        self._fetcher: Optional[Fetcher] = None

    # -- logging -----------------------------------------------------------
    def log(self, level: str, msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.lock:
            self._log_seq += 1
            entry = {"id": self._log_seq, "ts": ts,
                     "level": level.upper(), "msg": msg}
            self._log.append(entry)
        line = f"{ts} [{level.upper()}] {msg}\n"
        if self._log_file is not None:
            try:
                with open(self._log_file, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except Exception:
                pass

    def logs_since(self, since_id: int) -> list[dict]:
        with self.lock:
            return [e for e in self._log if e["id"] > since_id]

    # -- status ------------------------------------------------------------
    def set_status(self, status: str) -> None:
        with self.lock:
            self.status = status

    def set_current(self, url: str, depth: int) -> None:
        with self.lock:
            self.current_url, self.current_depth = url, depth

    def update_counts(self, counts, pages, assets, abytes) -> None:
        with self.lock:
            self.counts = counts
            self.pages = pages
            self.assets = assets
            self.asset_bytes = abytes

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "status": self.status,
                "project_id": self.project_id,
                "project_name": self.project_name,
                "base_url": self.base_url,
                "current_url": self.current_url,
                "current_depth": self.current_depth,
                "counts": self.counts,
                "pages": self.pages,
                "assets": self.assets,
                "asset_bytes": self.asset_bytes,
                "running": self.is_running(),
                "elapsed": (time.time() - self.started_at)
                if self.started_at else 0,
            }

    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def should_stop(self) -> bool:
        return self._stop.is_set()

    # -- lifecycle ---------------------------------------------------------
    def start(self, project_dir: Path, options: dict, fetch_cfg: dict) -> bool:
        if self.is_running():
            return False
        self._stop.clear()
        project_dir = Path(project_dir)
        self._log_file = project_dir / "session.log"
        self.project_id = project_dir.name
        self.project_name = options.get("name", project_dir.name)
        self.base_url = options.get("base_url", "")
        self.started_at = time.time()
        self.current_url = ""
        self.set_status("starting")
        self.log("info", f"=== Crawl start :: {self.base_url} ===")

        def _run():
            db = Storage(project_dir / "archive.db")
            db.set_meta("base_url", self.base_url)
            db.set_meta("name", self.project_name)
            db.set_meta("options", options)
            fetcher = Fetcher(
                fetch_cfg, project_dir, log=self.log,
                on_challenge=lambda u: self.set_status("awaiting_challenge"),
                should_stop=self.should_stop)
            self._fetcher = fetcher
            try:
                Crawler(self, db, fetcher, options).run()
            except Exception as exc:
                self.set_status("error")
                self.log("error", f"Fatal crawl error: {exc}")
                self.log("debug", traceback.format_exc(limit=3))
            finally:
                try:
                    fetcher.close()
                except Exception:
                    pass
                db.set_meta("status", self.status)
                db.set_meta("pages", db.page_count())
                db.set_meta("assets", db.asset_count())
                db.close()
                self._fetcher = None

        self.thread = threading.Thread(target=_run, daemon=True)
        self.thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self.log("info", "Stop requested — finishing current item…")
