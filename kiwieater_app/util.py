"""Shared helpers: URL normalization, link classification, challenge sniffing."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse

# ---------------------------------------------------------------------------
# URL handling
# ---------------------------------------------------------------------------

# Tracking / volatile query params we strip so the same page never gets saved
# twice under two slightly different URLs (a major cause of bloated, broken
# archives in the old version).
_DROP_QUERY = re.compile(
    r"^(utm_|fb_|ref$|ref_|_ga|gclid|fbclid|mc_|s$|t$|hl$)", re.I
)


def normalize_url(url: str, base: str | None = None) -> str:
    """Return a canonical, comparable form of *url*.

    - resolves against *base* if relative
    - drops the fragment (#...)
    - lower-cases scheme + host
    - removes tracking query params and empty queries
    - strips a trailing slash (except for the bare root)
    """
    if not url:
        return ""
    url = url.strip()
    if base:
        url = urljoin(base, url)
    url, _frag = urldefrag(url)
    try:
        p = urlparse(url)
    except ValueError:
        return ""
    if p.scheme not in ("http", "https"):
        return url  # mailto:, javascript:, etc. handled by callers
    scheme = p.scheme.lower()
    netloc = p.netloc.lower()
    path = re.sub(r"//+", "/", p.path) or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    # keep only meaningful query params, sorted for stability
    query = ""
    if p.query:
        keep = []
        for part in p.query.split("&"):
            key = part.split("=", 1)[0]
            if key and not _DROP_QUERY.match(key):
                keep.append(part)
        query = "&".join(sorted(keep))
    return urlunparse((scheme, netloc, path, "", query, ""))


def registrable_host(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except ValueError:
        return ""


def base_domain(host: str) -> str:
    """Crude eTLD+1 good enough for kiwifarms.st & friends (handles two-label TLDs)."""
    host = host.lower().split(":")[0]
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    # treat the last two labels as the registrable domain
    return ".".join(parts[-2:])


def same_site(url: str, root_host: str, allowed_subdomains: list[str]) -> bool:
    host = registrable_host(url).split(":")[0]
    if not host:
        return False
    if host == root_host:
        return True
    if base_domain(host) == base_domain(root_host):
        # any subdomain of the same registrable domain
        if not allowed_subdomains:
            return True
        return any(host == s or host.endswith("." + s) for s in allowed_subdomains)
    return False


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_slug(text: str, maxlen: int = 60) -> str:
    """Deterministic, filesystem-safe slug (fixes the old inconsistent folder
    naming: same input always yields the same output)."""
    text = (text or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    if not text:
        text = "untitled"
    return text[:maxlen].rstrip("-")


# ---------------------------------------------------------------------------
# Anti-bot / challenge detection
# ---------------------------------------------------------------------------

# Markers that strongly indicate a KiwiFlare / Cloudflare / generic JS
# proof-of-work or captcha interstitial rather than real content.
_CHALLENGE_MARKERS = (
    "kiwiflare",
    "sssg_challenge",
    "sssg",
    "just a moment",
    "checking your browser",
    "verifying you are human",
    "ddos protection",
    "cf-challenge",
    "cf_chl_opt",
    "challenge-platform",
    "turnstile",
    "hcaptcha",
    "please enable javascript and cookies",
    "ray id",
    "__cf_chl",
    "attention required",
)

# Markers of a *real* XenForo / wiki page — used to confirm a challenge cleared.
_CONTENT_MARKERS = (
    "p-nav",
    "p-body",
    "structitem",
    "xf-",
    "data-xf-",
    "block-container",
    "message-inner",
    "<article",
    "node-extra",
)


def looks_like_challenge(html: str, status: int = 200) -> bool:
    """Heuristic: True if *html* is an anti-bot interstitial, not content."""
    if status in (403, 429, 503):
        # these statuses are how KiwiFlare/Cloudflare usually serve a wall
        return True
    if not html:
        return True
    low = html[:20000].lower()
    has_challenge = any(m in low for m in _CHALLENGE_MARKERS)
    has_content = any(m in low for m in _CONTENT_MARKERS)
    if has_challenge and not has_content:
        return True
    # A suspiciously tiny body with no real content markers is also a wall.
    if len(html) < 1500 and not has_content and "<form" in low:
        return True
    return False


def looks_like_real_content(html: str) -> bool:
    if not html:
        return False
    low = html[:40000].lower()
    if any(m in low for m in _CONTENT_MARKERS):
        return True
    # fall back: a decently sized HTML doc that isn't a challenge
    return len(html) > 4000 and not any(m in low for m in _CHALLENGE_MARKERS)
