"""Run tracking + monthly statistics. SQLite on the laptop, PostgreSQL on the
server (same code; set db_url). Only the parent process writes, so SQLite never
sees concurrent writers."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import (JSON, Column, DateTime, Float, Integer, MetaData, String, Table, Text,
                        create_engine, delete, insert, select, update)

md = MetaData()

pipeline_runs = Table(
    "pipeline_runs", md,
    Column("run_id", String, primary_key=True),
    Column("kind", String),                  # monthly | baseline
    Column("period", String),                # YYYY-MM
    Column("status", String),                # running | ok | partial | failed
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("n_sites", Integer), Column("n_ok", Integer), Column("n_failed", Integer),
    Column("host", String), Column("config", JSON),
)

site_runs = Table(
    "site_runs", md,
    Column("run_id", String, primary_key=True),
    Column("site_id", String, primary_key=True),
    Column("status", String),                # ok | no_scenes | no_baseline | failed | crashed | timeout | skipped
    Column("failed_step", String), Column("error", Text),
    Column("seconds", Float), Column("peak_rss_mb", Float),
    Column("timings", JSON), Column("scenes", JSON), Column("outputs", JSON),
    Column("finished_at", DateTime(timezone=True)),
)

site_monthly_stats = Table(
    "site_monthly_stats", md,
    Column("site_id", String, primary_key=True),
    Column("period", String, primary_key=True),      # YYYY-MM
    Column("index_name", String, primary_key=True),
    Column("season", String),
    Column("scene_dates", JSON), Column("scene_ids", JSON),
    Column("aoi_area_ha", Float), Column("valid_pct", Float),
    Column("mean", Float), Column("std", Float), Column("p10", Float), Column("p50", Float), Column("p90", Float),
    Column("baseline_mean", Float), Column("delta_mean", Float),
    Column("loss_ha", Float), Column("gain_ha", Float), Column("loss_pct_of_observed", Float),
    Column("no_obs_ha", Float), Column("n_loss_patches", Integer), Column("largest_loss_patch_ha", Float),
    Column("cog_href", String), Column("run_id", String),
    Column("updated_at", DateTime(timezone=True)),
)

STAT_COLS = {c.name for c in site_monthly_stats.columns}


def now():
    return datetime.now(timezone.utc)


class DB:
    def __init__(self, url: str):
        self.engine = create_engine(url, future=True)
        md.create_all(self.engine)

    def start_run(self, run_id, kind, period, n_sites, host, config):
        with self.engine.begin() as c:
            c.execute(insert(pipeline_runs).values(run_id=run_id, kind=kind, period=period, status="running",
                                                   started_at=now(), n_sites=n_sites, host=host,
                                                   config=json.loads(json.dumps(config, default=str))))

    def finish_run(self, run_id, n_ok, n_failed):
        status = "ok" if n_failed == 0 else ("failed" if n_ok == 0 else "partial")
        with self.engine.begin() as c:
            c.execute(update(pipeline_runs).where(pipeline_runs.c.run_id == run_id)
                      .values(status=status, finished_at=now(), n_ok=n_ok, n_failed=n_failed))
        return status

    def record_site(self, run_id: str, r: dict):
        with self.engine.begin() as c:
            c.execute(delete(site_runs).where((site_runs.c.run_id == run_id) & (site_runs.c.site_id == r["site_id"])))
            c.execute(insert(site_runs).values(
                run_id=run_id, site_id=r["site_id"], status=r["status"], failed_step=r.get("failed_step"),
                error=r.get("error"), seconds=r.get("seconds"), peak_rss_mb=r.get("peak_rss_mb"),
                timings=r.get("timings"), scenes=r.get("scenes"), outputs=r.get("outputs"), finished_at=now()))

    def upsert_stats(self, rows: list[dict]):
        with self.engine.begin() as c:
            for row in rows:
                row = {k: v for k, v in row.items() if k in STAT_COLS}
                row["updated_at"] = now()
                t = site_monthly_stats.c
                c.execute(delete(site_monthly_stats).where(
                    (t.site_id == row["site_id"]) & (t.period == row["period"]) & (t.index_name == row["index_name"])))
                c.execute(insert(site_monthly_stats).values(**row))

    def stats_rows(self, site_ids: list[str], periods: list[str] | None = None) -> list[dict]:
        t = site_monthly_stats.c
        q = select(site_monthly_stats).where(t.site_id.in_(site_ids))
        if periods:
            q = q.where(t.period.in_(periods))
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def done(self, site_id: str, period: str) -> bool:
        with self.engine.connect() as c:
            q = select(site_monthly_stats.c.site_id).where(
                (site_monthly_stats.c.site_id == site_id) & (site_monthly_stats.c.period == period))
            return c.execute(q).first() is not None

    def recent_runs(self, limit=10):
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(
                select(pipeline_runs).order_by(pipeline_runs.c.started_at.desc()).limit(limit))]

    def site_runs_for(self, run_id):
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(select(site_runs).where(site_runs.c.run_id == run_id))]
