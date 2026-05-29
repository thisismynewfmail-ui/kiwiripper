"""Flask application: in-universe control panel + offline archive server."""
from __future__ import annotations

import threading
from pathlib import Path

from flask import (Flask, Response, abort, jsonify, render_template,
                   request, send_file)

from . import __version__, builder, config as cfgmod, fetcher, projects
from .crawler import CrawlManager
from .storage import Storage

import io

MANAGER = CrawlManager()
_STORAGE_CACHE: dict[str, Storage] = {}
_CACHE_LOCK = threading.Lock()


def make_app(config_path: Path, projects_dir: Path) -> Flask:
    config_path = Path(config_path)
    projects_dir = Path(projects_dir)
    here = Path(__file__).resolve().parent

    app = Flask(__name__,
                template_folder=str(here / "templates"),
                static_folder=str(here / "static"))
    app.config["JSON_SORT_KEYS"] = False

    def cfg() -> dict:
        return cfgmod.load(config_path)

    def get_storage(project_id: str) -> Storage:
        with _CACHE_LOCK:
            st = _STORAGE_CACHE.get(project_id)
            if st is None:
                pdir = projects.project_dir(projects_dir, project_id)
                if not (pdir / "archive.db").exists():
                    abort(404)
                st = Storage(pdir / "archive.db")
                _STORAGE_CACHE[project_id] = st
            return st

    def branding() -> dict:
        return cfg().get("branding", {})

    # ----------------------------------------------------------- control UI
    @app.route("/")
    def home():
        c = cfg()
        return render_template(
            "index.html",
            version=__version__,
            branding=c.get("branding", {}),
            availability=fetcher.availability(),
            config=c)

    # ------------------------------------------------------------- config API
    @app.route("/api/config", methods=["GET", "POST"])
    def api_config():
        if request.method == "GET":
            return jsonify(cfg())
        data = request.get_json(force=True, silent=True) or {}
        current = cfg()
        # shallow-merge top level, deep-merge known nested dicts
        for k, v in data.items():
            if isinstance(v, dict) and isinstance(current.get(k), dict):
                current[k].update(v)
            else:
                current[k] = v
        cfgmod.save(config_path, current)
        return jsonify({"ok": True, "config": current})

    @app.route("/api/availability")
    def api_availability():
        return jsonify(fetcher.availability())

    # ------------------------------------------------------------ project API
    @app.route("/api/projects", methods=["GET", "POST"])
    def api_projects():
        if request.method == "GET":
            return jsonify(projects.list_projects(projects_dir))
        data = request.get_json(force=True, silent=True) or {}
        name = (data.get("name") or "").strip()
        base_url = (data.get("base_url") or "").strip()
        if not base_url:
            return jsonify({"ok": False, "error": "base_url required"}), 400
        if not base_url.startswith("http"):
            base_url = "https://" + base_url
        c = cfg()
        opts = dict(c.get("crawl_defaults", {}))
        opts.update(data.get("options", {}))
        opts["base_url"] = base_url
        opts["name"] = name or base_url
        meta = projects.create_project(projects_dir, opts["name"], base_url, opts)
        return jsonify({"ok": True, "project": meta})

    @app.route("/api/projects/<pid>", methods=["GET"])
    def api_project(pid):
        meta = projects.load_project(projects_dir, pid)
        if not meta:
            abort(404)
        try:
            st = get_storage(pid)
            meta["queue"] = st.queue_counts()
            meta["pages"] = st.page_count()
            meta["assets"] = st.asset_count()
        except Exception:
            pass
        return jsonify(meta)

    @app.route("/api/projects/<pid>/start", methods=["POST"])
    def api_start(pid):
        meta = projects.load_project(projects_dir, pid)
        if not meta:
            abort(404)
        if MANAGER.is_running():
            return jsonify({"ok": False,
                            "error": "A crawl is already running."}), 409
        data = request.get_json(force=True, silent=True) or {}
        c = cfg()
        opts = dict(c.get("crawl_defaults", {}))
        opts.update(meta.get("options", {}))
        opts.update(data.get("options", {}))   # live overrides from the panel
        opts["base_url"] = meta["base_url"]
        opts["name"] = meta["name"]
        # drop cached storage so the crawl thread owns its own connection
        with _CACHE_LOCK:
            old = _STORAGE_CACHE.pop(pid, None)
            if old:
                try:
                    old.close()
                except Exception:
                    pass
        pdir = projects.project_dir(projects_dir, pid)
        started = MANAGER.start(pdir, opts, c.get("fetch_strategy", {}))
        projects.update_project(projects_dir, pid, status="running",
                                options=opts)
        return jsonify({"ok": started})

    @app.route("/api/stop", methods=["POST"])
    def api_stop():
        MANAGER.stop()
        return jsonify({"ok": True})

    @app.route("/api/status")
    def api_status():
        return jsonify(MANAGER.snapshot())

    @app.route("/api/logs")
    def api_logs():
        since = int(request.args.get("since", 0))
        return jsonify({"logs": MANAGER.logs_since(since),
                        "status": MANAGER.snapshot()})

    # ============================================================ ARCHIVE ===
    @app.route("/archive/<pid>/")
    def archive_index(pid):
        st = get_storage(pid)
        data = builder.index_data(st)
        meta = projects.load_project(projects_dir, pid) or {}
        return render_template("archive_index.html", pid=pid, data=data,
                               meta=meta, branding=branding())

    @app.route("/archive/<pid>/page/<int:page_id>")
    def archive_page(pid, page_id):
        st = get_storage(pid)
        row = st.get_page(page_id)
        if not row:
            abort(404)
        content = builder.render_page(st, pid, row)
        meta = projects.load_project(projects_dir, pid) or {}
        return render_template("archive_page.html", pid=pid, page=row,
                               content=content, meta=meta, branding=branding())

    @app.route("/archive/<pid>/asset/<int:asset_id>")
    def archive_asset(pid, asset_id):
        st = get_storage(pid)
        row = st.get_asset(asset_id)
        if not row:
            abort(404)
        return send_file(io.BytesIO(row["data"]),
                         mimetype=row["content_type"] or "application/octet-stream",
                         download_name=f"asset-{asset_id}",
                         max_age=86400)

    @app.route("/archive/<pid>/gallery")
    def archive_gallery(pid):
        st = get_storage(pid)
        page = max(0, int(request.args.get("p", 0)))
        per = 120
        items = st.gallery(limit=per, offset=page * per)
        meta = projects.load_project(projects_dir, pid) or {}
        return render_template("archive_gallery.html", pid=pid, items=items,
                               page=page, per=per, meta=meta,
                               branding=branding())

    @app.route("/archive/<pid>/search")
    def archive_search(pid):
        st = get_storage(pid)
        q = request.args.get("q", "").strip()
        results = st.search(q, limit=150) if q else []
        meta = projects.load_project(projects_dir, pid) or {}
        return render_template("archive_search.html", pid=pid, q=q,
                               results=results, meta=meta, branding=branding())

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("error.html", code=404,
                               message="Record not found in containment.",
                               branding=branding()), 404

    @app.errorhandler(500)
    def server_error(_e):
        return render_template("error.html", code=500,
                               message="Containment breach in the archive layer.",
                               branding=branding()), 500

    return app
