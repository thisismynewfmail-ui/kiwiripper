"""Project registry: create / list / load archive projects on disk.

A project is just a directory under projects/ containing archive.db plus a
small project.json for fast listing without opening the database.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from . import util
from .storage import Storage


def _unique_slug(projects_dir: Path, name: str) -> str:
    base = util.safe_slug(name) or "project"
    slug = base
    n = 2
    while (projects_dir / slug).exists():
        slug = f"{base}-{n}"
        n += 1
    return slug


def create_project(projects_dir: Path, name: str, base_url: str,
                   options: dict) -> dict:
    projects_dir = Path(projects_dir)
    projects_dir.mkdir(parents=True, exist_ok=True)
    slug = _unique_slug(projects_dir, name or base_url)
    pdir = projects_dir / slug
    pdir.mkdir(parents=True, exist_ok=True)

    meta = {
        "id": slug,
        "name": name or slug,
        "base_url": base_url,
        "created": datetime.utcnow().isoformat(),
        "last_run": None,
        "status": "new",
        "options": options,
    }
    (pdir / "project.json").write_text(
        json.dumps(meta, indent=2), encoding="utf-8")
    # initialise the db with metadata so it exists for resume/serve
    db = Storage(pdir / "archive.db")
    db.set_meta("name", meta["name"])
    db.set_meta("base_url", base_url)
    db.set_meta("options", options)
    db.set_meta("created", meta["created"])
    db.close()
    return meta


def load_project(projects_dir: Path, project_id: str) -> dict | None:
    pdir = Path(projects_dir) / project_id
    pj = pdir / "project.json"
    if not pj.exists():
        return None
    try:
        return json.loads(pj.read_text(encoding="utf-8"))
    except Exception:
        return None


def project_dir(projects_dir: Path, project_id: str) -> Path:
    return Path(projects_dir) / project_id


def list_projects(projects_dir: Path) -> list[dict]:
    projects_dir = Path(projects_dir)
    out = []
    if not projects_dir.exists():
        return out
    for pdir in sorted(projects_dir.iterdir()):
        if not pdir.is_dir():
            continue
        meta = load_project(projects_dir, pdir.name)
        if not meta:
            continue
        # enrich with live stats from the db (best-effort)
        try:
            db = Storage(pdir / "archive.db")
            counts = db.queue_counts()
            meta["pages"] = db.page_count()
            meta["assets"] = db.asset_count()
            meta["asset_bytes"] = db.asset_bytes_total()
            meta["queue"] = counts
            meta["status"] = db.get_meta("status", meta.get("status", "new"))
            meta["last_run"] = db.get_meta("last_run", meta.get("last_run"))
            db.close()
        except Exception:
            meta.setdefault("pages", 0)
            meta.setdefault("assets", 0)
        out.append(meta)
    out.sort(key=lambda m: m.get("created", ""), reverse=True)
    return out


def update_project(projects_dir: Path, project_id: str, **fields) -> None:
    meta = load_project(projects_dir, project_id) or {}
    meta.update(fields)
    meta["updated"] = time.time()
    pdir = project_dir(projects_dir, project_id)
    (pdir / "project.json").write_text(
        json.dumps(meta, indent=2), encoding="utf-8")
