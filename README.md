# envwatch — monthly Sentinel-2 change detection for monitored sites

A memory-bounded pipeline that, every month, picks the best Sentinel-2 scene(s)
per site, computes vegetation or water indices straight from remote COGs (no
scene downloads), compares them with a seasonal baseline, and writes COGs,
change polygons, statistics and STAC metadata. It is designed to run on a
16 GB MacBook Air and to scale out on a server by changing one setting.

---

## Running the stack

```bash
cd deploy && ./init-env.sh
echo 'COMPOSE_FILE=docker-compose.yml:docker-compose.build.yml' >> .env    # build from this checkout
docker compose up -d --build     # http://localhost:8081/browser/
docker compose run --rm -v /path/to/boundaries:/in:ro envwatch sites-publish /in/sites.shp --name-field NAME --ref-field FID
docker compose run --rm envwatch baseline --season all
docker compose run --rm envwatch run --period 2026-07
```

Only nginx publishes a port: `/stac/`, `/tiler/`, `/browser/`, `/viewer/`, `/rustfs/console/`, and the S3 API at `/`.
Each run also writes `alerts/year=/month=/alerts.parquet` (all sites, rebuildable with `alerts-index`), and
`export` / `import` move finished results to another instance without reprocessing.
Sites come from a GeoParquet register in object storage (`sites_source`), written by `sites-publish`; it
carries each site's tile codes, so no STAC search is needed to find them.
Servers run the images CI builds, without the source: see [docs/prod-deployment.md](docs/prod-deployment.md).

`ENVWATCH_*` environment variables override the addresses in `config/settings.yaml`. Object storage is RustFS
(sections below that mention MinIO describe the same S3 role). The full runbook, including production and
scheduling, is `docs/envwatch-runbook.md` in the platform repository.

### Used by the NEMA platform

- **Alert types.** `alert_types` in `config/settings.yaml` holds NEMA's triggers and severities (forest loss,
  wetland conversion, water body change, built-up expansion, vegetation decline). Patches that pass one get
  `alert_type` and `severity` columns; the platform loads only those. After changing them, run
  `docker compose run --rm envwatch recalibrate`: it relabels processed months without reading imagery.
  Built-up expansion has no detection yet; vegetation decline needs NDVI baselines for forests.
- **What the platform reads:** the STAC items (their statistics, run id and `envwatch:alerts_rev`) and the patch
  files they link, with the read-only S3 key.
- **Timing:** run the month early on the 5th, Uganda time; the platform loads results at 05:00.

## 1. Why the Dask version choked, and what replaces it

A typical Dask-per-site setup goes wrong in a few known ways:

| Symptom | Cause | What this design does instead |
|---|---|---|
| RAM fills even on a 16-core/16 GB VM | One big task graph across sites. The scheduler keeps intermediates alive until every dependent task finishes, and `odc-stac`/`stackstac` chunks across many dates multiply that. | **No Dask.** Each site is a plain loop over fixed-size blocks: read, compute, write to disk, free. |
| Memory never comes back | numpy/GDAL fragmentation plus the GDAL block cache in long-lived workers | Each site runs in a **fresh `spawn`ed process that exits**, so the OS takes back every byte. |
| One bad site kills the run | Shared workers | A crash or OOM kill (exit −9) is recorded for that site and the run continues. |
| Slow anyway | The work is **network-bound** (HTTP range reads), not CPU-bound | Threads for I/O inside a site; a few processes across sites, capped by a memory estimate. |

## 2. Architecture

```
 5th of month (cron / launchd)
        │
        ▼
 runner.run_month ──► ONE STAC search: all tiles of all sites, whole month ──► cached JSON
        │                   (registry tile codes → query on grid:code, no AOI geometry calls)
        │
        ├─ site A ─┐  isolated process each (workers = min(requested, memory budget / estimate))
        ├─ site B ─┤
        └─ site C ─┘
             │
             ├─ select   : top-3 scenes per tile by eo:cloud_cover → read SCL at 60 m over the AOI only
             │             → greedy max-coverage (best per tile + gap-fill), recency bonus,
             │             window 7 d → 14 d → 31 d if too cloudy
             ├─ blocks   : for each 2048² window: stream bands (10 m) → SCL mask (dilated) →
             │             index → mosaic (first clear pixel wins, best scene first) → clip to AOI →
             │             read baseline window → Δ, robust z → class → write → free
             ├─ finalize : tiled GTiff → COG (overviews, DEFLATE+predictor)
             ├─ patches  : connected components ≥ MMU → GeoParquet polygons
             └─ upload   : S3 / MinIO (or local folder), STAC item JSON
        │
        ▼
 parent: site_runs + site_monthly_stats rows (SQLite / Postgres), STAC API registration,
         webhook alert, healthcheck ping, JSON-lines log + run summary
```

### Key design decisions

- **Deterministic site grid.** Each site has a fixed UTM GeoBox snapped to 10 m.
  Baselines and every monthly layer share exactly the same pixels, so baseline
  reads are plain window offsets, and months can be stacked or swiped without
  resampling.
- **AOI-level cloud scoring.** `eo:cloud_cover` describes the whole 110 km tile.
  Instead, the SCL layer is read at 60 m for the AOI only (KBs, not MBs) to score
  what is actually clear over the forest.
- **Mosaic by priority, after masking.** Each scene is masked before it is
  merged, so a cloud in the best scene falls through to the next one. If the
  7-day window leaves holes, older scenes from the month fill them
  (`gap_fill_window_days`). The scene dates used are recorded in the stats.
- **Two-part change test.** A pixel is flagged as loss only if Δ ≤ −`abs_threshold`
  **and** z ≤ −`z_threshold`, where z uses the baseline's robust spread (MAD).
  This cuts false alarms in pixels that vary naturally.
- **Streaming statistics.** Mean, std, percentiles (histogram) and loss/gain area
  are accumulated block by block. The full raster is never needed in memory.
- **Persist step by step.** Outputs are written to disk block by block. Only the
  patch step reads a whole site layer, and only a uint8 class plus a float32 Δ.

## 3. Memory and speed (measured on synthetic data)

| Site | Pixels @10 m | Peak RSS | Compute time |
|---|---|---|---|
| ~20,000 ha (test AOI) | 1.9 M | ~650 MB | 3.5 s |
| ~100,000 ha | 10 M | ~1.0 GB | 11 s |

About 600 MB of that is just Python + GDAL + libraries. Memory is set by
`block_size`, not by forest size. Budget per block is roughly
`block² × (7 bands × 6 B + n_indices × 20 B)`, which is about 300 MB at 2048².

**Getting 10 forests under 5 minutes on a MacBook.** Real runs are dominated by
network reads. A 20,000 ha forest needs about 4 bands × 2 M px, roughly 15–30 MB
of compressed COG tiles. At typical Nairobi bandwidth that is about 5–15 s per
site, plus about 2 s of process start-up. Sequential processing gives about
1–3 min for 10 small or medium forests; `workers: 2–3` roughly halves that.
Large forests (Mau-scale, 400k ha) take about 1–2 min each, mostly network.
Two levers matter most:
1. `read_threads` (8–16): concurrent range requests per process.
2. **Provider choice**: Earth Search COGs are in AWS us-west-2. Planetary
   Computer is in Azure West Europe, usually much closer to Kenya. Benchmark both
   (`provider:` setting); the code supports both.

### Should it run in parallel?

- **On the MacBook:** `workers: 2` (3 at most) with `read_threads: 8`. Parallelism
  helps because the work waits on the network, but each worker costs about
  0.7–1.2 GB and multiplies concurrent HTTP connections. `plan_workers()`
  enforces `memory_budget_gb` either way.
- **On the 16-core / 16 GB server:** `workers: 4–6`, `read_threads: 8`. CPU is
  not the limit; memory and bandwidth are.
- **Never:** threads across sites (GDAL plus numpy temporaries in one process
  share a heap that never shrinks) or Dask for this shape of work.
- `--inline` runs everything in one process for debugging.

## 4. Outputs, formats and your open questions

### Bucket layout (one immutable object per site, product and month)
```
baselines/{site}/{site}_{index}_{season}_baseline.tif     bands: median, robust_std, count
sites/{site}/{index}/{YYYY}/{site}_{index}_{YYYY-MM}.tif   monthly index COG
sites/{site}/change/{YYYY}/{site}_{index}_delta_{YYYY-MM}.tif
sites/{site}/change/{YYYY}/{site}_{index}_class_{YYYY-MM}.tif   0 out,1 stable,2 loss,3 gain,4 no-obs
sites/{site}/alerts/{YYYY}/{site}_{index}_patches_{YYYY-MM}.parquet   GeoParquet polygons
stac/{collection}/{item_id}.json
```

### Q1. Should all monthly indices be mosaicked into one layer?
**No, not as the stored product.** Keep **one COG per site per month**:
- Each run writes new files and never rewrites old ones, so a failed run cannot
  corrupt history, and a rerun replaces exactly one object.
- Sites have different CRSs (UTM 36/37) and different dates. A single mosaic
  forces reprojection and loses which scene each pixel came from.
- Tilers can mosaic on the fly whenever a "whole region this month" view is
  needed (titiler-pgstac searches or MosaicJSON). Nothing has to be baked.

If time-series *analysis* (per-pixel trends, anomaly persistence) becomes a
need, add a **per-site Zarr cube** (`time × y × x`, one chunk per month) as a
derived product. Appending each month is cheap because the grid is fixed.
**GeoZarr** is the emerging convention for geospatial metadata in Zarr; it is
worth adopting when the tooling (TiTiler, QGIS) reads it reliably. COG stays
the source of truth.

### Q2. How do users find layers, see a time series, and swipe-compare?
1. **STAC for your own outputs.** Each monthly layer is a STAC item with
   `envwatch:site_id`, `envwatch:period`, `envwatch:season` and the key stats as
   properties. Query it like any catalogue (“EVI for kakamega, 2026”).
2. **TiTiler** serves map tiles directly from the COGs (no pre-rendered tiles).
   titiler-pgstac gives `/collections/{c}/items/{id}/tiles/...` and mosaic search.
3. **Viewer** (`viewer/index.html`): site picker, two month selectors, and a
   draggable swipe line between two synced MapLibre maps. It can show index,
   Δ-vs-baseline or the change class. The card shows that month's stats.
4. **Charts:** time-series plots come from the `site_monthly_stats` table (cheap
   and instant). Per-pixel time series can use TiTiler's point endpoint across
   items, or the optional Zarr cube.
5. QGIS users can add the STAC API with the built-in STAC browser.

### Q3. Can there be a local STAC API?
Yes. `deploy/docker-compose.yml` runs **MinIO + PostgreSQL/pgSTAC +
stac-fastapi-pgstac + titiler-pgstac + STAC Browser** (the same components as
eoAPI). It uses about 1.5 GB RAM, which is fine on the Mac. Set
`stac_api_url: http://localhost:8081` and the runner POSTs each new item
(transactions extension). The same Postgres can hold `site_monthly_stats`
(set `db_url`), so one database serves both catalogue and stats.

**Lighter option:** the pipeline already writes static STAC JSON to
`stac/` in the bucket. Add a root `catalog.json` linking them (pystac can
generate it) and STAC Browser can browse it as a static catalogue. You can move
to pgSTAC later without changing the pipeline.

Note that this local API catalogues **your outputs**. Sentinel-2 search still
goes to Earth Search or Planetary Computer, once per run, and is cached.

## 5. Tooling: what's worth adopting

| Tool | Verdict for this pipeline |
|---|---|
| **odc-stac + rasterio/GDAL** (used) | Best fit: streams windows from COGs onto an exact GeoBox, with an eager thread pool and no Dask. |
| stackstac | Good, but built around Dask arrays; odc-stac's eager path is simpler for bounded memory. |
| **COG** (used) | Right format for per-month rasters you tile, swipe and share. |
| **GeoParquet** (used) | Change polygons and the site registry. Small, fast, readable by DuckDB, GeoPandas and QGIS. |
| **stac-geoparquet / DuckDB** | Useful later: store all scene metadata or your STAC items as Parquet and query locally with DuckDB, with zero API calls. |
| Zarr / GeoZarr | Add later for per-site analysis cubes (see Q1). Not needed for v1. |
| **TiTiler / titiler-pgstac** | Dynamic tiles from COGs; powers the viewer. |
| SNAP | Heavy Java desktop/graph tool built around SAFE products. Worth it for **Sentinel-1 SAR** preprocessing, not for an optical index pipeline. |
| WhiteboxTools | Strong for terrain/hydrology (e.g. wetland catchments); not needed for change detection. |
| openEO (CDSE) / Google Earth Engine | Server-side compute, so no local memory concerns. A good option for **building baselines** (5 years × many scenes) or if sites grow to hundreds. Keep the monthly run local. |
| Prefect / Dagster | Optional. The built-in run tables, logs and healthcheck cover monitoring; add Prefect if you want a UI and retries across many pipelines. |

## 6. Monitoring and failure tracing

- **JSON-lines logs**: `work/logs/run_<run_id>.jsonl`. Every line carries
  `run_id`, `site_id` and `period`; each step logs duration and RSS.
- **DB tables**: `pipeline_runs` (status ok/partial/failed, counts, config
  snapshot) and `site_runs` (status, **failed_step**, error, seconds,
  peak RSS, per-step timings, scenes used, output hrefs).
  `envwatch status` and `envwatch status --run <id>` show them.
- Site statuses: `ok`, `no_scenes`, `no_baseline`, `failed`, `crashed` (with an
  OOM hint on exit −9), `timeout`, `skipped`.
- **Idempotent reruns**: sites already done for the period are skipped; `--force`
  reprocesses them. STAC search results are cached, so retries don't hit the API.
- **Dead-man's switch**: set `healthcheck_url` (healthchecks.io or self-hosted).
  You get alerted if the 5th passes without a successful run, not only on errors.
- **Alerts**: `alert_webhook` gets a message when any site's loss ≥ `alert_min_loss_ha`.
- Exit code is 1 if any site failed, so cron and launchd can notice.

## 7. Scheduling

**MacBook (launchd; runs on wake if the Mac was asleep at the scheduled time)**
`~/Library/LaunchAgents/org.envwatch.monthly.plist`:
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>org.envwatch.monthly</string>
  <key>WorkingDirectory</key><string>/Users/YOU/envwatch</string>
  <key>ProgramArguments</key><array>
    <string>/Users/YOU/envwatch/.venv/bin/envwatch</string><string>run</string></array>
  <key>StartCalendarInterval</key><dict><key>Day</key><integer>5</integer>
    <key>Hour</key><integer>6</integer><key>Minute</key><integer>17</integer></dict>
  <key>StandardErrorPath</key><string>/Users/YOU/envwatch/work/logs/launchd.err</string>
</dict></plist>
```
`launchctl load ~/Library/LaunchAgents/org.envwatch.monthly.plist`

**Server (cron), without Docker**: `17 0 5 * * cd /opt/envwatch && .venv/bin/envwatch run >> work/logs/cron.log 2>&1`
(server clock on Uganda time; `17 21 4 * *` on a UTC clock). **With the Compose stack** use the lines in the
platform's `docs/envwatch-runbook.md`, section 5.6.

## 8. Quickstart

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"            # add ".[pc]" for Planetary Computer, ".[postgres]" for Postgres
pytest -q                          # offline end-to-end tests with synthetic scenes

# 1. tile registry (once): S2 grid KML -> GeoParquet, then minimal tile set per AOI
envwatch registry --grid s2_grid.parquet --write

# 2. seasonal baselines (once per site; slow, network-heavy, can run overnight)
envwatch baseline --season all

# 3. monthly run (defaults to previous month)
envwatch run                       # or: --period 2026-11 --site kakamega --workers 2
envwatch status
```

## 9. Method notes and caveats

- **Season choice.** The default calendar in `config/settings.yaml` is set for
  Uganda (dry December–February and June–August, the rest wet). Rainfall regimes
  differ, so override per site in `sites.yaml`. Comparing a wet-season month against a dry-season
  baseline is the biggest source of false change.
- **Thresholds** in `change_rules` are starting points. Calibrate them per site
  type against a few known events (logging, fire, encroachment) and field checks.
- **Reflectance harmonisation.** Scale and offset come from each asset's
  `raster:bands` metadata where present; otherwise the ESA processing-baseline
  ≥ 04.00 offset (−0.1) is applied. Mixing harmonised and unharmonised data
  would create fake change, so build baselines and monthly runs from the same
  collection (Earth Search `sentinel-2-c1-l2a`).
- **SCL misses** thin cloud, haze and cloud edges. Mitigations: dilation
  (`cloud_dilate_px`) and the two-part test. If false alarms persist, swap in a
  better mask (e.g. OmniCloudMask or s2cloudless) inside `masking.py`.
- **Wet-season cloud.** Some months will have little clear data. Those show up
  as low `valid_pct` and `no_obs` pixels rather than false alarms. A later
  upgrade is Sentinel-1 backscatter for forest loss in cloudy months.
- **Alert persistence.** Flag a patch as *confirmed* when it is still loss the
  next month. The patch GeoParquets make this a simple spatial join.

## 10. Code map

| Module | Role |
|---|---|
| `config.py` | Typed YAML settings and site registry |
| `providers.py` | Earth Search / Planetary Computer definitions, reflectance scaling |
| `search.py` | One batched, cached, deduplicated STAC search per run |
| `selection.py` | AOI-level clear-area scoring, greedy best-per-tile plus gap-fill, window fallback |
| `geo.py` | Deterministic UTM site grid, AOI mask, block iterator |
| `reader.py` | GDAL tuning, eager odc-stac window reads, DN→reflectance, loader hook |
| `indices.py` | NDVI, EVI, NBR, NDMI, NDWI, MNDWI |
| `change.py` | Δ / robust-z classification, patch polygons |
| `stats.py` | Streaming site statistics |
| `pipeline.py` | One site, one month, block by block |
| `baseline.py` | Seasonal median + robust std + count baselines |
| `runner.py` | Run orchestration, isolated worker processes, memory-aware worker count |
| `storage.py` | Local / S3 storage, windowed GTiff → COG |
| `db.py` | Run tracking and monthly stats tables |
| `catalog.py` | STAC items for outputs and API registration |
| `monitoring.py` | JSON logs, step timings, healthcheck, webhooks |

## 11. To do (not built yet)

### Show gains and losses on the map

The monthly run already writes a `change_class` raster (stable, loss, gain, no observation) and a `delta` raster, and
every loss and gain patch is in the patch files. The platform only draws the **alerts**, which are the patches that
pass NEMA's thresholds, and the raster layers one site and month at a time.

- Separate **Loss** and **Gain** layers in the map's Monitoring section, for all patches of a month and not only
  alerts, each with its own colour and legend.
- Choose the month, the sites and a minimum area, as for alerts. Patches below the alert threshold would be drawn
  but never listed in the review queue.
- Likely as vector tiles from the patch files, like the alert tiles, since the sync already reads them. The
  `change_class` raster is the alternative for a quick view.

### Duplicate alerts across months, compounding loss, gains over time

Each month is compared with the **fixed baseline** (the 2020 reference year), so a clearing that stays bare raises
an alert again every month, and each one is a new alert, case and review. Gains are compared with the same
baseline, so regrowth is only visible as "gain against 2020". Needed:

- **Recognise the same place.** Match a patch with an earlier month's patch of the same direction by overlap
  (intersection over union, or the share of the new patch already covered), per site and index.
- **Alert on what is new.** Raise an alert for the part of a patch that was not already lost in an earlier month,
  and keep the carried-over part as a known area, not a new alert.
- **Compounding loss.** Track a chain of patches as one event with a first-seen month, a cumulative area and a
  growth per month, so that a clearing that spreads is one escalating alert instead of many separate ones. The
  severity could follow the cumulative area.
- **Gains over time.** Track regrowth against the last known loss, not only against 2020: how much of a lost
  area is recovering, and from when. A loss that has recovered could close its case.
- **Where it lives.** The chain id and the cumulative figures belong in envwatch's patch files and STAC items,
  next to `alert_type` and `severity`. The platform's alert list, case and dashboard would then show events and
  not single months. Reprocessing a month changes later months' chains, so rebuilding them from the stored results
  (as `recalibrate` does for the alert types) has to be possible.
- **Open questions.** Does a review decision (qualified or dismissed) apply to the whole chain? Does a patch that
  grows after its case was resolved reopen it, or make a new case? Should the baseline be updated after a
  confirmed change, or stay fixed?
