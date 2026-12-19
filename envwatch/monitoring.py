"""Structured JSON logging, step timing/memory tracing, and external pings."""
from __future__ import annotations

import json
import logging
import resource
import sys
import time
import traceback
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_ctx: ContextVar[dict] = ContextVar("envwatch_ctx", default={})
_STD = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, r: logging.LogRecord) -> str:
        d = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(r.created)),
             "level": r.levelname, "logger": r.name, "msg": r.getMessage(), **_ctx.get()}
        d.update({k: v for k, v in r.__dict__.items() if k not in _STD})
        if r.exc_info:
            d["exc"] = self.formatException(r.exc_info)
        return json.dumps(d, default=str)


def setup_logging(log_file: Path | None = None, level: str = "INFO") -> None:
    _ctx.set({})
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    h = logging.StreamHandler(sys.stderr)
    h.setFormatter(JsonFormatter())
    root.addHandler(h)
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, mode="a")
        fh.setFormatter(JsonFormatter())
        root.addHandler(fh)
    for noisy in ("rasterio", "urllib3", "botocore", "boto3", "fiona", "pyogrio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def bind(**kv) -> None:
    _ctx.set({**_ctx.get(), **kv})


def peak_rss_mb() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 1024 / 1024 if sys.platform == "darwin" else r / 1024   # bytes on macOS, KB on Linux


def current_rss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_info().rss / 1024 / 1024
    except Exception:
        return float("nan")


class StepTracker:
    """Records which step a site is in, so failures say *where* they happened."""

    def __init__(self, logger: logging.Logger):
        self.log = logger
        self.current = None
        self.timings: dict[str, float] = {}

    @contextmanager
    def step(self, name: str):
        self.current = name
        t0 = time.perf_counter()
        self.log.debug("step start", extra={"step": name})
        try:
            yield
        finally:
            dt = time.perf_counter() - t0
            self.timings[name] = round(self.timings.get(name, 0) + dt, 3)
            self.log.info("step done", extra={"step": name, "seconds": round(dt, 2),
                                              "rss_mb": round(current_rss_mb(), 1)})


def format_exc() -> str:
    return traceback.format_exc(limit=12)


def ping(url: str | None, suffix: str = "", body: str = "") -> None:
    """healthchecks.io-style: <url>/start, <url>, <url>/fail. Never raises."""
    if not url:
        return
    try:
        req = urllib.request.Request(url.rstrip("/") + suffix, data=body.encode()[:10000] or None)
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:  # monitoring must never break the pipeline
        logging.getLogger("envwatch.monitoring").warning("ping failed", extra={"err": str(e)})


def post_json(url: str | None, payload: dict) -> None:
    if not url:
        return
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        logging.getLogger("envwatch.monitoring").warning("webhook failed", extra={"err": str(e)})
