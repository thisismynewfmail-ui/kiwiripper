#!/usr/bin/env python3
"""
KiwiEater — offline wiki archiver  ::  S-COM ARCHIVE SUITE
==========================================================

Run it:

    python kiwieater.py

It boots a local web server and opens an in-universe SCP-styled control
panel in your browser.  From there you register a target (e.g.
https://kiwifarms.st/), tune the extraction, and run it.  The archive is
stored as a single SQLite database per project (images & video as BLOBs)
and is browsable fully offline — index, gallery, character/record search,
and preserved internal navigation — straight from this same server.

KiwiFlare (the site's Cloudflare-style proof-of-work + captcha wall) is
handled by a layered fetch strategy that ends in a *real* browser: in
headed mode you can solve a captcha by hand and the crawl resumes
automatically.  Install the browser engine once with:

    pip install -r requirements.txt
    python -m playwright install chromium

Edit config.json (or use the panel) for branding, network/LAN access,
ports, delays, and the fetch-strategy toggles.
"""
from __future__ import annotations

import sys
import threading
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

_pkg_dir = HERE / "kiwieater_app"
if not (_pkg_dir / "__init__.py").exists():
    sys.stderr.write(
        "\n[KiwiEater] ERROR: the 'kiwieater_app' package is missing next to "
        f"this script.\nExpected at: {_pkg_dir}\nKeep the folder layout from "
        "the download intact.\n\n")
    sys.exit(1)

try:
    from kiwieater_app import __version__
    from kiwieater_app import config as cfgmod
    from kiwieater_app import fetcher
    from kiwieater_app.web import make_app
except ImportError as exc:
    sys.stderr.write(
        f"\n[KiwiEater] ERROR importing the package: {exc}\n"
        "A dependency is probably missing. Run:\n\n"
        "    pip install -r requirements.txt\n\n")
    sys.exit(1)


CONFIG_PATH = HERE / "config.json"

BANNER = r"""
   ___  ___ ___    _   _ _    _ _ ___   ___   _ _____ ___ ___
  / __|/ __/ _ \  | | / | |  | | | __| /   \ | |_   _| __| _ \
  \__ \ (_| (_) | | |/ /| |/\| | | _|  | () || |_| | | _||   /
  |___/\___\___/  |_/_/ |__/\__|_|___|  \__/ |_|_|_| |___|_|_\

  KiwiEater  ::  S-COM ARCHIVE SUITE  ::  v{ver}
  K9 ARCHIVAL DIVISION // SECURE · CONTAIN · PRESERVE
"""


def main() -> None:
    cfg = cfgmod.load(CONFIG_PATH)
    projects_dir = HERE / cfg.get("projects_dir", "projects")
    projects_dir.mkdir(parents=True, exist_ok=True)

    bind_host = (cfg.get("network_host", "0.0.0.0")
                 if cfg.get("network_access") else cfg.get("host", "127.0.0.1"))
    port = int(cfg.get("port", 7743))
    ui_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::") else bind_host
    url = f"http://{ui_host}:{port}/"

    print(BANNER.format(ver=__version__))
    print(f"  Control panel : {url}")
    print(f"  Bind          : {bind_host}:{port}" +
          ("   (LAN enabled)" if cfg.get("network_access") else "   (loopback only)"))
    avail = fetcher.availability()
    print("  Strategies    : " +
          ", ".join(f"{k}={'yes' if v else 'NO'}" for k, v in avail.items()))
    missing = [k for k, v in avail.items() if not v]
    if missing:
        print(f"  ↳ tip: pip install {' '.join(missing)}   "
              "(stronger anti-block coverage)")
    if avail.get("playwright"):
        print("  ↳ if Chromium is not installed: python -m playwright install chromium")
    print()

    app = make_app(CONFIG_PATH, projects_dir)

    if cfg.get("open_browser_on_start", True):
        def _open():
            time.sleep(1.3)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    try:
        app.run(host=bind_host, port=port, debug=False,
                use_reloader=False, threaded=True)
    except KeyboardInterrupt:
        print("\nShutdown requested. Archive preserved. Bye.")
        sys.exit(0)


if __name__ == "__main__":
    main()
