"""Fetching with layered anti-block strategies.

The job of this module is to *reliably get real HTML/bytes back* from a site
sitting behind KiwiFlare (KiwiFarms' Cloudflare-style proof-of-work + captcha
wall).  The old version silently treated the 403 / challenge interstitial as a
"saved page", which is why a run finished in seconds having stored nothing but
the trivial pages.

Strategy ladder (fastest → strongest):

  1. http         — a requests.Session with realistic, rotating browser
                    headers and persistent cookies.
  2. cloudscraper — heuristic JS-challenge solver over plain HTTP.
  3. browser      — a *real* Chromium via Playwright.  It executes the
                    KiwiFlare proof-of-work automatically, and in headed mode
                    a human can click any captcha (hCaptcha/Turnstile) in the
                    visible window.  Once the clearance cookie is obtained it
                    is handed back to the fast http path, so the heavy browser
                    is only used to break through the wall, not for every page.

Key behaviours that make this robust:
  * Challenge responses are *detected* (see util.looks_like_challenge) and
    never mistaken for content.
  * The clearance cookie + the exact User-Agent that earned it are kept in
    sync across all strategies (KiwiFlare binds the cookie to the UA).
  * If a cookie expires mid-crawl, the next challenge automatically
    re-escalates to the browser to re-solve, then resumes the fast path.
  * Cookies persist to disk per project, so a resumed run reuses clearance.
"""
from __future__ import annotations

import json
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import util


# ---------------------------------------------------------------------------
# capability probe
# ---------------------------------------------------------------------------
def availability() -> dict:
    """Which strategies are importable right now."""
    avail = {"requests": False, "cloudscraper": False, "playwright": False}
    try:
        import requests  # noqa: F401
        avail["requests"] = True
    except Exception:
        pass
    try:
        import cloudscraper  # noqa: F401
        avail["cloudscraper"] = True
    except Exception:
        pass
    try:
        import playwright  # noqa: F401
        avail["playwright"] = True
    except Exception:
        pass
    return avail


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    content: bytes = b""
    content_type: str = ""
    strategy: str = ""
    challenged: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.challenged and bool(self.content)

    @property
    def text(self) -> str:
        try:
            return self.content.decode("utf-8", "replace")
        except Exception:
            return ""


# ---------------------------------------------------------------------------
# the fetcher
# ---------------------------------------------------------------------------
class Fetcher:
    """Stateful multi-strategy fetcher.  Create one per crawl session."""

    def __init__(self, fetch_cfg: dict, project_dir: Path,
                 log: Callable[[str, str], None],
                 on_challenge: Optional[Callable[[str], None]] = None,
                 should_stop: Optional[Callable[[], bool]] = None):
        self.cfg = fetch_cfg or {}
        self.project_dir = Path(project_dir)
        self.log = log
        self.on_challenge = on_challenge or (lambda url: None)
        self.should_stop = should_stop or (lambda: False)

        self.cookie_path = self.project_dir / "cookies.json"
        self.state_path = self.project_dir / "browser_state.json"
        self.user_agent = random.choice(
            self.cfg.get("user_agents") or [
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"])

        self._avail = availability()
        self._session = None         # requests.Session
        self._scraper = None         # cloudscraper instance
        self._pw = None              # playwright context manager
        self._browser = None
        self._context = None
        self._page = None
        self._lock = threading.Lock()
        self._browser_failed = False

    # ------------------------------------------------------------------ setup
    def warmup(self, base_url: str) -> bool:
        """Establish a working session for *base_url*.  Returns True if we can
        retrieve real content."""
        self.log("info", f"Warming up session: {base_url}")
        self._ensure_http()
        self._load_cookies_into_session()

        # Quick probe with the fast path first.
        res = self._fetch_http(base_url)
        if res.ok and util.looks_like_real_content(res.text):
            self.log("info", "Fast HTTP path is clear — no challenge present.")
            return True

        self.log("warn", "Challenge / block detected on warmup "
                         f"(status={res.status}). Escalating…")
        # Try cloudscraper next.
        if self.cfg.get("use_cloudscraper", True) and self._avail["cloudscraper"]:
            res = self._fetch_cloudscraper(base_url)
            if res.ok and util.looks_like_real_content(res.text):
                self.log("info", "cloudscraper cleared the challenge.")
                self._sync_scraper_cookies_to_session()
                return True

        # Finally, the real browser.
        if self.cfg.get("use_playwright", True) and self._avail["playwright"]:
            if self._browser_solve(base_url):
                return True
            self.log("error", "Browser strategy could not clear the wall.")
        else:
            self.log("error",
                     "Playwright is not installed — cannot pass KiwiFlare. "
                     "Run:  pip install playwright && python -m playwright "
                     "install chromium")
        return False

    # ------------------------------------------------------------- public API
    def fetch(self, url: str, is_document: bool = True) -> FetchResult:
        """Fetch one URL, escalating strategies on challenge, with retries."""
        retries = int(self.cfg.get("max_retries", 4))
        backoff = float(self.cfg.get("backoff_base", 2.0))
        last = FetchResult(url, url, 0, error="not attempted")

        for attempt in range(retries):
            if self.should_stop():
                return FetchResult(url, url, 0, error="stopped")

            # 1) fast http
            res = self._fetch_http(url)
            if res.ok:
                return res
            last = res

            # 2) cloudscraper
            if (res.challenged or res.status in (403, 429, 503)) \
                    and self.cfg.get("use_cloudscraper", True) \
                    and self._avail["cloudscraper"]:
                res = self._fetch_cloudscraper(url)
                if res.ok:
                    self._sync_scraper_cookies_to_session()
                    return res
                last = res

            # 3) browser — re-solve the wall (cookie likely expired)
            if (res.challenged or res.status in (403, 429, 503)) \
                    and self.cfg.get("use_playwright", True) \
                    and self._avail["playwright"] and not self._browser_failed:
                bres = self._browser_fetch(url, is_document=is_document)
                if bres.ok:
                    return bres
                last = bres

            # backoff before the next attempt
            wait = backoff ** attempt + random.uniform(0, 1.0)
            self.log("warn", f"Retry {attempt + 1}/{retries} for {url} "
                             f"in {wait:.1f}s (status={last.status})")
            self._interruptible_sleep(wait)

        return last

    def close(self) -> None:
        self._save_cookies_from_session()
        self._close_browser()
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass

    # ----------------------------------------------------------- http path
    def _ensure_http(self) -> None:
        if self._session is not None:
            return
        import requests
        s = requests.Session()
        s.headers.update(self._browser_headers())
        self._session = s

    def _browser_headers(self) -> dict:
        return {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                      "image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
            "Sec-Ch-Ua": '"Chromium";v="124", "Not-A.Brand";v="99"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
        }

    def _fetch_http(self, url: str) -> FetchResult:
        if not self.cfg.get("use_requests", True):
            return FetchResult(url, url, 0, error="http disabled")
        self._ensure_http()
        try:
            r = self._session.get(
                url, timeout=float(self.cfg.get("page_timeout", 45)),
                allow_redirects=True)
        except Exception as exc:
            return FetchResult(url, url, 0, error=str(exc))
        ctype = r.headers.get("Content-Type", "")
        content = r.content
        challenged = False
        if "html" in ctype or not ctype:
            challenged = util.looks_like_challenge(
                content.decode("utf-8", "replace"), r.status_code)
        return FetchResult(url, r.url, r.status_code, content, ctype,
                           "http", challenged)

    # ------------------------------------------------------ cloudscraper path
    def _fetch_cloudscraper(self, url: str) -> FetchResult:
        try:
            import cloudscraper
        except Exception as exc:
            return FetchResult(url, url, 0, error=f"cloudscraper missing: {exc}")
        if self._scraper is None:
            try:
                self._scraper = cloudscraper.create_scraper(
                    browser={"browser": "chrome", "platform": "windows",
                             "mobile": False})
                self._scraper.headers.update({"User-Agent": self.user_agent})
                # seed any cookies we already have
                if self._session is not None:
                    for c in self._session.cookies:
                        self._scraper.cookies.set(c.name, c.value,
                                                  domain=c.domain)
            except Exception as exc:
                return FetchResult(url, url, 0, error=str(exc))
        try:
            r = self._scraper.get(
                url, timeout=float(self.cfg.get("page_timeout", 45)))
        except Exception as exc:
            return FetchResult(url, url, 0, error=str(exc))
        ctype = r.headers.get("Content-Type", "")
        content = r.content
        challenged = False
        if "html" in ctype or not ctype:
            challenged = util.looks_like_challenge(
                content.decode("utf-8", "replace"), r.status_code)
        return FetchResult(url, r.url, r.status_code, content, ctype,
                           "cloudscraper", challenged)

    def _sync_scraper_cookies_to_session(self) -> None:
        if self._scraper is None or self._session is None:
            return
        try:
            for c in self._scraper.cookies:
                self._session.cookies.set(c.name, c.value, domain=c.domain)
            self._save_cookies_from_session()
        except Exception:
            pass

    # ----------------------------------------------------------- browser path
    def _ensure_browser(self) -> bool:
        if self._page is not None:
            return True
        if self._browser_failed:
            return False
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            self.log("error", f"Playwright import failed: {exc}")
            self._browser_failed = True
            return False
        try:
            self._pw = sync_playwright().start()
            headless = bool(self.cfg.get("browser_headless", False))
            launch_args = ["--disable-blink-features=AutomationControlled"]
            self._browser = self._pw.chromium.launch(
                headless=headless, args=launch_args)
            ctx_kwargs = dict(user_agent=self.user_agent,
                              locale="en-US",
                              viewport={"width": 1366, "height": 900})
            if self.cfg.get("reuse_cookies", True) and self.state_path.exists():
                ctx_kwargs["storage_state"] = str(self.state_path)
            self._context = self._browser.new_context(**ctx_kwargs)
            # light stealth: hide webdriver flag
            self._context.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
            self._page = self._context.new_page()
            return True
        except Exception as exc:
            self.log("error",
                     f"Could not launch Chromium: {exc}. "
                     "Did you run `python -m playwright install chromium`? "
                     "If on a headless server, set browser_headless=true.")
            self._browser_failed = True
            self._close_browser()
            return False

    def _browser_solve(self, url: str) -> bool:
        """Open the browser, clear the KiwiFlare wall (auto PoW or manual
        captcha), harvest cookies into the fast path."""
        if not self._ensure_browser():
            return False
        headless = bool(self.cfg.get("browser_headless", False))
        wait_s = float(self.cfg.get("challenge_wait_seconds", 180))
        self.on_challenge(url)
        if headless:
            self.log("info", "Browser solving KiwiFlare proof-of-work "
                             "(headless)… this can take a moment.")
        else:
            self.log("info", "A browser window is opening. If a captcha "
                             "appears, solve it there — the crawl resumes "
                             "automatically once the page clears.")
        try:
            self._page.goto(url, timeout=int(wait_s * 1000),
                            wait_until="domcontentloaded")
        except Exception as exc:
            self.log("warn", f"Initial navigation hiccup: {exc}")

        deadline = time.time() + wait_s
        while time.time() < deadline:
            if self.should_stop():
                return False
            try:
                html = self._page.content()
            except Exception:
                html = ""
            title = ""
            try:
                title = (self._page.title() or "").lower()
            except Exception:
                pass
            challenged = util.looks_like_challenge(html) or \
                any(m in title for m in ("just a moment", "attention required",
                                          "kiwiflare"))
            if not challenged and util.looks_like_real_content(html):
                self.log("info", "Challenge cleared. Harvesting clearance "
                                 "cookies.")
                self._harvest_browser_cookies()
                return True
            time.sleep(2.0)
        self.log("error", "Timed out waiting for the challenge to clear.")
        return False

    def _browser_fetch(self, url: str, is_document: bool = True) -> FetchResult:
        """Fetch through the browser. For documents we navigate (so any
        per-page challenge clears); for assets we use the context's request
        API which carries the clearance cookie."""
        if not self._ensure_browser():
            return FetchResult(url, url, 0, error="browser unavailable")
        wait_s = float(self.cfg.get("page_timeout", 45))
        try:
            if is_document:
                resp = self._page.goto(url, timeout=int(wait_s * 1000),
                                       wait_until="domcontentloaded")
                # If we hit a wall again, try to clear it once.
                html = self._page.content()
                if util.looks_like_challenge(html):
                    if not self._browser_solve(url):
                        return FetchResult(url, url,
                                           resp.status if resp else 403,
                                           challenged=True,
                                           error="challenge not cleared")
                    html = self._page.content()
                self._harvest_browser_cookies()
                status = resp.status if resp else 200
                return FetchResult(url, self._page.url, status,
                                   html.encode("utf-8"),
                                   "text/html", "browser",
                                   util.looks_like_challenge(html))
            else:
                resp = self._context.request.get(url, timeout=wait_s * 1000)
                body = resp.body()
                return FetchResult(url, url, resp.status, body,
                                   resp.headers.get("content-type", ""),
                                   "browser",
                                   resp.status in (403, 429, 503))
        except Exception as exc:
            return FetchResult(url, url, 0, error=str(exc), strategy="browser")

    def _harvest_browser_cookies(self) -> None:
        if self._context is None:
            return
        try:
            self._context.storage_state(path=str(self.state_path))
        except Exception:
            pass
        if self._session is None:
            self._ensure_http()
        try:
            for c in self._context.cookies():
                self._session.cookies.set(
                    c["name"], c["value"], domain=c.get("domain", ""),
                    path=c.get("path", "/"))
            if self._scraper is not None:
                for c in self._context.cookies():
                    self._scraper.cookies.set(
                        c["name"], c["value"], domain=c.get("domain", ""))
            self._save_cookies_from_session()
        except Exception:
            pass

    def _close_browser(self) -> None:
        for obj, meth in ((self._page, "close"), (self._context, "close"),
                          (self._browser, "close")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:
                pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._page = self._context = self._browser = self._pw = None

    # ------------------------------------------------------- cookie persistence
    def _save_cookies_from_session(self) -> None:
        if self._session is None:
            return
        try:
            jar = [{"name": c.name, "value": c.value, "domain": c.domain,
                    "path": c.path} for c in self._session.cookies]
            self.cookie_path.write_text(
                json.dumps({"ua": self.user_agent, "cookies": jar}),
                encoding="utf-8")
        except Exception:
            pass

    def _load_cookies_into_session(self) -> None:
        if not (self.cfg.get("reuse_cookies", True)
                and self.cookie_path.exists()):
            return
        try:
            data = json.loads(self.cookie_path.read_text(encoding="utf-8"))
            # KiwiFlare binds the clearance cookie to the UA — reuse the
            # exact UA that earned it.
            if data.get("ua"):
                self.user_agent = data["ua"]
                self._session.headers.update({"User-Agent": self.user_agent})
            for c in data.get("cookies", []):
                self._session.cookies.set(c["name"], c["value"],
                                          domain=c.get("domain", ""),
                                          path=c.get("path", "/"))
            self.log("info", "Reused saved clearance cookies from a previous "
                             "session.")
        except Exception:
            pass

    # --------------------------------------------------------------- helpers
    def _interruptible_sleep(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            if self.should_stop():
                return
            time.sleep(min(0.25, end - time.time()))
