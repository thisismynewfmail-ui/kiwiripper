#!/usr/bin/env python3
"""
KiwiEater — modular offline wiki archiver
=========================================

Usage:
    python kiwieater.py

The package code lives in ./kiwieater_app/ (NOT ./kiwieater/). The package
is deliberately named differently from this script so Python can never
confuse the two — if both had the name 'kiwieater', `from kiwieater import
...` below would import this script back into itself and fail.

Edit `config.json` to change the bind host, port, branding, or the
fetcher-strategy toggles.
"""
from __future__ import annotations
import os
import sys
import time
import webbrowser
import threading
from pathlib import Path

# Make sure the directory containing this script is on sys.path so the
# kiwieater_app package can always be found, no matter where Python is
# invoked from (e.g. double-click, IDE, scheduled task).
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Fail loudly with a clear message if the package directory is missing
_pkg_dir = HERE / "kiwieater_app"
if not (_pkg_dir / "__init__.py").exists():
    sys.stderr.write(
        "\n[KiwiEater] ERROR: cannot find the 'kiwieater_app' package next "
        "to this script.\n"
        f"Expected at: {_pkg_dir}\n"
        "Make sure you kept the folder layout from the download:\n\n"
        "    your-folder/\n"
        "        kiwieater.py          <- this file\n"
        "        kiwieater_app/        <- the package directory\n"
        "            __init__.py\n"
        "            (other .py files)\n"
        "        config.json\n"
        "        requirements.txt\n\n"
    )
    sys.exit(1)

try:
    from kiwieater_app import __version__
    from kiwieater_app import config as cfgmod
    from kiwieater_app import fetcher
    from kiwieater_app.web import make_app
except ImportError as e:
    sys.stderr.write(
        f"\n[KiwiEater] ERROR importing the package: {e}\n"
        "Most likely a required dependency is missing. Run:\n\n"
        "    pip install -r requirements.txt\n\n"
        "If you already did, double-check you're running this in the same "
        "Python environment.\n"
    )
    sys.exit(1)


CONFIG_PATH = HERE / "config.json"


BANNER = r"""
       _  ___       _ _____      _
      | |/ (_)_   _(_)  ___|   _| |_ ___ _ __
      | ' /| \ \ / / | |_ | | | | __/ _ \ '__|
      | . \| |\ V /| |  _|| |_| | ||  __/ |
      |_|\_\_| \_/ |_|_|   \__,_|\__\___|_|

      Offline wiki archiver  ::  v{ver}
      Section 9 // K9 Archival Division
"""


def main():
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
    print(f"  Bind host     : {bind_host}:{port}"
          + ("  (LAN enabled)" if cfg.get("network_access")
             else "  (loopback only)"))
    avail = fetcher.availability()
    print("  Strategies    : "
          + ", ".join(f"{k}={'yes' if v else 'NO'}" for k, v in avail.items()))
    not_installed = [k for k, v in avail.items() if not v]
    if not_installed:
        print(f"  ↳ tip: pip install {' '.join(not_installed)}  "
              "(for stronger anti-block coverage)")
    print()

    app = make_app(CONFIG_PATH, projects_dir)

    # Open the browser shortly after the server boots
    def open_browser():
        time.sleep(1.2)
        try:
            webbrowser.open(url)
        except Exception:
            pass
    threading.Thread(target=open_browser, daemon=True).start()

    try:
        app.run(host=bind_host, port=port, debug=False,
                use_reloader=False, threaded=True)
    except KeyboardInterrupt:
        print("\nShutdown requested. Bye.")
        sys.exit(0)


if __name__ == "__main__":
    main()
