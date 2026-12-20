"""Typed configuration loaded from YAML. Everything is a plain dataclass so it
pickles cleanly into worker processes."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml


def _build(cls, data: dict | None):
    data = data or {}
    names = {f.name for f in fields(cls)}
    unknown = set(data) - names
    if unknown:
        raise ValueError(f"Unknown keys for {cls.__name__}: {sorted(unknown)}")
    return cls(**data)


@dataclass
class RunCfg:
    window_days: int = 7                 # primary window: last N days of the month
    fallback_window_days: list[int] = field(default_factory=lambda: [14, 31])
    max_scene_cloud: float = 70.0        # pre-filter on eo:cloud_cover (whole tile)
    candidates_per_tile: int = 3         # top-K per tile that get an AOI-level SCL check
    min_aoi_clear_fraction: float = 0.6  # below this, widen the window
    gap_fill_extra_items: int = 2        # extra scenes allowed to fill cloud holes
    gap_fill_window_days: int = 31       # how far back gap-fill scenes may come from (0 = off)
    recency_weight: float = 0.2          # 0 = only clear area matters, 1 = only recency
    selection_resolution: int = 60       # metres; SCL read at coarse res for scoring
    resolution: int = 10                 # output pixel size (m)
    block_size: int = 2048               # processing window (px); bounds memory per site
    read_threads: int = 8                # concurrent COG range reads per process
    workers: int = 1                     # sites processed concurrently (processes)
    memory_budget_gb: float = 6.0        # workers are capped to fit this
    isolate_sites: bool = True           # each site runs in a fresh process (memory returned to OS)
    site_timeout_s: int = 900
    cloud_dilate_px: int = 2
    valid_scl: list[int] = field(default_factory=lambda: [4, 5, 6, 11])


@dataclass
class BaselineCfg:
    years: list[int] = field(default_factory=lambda: [2021, 2022, 2023, 2024, 2025])
    max_scene_cloud: float = 40.0
    max_dates_per_year: int = 8          # clearest acquisition dates kept per season-year
    block_size: int = 1024               # smaller: the stack is (n_dates x block x block)


@dataclass
class ChangeRule:
    abs_threshold: float = 0.10   # |current - baseline median| must exceed this...
    z_threshold: float = 2.0      # ...AND be this many robust std-devs from baseline
    min_std: float = 0.02         # floor on baseline spread to avoid divide-by-tiny
    mmu_pixels: int = 50          # minimum mapping unit (50 px @10 m = 0.5 ha)


@dataclass
class AlertType:
    """One NEMA trigger: which patches it judges, by what number, and the value at which each severity starts."""
    site_types: list[str]
    indices: list[str]
    severity: dict[str, float]                 # low, medium, high, critical
    measure: str = "area_ha"                   # area_ha | site_percent | decline_percent
    directions: list[str] = field(default_factory=lambda: ["loss"])
    periods: int = 1                           # 2: only where last month already showed it
    min_area_ha: float | None = None           # smallest patch for the percentage measures

    def __post_init__(self):
        if self.measure not in ("area_ha", "site_percent", "decline_percent"):
            raise ValueError(f"Unknown measure: {self.measure}")
        if set(self.severity) != {"low", "medium", "high", "critical"}:
            raise ValueError("severity needs low, medium, high and critical")


@dataclass
class SiteType:
    indices: list[str]            # written as COGs every month
    change_indices: list[str]     # compared against baselines


@dataclass
class StorageCfg:
    backend: str = "local"        # local | s3
    local_root: str = "./data"
    bucket: str = "envwatch"
    prefix: str = ""
    endpoint_url: str | None = None   # e.g. http://localhost:9000 for MinIO
    region: str = "us-east-1"


@dataclass
class Site:
    id: str
    name: str
    type: str
    aoi: str                       # path to GeoJSON / GeoParquet (EPSG:4326)
    tiles: list[str]               # MGRS codes, e.g. ["36NYF"]
    seasons: dict[str, list[int]] | None = None   # optional per-site override
    ref: int | None = None         # numeric id of the site in an external register (published as envwatch:site_ref)


@dataclass
class Settings:
    provider: str = "earth-search"
    db_url: str = "sqlite:///envwatch.db"
    work_dir: str = "./work"
    storage: StorageCfg = field(default_factory=StorageCfg)
    run: RunCfg = field(default_factory=RunCfg)
    baseline: BaselineCfg = field(default_factory=BaselineCfg)
    site_types: dict[str, SiteType] = field(default_factory=dict)
    change_rules: dict[str, ChangeRule] = field(default_factory=dict)
    alert_types: dict[str, AlertType] = field(default_factory=dict)
    seasons: dict[str, list[int]] = field(
        default_factory=lambda: {"dry": [1, 2, 6, 7, 8, 9], "wet": [3, 4, 5, 10, 11, 12]}
    )
    sites_source: str | None = None      # GeoParquet site register (s3://bucket/key); unset: read sites.yaml
    stac_api_url: str | None = None      # local stac-fastapi (transactions) to register outputs
    healthcheck_url: str | None = None   # dead-man's switch ping (e.g. healthchecks.io)
    alert_webhook: str | None = None     # Slack/Teams-style webhook for change alerts
    alert_min_loss_ha: float = 1.0

    @classmethod
    def load(cls, path: str | Path) -> "Settings":
        raw: dict[str, Any] = yaml.safe_load(Path(path).read_text()) or {}
        s = cls(**{k: v for k, v in raw.items()
                   if k not in {"storage", "run", "baseline", "site_types", "change_rules", "alert_types"}})
        s.storage = _build(StorageCfg, raw.get("storage"))
        s.run = _build(RunCfg, raw.get("run"))
        s.baseline = _build(BaselineCfg, raw.get("baseline"))
        s.site_types = {k: _build(SiteType, v) for k, v in (raw.get("site_types") or {}).items()}
        s.alert_types = {k: _build(AlertType, v) for k, v in (raw.get("alert_types") or {}).items()}
        s.change_rules = {k: _build(ChangeRule, v) for k, v in (raw.get("change_rules") or {}).items()}
        s.apply_env()
        return s

    def apply_env(self) -> None:
        """Deployment addresses and secrets come from the environment, so one settings.yaml serves
        the laptop, the containers and production. Unset or empty variables change nothing."""
        for var, target, attr in (
            ("ENVWATCH_DB_URL", self, "db_url"),
            ("ENVWATCH_WORK_DIR", self, "work_dir"),
            ("ENVWATCH_PROVIDER", self, "provider"),
            ("ENVWATCH_SITES_SOURCE", self, "sites_source"),
            ("ENVWATCH_STAC_API_URL", self, "stac_api_url"),
            ("ENVWATCH_ALERT_WEBHOOK", self, "alert_webhook"),
            ("ENVWATCH_HEALTHCHECK_URL", self, "healthcheck_url"),
            ("ENVWATCH_STORAGE_BACKEND", self.storage, "backend"),
            ("ENVWATCH_S3_ENDPOINT", self.storage, "endpoint_url"),
            ("ENVWATCH_S3_BUCKET", self.storage, "bucket"),
        ):
            if os.environ.get(var):
                setattr(target, attr, os.environ[var])

    def season_for(self, site: Site, month: int) -> str:
        cal = site.seasons or self.seasons
        for name, months in cal.items():
            if month in months:
                return name
        raise ValueError(f"Month {month} not in any season for site {site.id}")

    def rule(self, index: str) -> ChangeRule:
        return self.change_rules.get(index, ChangeRule())


def load_sites(path: str | Path) -> list[Site]:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    base = Path(path).parent
    sites = []
    for d in raw.get("sites", []):
        site = _build(Site, d)
        aoi = Path(site.aoi)
        site.aoi = str(aoi if aoi.is_absolute() else (base / aoi).resolve())
        site.tiles = [t.upper().removeprefix("MGRS-") for t in site.tiles]
        sites.append(site)
    ids = [s.id for s in sites]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate site ids in registry")
    return sites
