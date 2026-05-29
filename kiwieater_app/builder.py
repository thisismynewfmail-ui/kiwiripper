"""Serve-time rendering of the offline archive.

Rather than exporting tens of thousands of fragile static files, KiwiEater
serves the archive live from the SQLite store.  At render time we rewrite:

  * internal <a href>   -> /archive/<project>/page/<id>     (navigable)
  * un-archived same-site links -> a disabled "not archived yet" marker
  * external links      -> inert text (keeps the brief's "no external content")
  * <img>/<video> src   -> /archive/<project>/asset/<id>    (BLOB stream)

This guarantees internal navigation, gallery and search all work, and that
images load from the stored blobs every time.
"""
from __future__ import annotations

import html as _html

from bs4 import BeautifulSoup

from . import util

# 1x1 transparent gif for missing images
_MISSING_IMG = ("data:image/gif;base64,"
                "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


def render_page(db, project_id: str, page_row) -> str:
    """Return the rewritten content HTML fragment for one page."""
    soup = BeautifulSoup(page_row["html"] or "", "lxml")
    base = page_row["orig_url"] or page_row["url"]
    url_map = db.url_to_pageid_map()
    root_host = util.registrable_host(base).split(":")[0]

    # --- rewrite links ---------------------------------------------------
    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        nurl = util.normalize_url(href, base)
        if not nurl.startswith("http"):
            continue
        pid = url_map.get(nurl)
        if pid:
            a["href"] = f"/archive/{project_id}/page/{pid}"
            a["class"] = a.get("class", []) + ["k-link"]
        elif util.same_site(nurl, root_host, []):
            # same-site but not (yet) archived
            a["href"] = "#"
            a["class"] = a.get("class", []) + ["k-link", "k-missing"]
            a["title"] = "Not archived"
        else:
            # external — neutralise into inert text
            span = soup.new_tag("span")
            span["class"] = ["k-external"]
            span.string = a.get_text() or nurl
            span["title"] = f"External link (not archived): {nurl}"
            a.replace_with(span)

    # --- rewrite images --------------------------------------------------
    for img in soup.find_all("img"):
        src = (img.get("src") or img.get("data-src")
               or img.get("data-url") or "")
        if not src and img.get("srcset"):
            src = img["srcset"].split(",")[0].split()[0]
        for attr in ("srcset", "data-src", "data-url", "loading"):
            if img.has_attr(attr):
                del img[attr]
        nurl = util.normalize_url(src, base) if src else ""
        aid = db.asset_id_for_url(nurl) if nurl else None
        if aid:
            img["src"] = f"/archive/{project_id}/asset/{aid}"
            img["loading"] = "lazy"
            img["class"] = img.get("class", []) + ["k-img"]
        else:
            img["src"] = _MISSING_IMG
            img["class"] = img.get("class", []) + ["k-img", "k-missing-img"]
            img["alt"] = (img.get("alt") or "") + " [image not archived]"

    # --- rewrite video ---------------------------------------------------
    for tag in soup.find_all(["video", "source"]):
        src = tag.get("src") or ""
        nurl = util.normalize_url(src, base) if src else ""
        aid = db.asset_id_for_url(nurl) if nurl else None
        if aid:
            tag["src"] = f"/archive/{project_id}/asset/{aid}"
        elif tag.name == "source":
            tag.decompose()

    return str(soup)


def breadcrumb(db, page_row):
    """A tiny, reliable breadcrumb built from the stored title + kind."""
    return {"title": page_row["title"], "kind": page_row["kind"],
            "orig_url": page_row["orig_url"]}


def index_data(db) -> dict:
    """Grouped page listing for the archive index."""
    groups = {}
    for row in db.iter_pages():
        groups.setdefault(row["kind"], []).append(
            {"id": row["id"], "title": row["title"], "url": row["url"]})
    summary = [{"kind": r["kind"], "count": r["c"]}
               for r in db.kinds_summary()]
    return {"groups": groups, "summary": summary,
            "pages": db.page_count(), "assets": db.asset_count(),
            "bytes": db.asset_bytes_total()}


def escape(text: str) -> str:
    return _html.escape(text or "")
