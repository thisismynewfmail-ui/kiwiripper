# KiwiEater — S-COM Archive Suite

> Offline wiki/forum archiver with an in-universe **SCP Foundation** control
> terminal. Mirrors a site (e.g. `https://kiwifarms.st/`) into a single
> SQLite database per project — images & video stored as compressed BLOBs —
> and serves it back as a fully **offline, navigable** archive with a
> preserved internal link graph, index, gallery and full-text search.

```
   SECURE · CONTAIN · PRESERVE
```

## Quick start

```bash
pip install -r requirements.txt
python -m playwright install chromium      # required to defeat KiwiFlare
python kiwieater.py
```

The control panel opens automatically at <http://127.0.0.1:7743/>.

1. **Register a target** — give it a name and the source URL.
2. Pick the new containment cell from **Containment Cells**.
3. Tune **Extraction Parameters** and **Fetch Strategy** if you like.
4. Hit **Begin Extraction**. Watch the telemetry feed.
5. When done (or any time), click **Open Archive** to browse it offline.

## Beating KiwiFlare (the 403 / captcha wall)

KiwiFarms sits behind **KiwiFlare**, a Cloudflare-style proof-of-work +
captcha interstitial. The old archiver mistook that wall for content and
"finished" in seconds having saved nothing. KiwiEater fixes this with a
layered fetch ladder:

| Strategy | What it does |
|----------|--------------|
| `http` | requests session with realistic, rotating browser headers + persistent cookies |
| `cloudscraper` | heuristic JS-challenge solver over plain HTTP |
| `browser` | a **real Chromium** (Playwright) that executes the proof-of-work automatically; in **headed** mode you can solve a captcha by hand and the crawl resumes the moment the page clears |

Once the clearance cookie is earned it is shared back to the fast HTTP path
(and persisted to disk), so the heavy browser is only used to break through
the wall — not for every page. If the cookie expires mid-crawl, the next
challenge automatically re-escalates to the browser.

> **Tip:** keep *Headless browser* **off** in the panel if you expect a
> manual captcha — you need to see the window to click it.

Challenge responses are *detected* and **never** stored as pages, so a run
can no longer "succeed" without actually archiving anything. Check
`projects/<cell>/session.log` for a full trace of any run.

## What gets archived

- **Structured, skeletal pages** — the main content region only; site chrome,
  ads, signatures and external content are stripped.
- **Preserved navigation** — breadcrumbs, pagination, thread/member links are
  followed and rewritten so you browse post-to-post exactly like the live
  site. External links are neutralised to inert text.
- **Images & video** as de-duplicated SQLite BLOBs (dedup by SHA-256).
- **Index** (grouped by record type), **Gallery**, and **full-text Search**
  (SQLite FTS5, with a LIKE fallback).
- **Resumable** — the crawl frontier lives in the `queue` table, so a
  cancelled run continues exactly where it stopped. Select the cell again and
  press **Resume Extraction**.

## Configuration (`config.json`)

Everything in the panel writes here; you can also edit it directly. Highlights:

- `branding.*` — heading/sub-heading/footer shown on the archive sites.
- `network_access` + `network_host`/`port` — serve over your LAN.
- `crawl_defaults.*` — max pages/depth, **sleep delays between pages**
  (`delay_min`/`delay_max`), timeouts, asset size cap, include/exclude
  URL patterns, content strip selectors.
- `fetch_strategy.*` — toggle each engine, headless on/off, challenge wait,
  cookie reuse, retries/backoff, rotating user-agents.

## Layout

```
kiwieater.py             launcher (boots server, opens the panel)
config.json              all settings & branding
kiwieater_app/
    config.py            defaults + deep-merge loader
    util.py              URL normalization, challenge detection
    storage.py           per-project SQLite (pages, BLOB assets, queue, FTS)
    fetcher.py           layered anti-block fetch (http/cloudscraper/browser)
    crawler.py           crawl loop, extraction, link graph, CrawlManager
    projects.py          project registry (create/list/resume)
    builder.py           serve-time link/image rewriting, index/gallery/search
    web.py               Flask app (control API + offline archive server)
    templates/ static/   SCP-themed UI (CRT scanlines, containment ring, etc.)
```

Archives live under `projects/` (git-ignored).
