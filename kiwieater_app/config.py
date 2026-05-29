"""Configuration loading / saving with sane defaults and deep-merge.

The on-disk config.json only needs to contain the keys a user wants to
override; everything else falls back to DEFAULTS so an old or partial
config never crashes the app.
"""
from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any, Dict

_LOCK = threading.Lock()

DEFAULTS: Dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 7743,
    "network_access": False,
    "network_host": "0.0.0.0",
    "projects_dir": "projects",
    "open_browser_on_start": True,
    "branding": {
        "title": "KiwiEater",
        "subtitle": "K9 ARCHIVAL DIVISION",
        "software_name": "S-COM ARCHIVE SUITE",
        "version_tag": "v2.0",
        "footer": "SECURE. CONTAIN. PRESERVE.",
        "accent": "#cfd3d6",
        "archive_title": "OFFLINE CONTAINMENT ARCHIVE",
        "archive_subtitle": "Recovered records // read-only mirror",
    },
    "crawl_defaults": {
        "max_pages": 5000,
        "max_depth": 6,
        "delay_min": 1.5,
        "delay_max": 4.0,
        "page_timeout": 45,
        "include_images": True,
        "include_video": True,
        "max_asset_mb": 64,
        "same_domain_only": True,
        "allowed_subdomains": [],
        "include_patterns": [],
        "exclude_patterns": [
            "/login", "/logout", "/register", "/account",
            "/misc/", "/help/", "?reply=", "/post-thread",
            "/goto/", "logout", "/lost-password",
        ],
        "strip_selectors": [
            "script", "noscript", "iframe", "ins",
            ".adsbygoogle", ".message-signature", ".js-historyTarget",
            "[data-xf-init='ad']", ".p-footer", ".notices",
        ],
    },
    "fetch_strategy": {
        "order": ["http", "cloudscraper", "browser"],
        "use_requests": True,
        "use_cloudscraper": True,
        "use_playwright": True,
        "browser_headless": False,
        "browser_channel": "chromium",
        "challenge_wait_seconds": 180,
        "auto_solve_pow": True,
        "reuse_cookies": True,
        "max_retries": 4,
        "backoff_base": 2.0,
        "user_agents": [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        ],
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge *override* onto a copy of *base*."""
    out = copy.deepcopy(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def load(path: str | Path) -> Dict[str, Any]:
    """Load config.json, merged over DEFAULTS.  Never raises on a bad file."""
    path = Path(path)
    user_cfg: Dict[str, Any] = {}
    if path.exists():
        try:
            user_cfg = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # corrupt JSON -> fall back to defaults
            print(f"[config] WARNING: could not parse {path}: {exc} "
                  f"-> using defaults")
            user_cfg = {}
    merged = _deep_merge(DEFAULTS, user_cfg)
    # Self-heal the file so it always shows the full, current schema.
    if merged != user_cfg:
        try:
            save(path, merged)
        except Exception:
            pass
    return merged


def save(path: str | Path, cfg: Dict[str, Any]) -> None:
    """Atomically write config.json."""
    path = Path(path)
    with _LOCK:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(path)
