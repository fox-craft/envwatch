# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

envwatch is a monthly Sentinel-2 change-detection pipeline for monitored sites (Python ≥ 3.11). `README.md` holds the design rationale, memory/speed measurements, output-serving plan and scheduling.

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"            # extras: [pc] Planetary Computer, [postgres]

pytest -q                          # offline end-to-end tests, about 1.5 min
pytest tests/test_e2e.py::test_inline -s            # one test, in-process (easiest to debug)
pytest tests/test_e2e.py::test_spawned_workers -s   # exercises the spawned-process path

envwatch registry --grid s2_grid.parquet --write    # once: S2 tiles per site
envwatch baseline --season all                      # once per site; slow, network-heavy
envwatch run [--period YYYY-MM] [--site ID ...] [--workers N] [--force] [--inline]
envwatch status [--run RUN_ID]

docker compose -f deploy/docker-compose.yml up -d   # RustFS, pgSTAC, STAC API, TiTiler, browser behind nginx :8081 (run deploy/init-env.sh first)
```

No linter, formatter or type checker is configured.

- Run tests and the CLI from the repo root: `--config`, `--sites`, `work_dir` and `local_root` are relative to the CWD. `--config`/`--sites` go *before* the subcommand. AOI paths are relative to the sites file.
- With `sites_source` set (the Compose stack does), sites come from the GeoParquet register written by `sites-publish` (`envwatch/sites.py`), not `sites.yaml`. Tile codes are checked offline by `envwatch/tiles.py`.
- `config/sites.yaml` points at `config/aoi/*.geojson`, which are not in the repo, and its tile codes are examples. A real `run` or `baseline` needs both supplied.
- `envwatch registry --write` re-dumps `sites.yaml` and drops its comments.

## Architecture

`runner.run_month` does **one** STAC search for all tiles of all sites (`search.py`, cached in `work/stac_cache/`), then calls `pipeline.process_site` per site: select scenes → loop over blocks (read, mask, index, mosaic, classify, write) → COGs → change patches → upload. `baseline.py` is a separate one-off path that produces the 3-band (median, robust_std, count) rasters the monthly run compares against.

Constraints that span modules:

- **Memory is bounded by `block_size`.** No Dask, and no threads across sites. Each site runs in a fresh `spawn`ed process that exits. Only the patch step reads a full site layer. `runner.estimate_site_mem_mb` caps worker count and hard-codes assumptions (e.g. 7 bands), so update it if per-block memory changes.
- **Workers return data; only the parent writes shared state.** `process_site` returns a JSON-serialisable dict (stats rows, STAC items, failed step). The parent writes the DB, STAC JSON and alerts, which keeps SQLite single-writer. Everything passed to a worker must pickle (hence plain dataclasses and item dicts). `process_site` catches its own exceptions; a missing result file means the process crashed.
- **Fixed grid per site** (`geo.site_grid`: UTM, snapped to the resolution). Baselines and monthly layers share pixels, so changing `resolution`, an AOI or the grid logic means rebuilding baselines (`baseline --force`). `BaselineReader` otherwise warps and only logs a warning.
- **Scene order is mosaic priority.** `selection.py` scores AOI clear area from SCL at 60 m (not tile cloud cover), and `pipeline.py` fills each pixel from the first scene that is clear there.
- **All pixel reads go through the loader hook** (`reader.get_loader`, overridable with `ENVWATCH_LOADER="module:function"`). Tests use `tests/fake.py`; keep its signature and band set in step with `reader.load_item`. Spawned workers pick it up via env vars.
- **Reruns skip** any site that already has stats rows for the period, unless `--force`. A missing baseline is not a failure: the index is stored without change detection.

## Changing things

- **New index:** add to `indices.INDICES`. A new band also needs an entry in every `Provider.bands` and in `tests/fake.py`. `viewer/index.html` has its own hard-coded layer list and STAC/tiler URLs.
- **Site types** are config only (`settings.yaml`); `change_indices` should be a subset of `indices`. Unknown config keys raise.
- **New statistic:** add it in `stats.py` *and* as a column in `db.site_monthly_stats`, or `upsert_stats` silently drops it. Tables are only created, never migrated.
- **Output paths** are defined in `layout.py`; STAC asset metadata is split between `pipeline.py` and `catalog.py`.
- **Reflectance scaling** (`providers.reflectance_scale_offset`): baselines and monthly runs must come from the same collection, or the offset difference shows up as false change.

## To do

Planned work (gain and loss layers on the map; de-duplicating alerts across months, compounding loss and gains over time) is described in `README.md` section 11.
