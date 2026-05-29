"""KiwiEater — modular offline wiki archiver.

A small, self-contained toolkit that mirrors a (XenForo-style) wiki/forum
into a fully offline, navigable archive backed by a single SQLite database
per project.  Images and video are stored as compressed BLOBs, navigation
and internal links are preserved and rewritten to local routes, and the
whole thing is driven by an in-universe SCP-styled control panel.

Public surface used by the launcher (kiwieater.py):
    __version__          -> version string
    config.load(path)    -> dict
    fetcher.availability()-> {strategy: bool}
    web.make_app(cfg, projects_dir) -> Flask app
"""

__version__ = "2.0.0"
__all__ = ["__version__"]
