from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any


def read_local_system_metrics() -> dict[str, Any]:
    """Read local CPU and memory metrics without external or cloud services."""
    cpu_count = os.cpu_count() or 1
    cpu_percent: float | None = None
    mem_total_mb: float | None = None
    mem_avail_mb: float | None = None
    mem_used_percent: float | None = None

    try:
        load_1m = os.getloadavg()[0]
        cpu_percent = round(min(100.0, (load_1m / max(1, cpu_count)) * 100.0), 2)
    except (OSError, AttributeError):
        cpu_percent = None

    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            vals: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                parts = line.split(":")
                if len(parts) == 2:
                    num = parts[1].strip().split()[0]
                    if num.isdigit():
                        vals[parts[0].strip()] = int(num)
            if "MemTotal" in vals:
                total_kb = vals["MemTotal"]
                avail_kb = vals.get("MemAvailable", vals.get("MemFree", 0))
                mem_total_mb = round(total_kb / 1024.0, 2)
                mem_avail_mb = round(avail_kb / 1024.0, 2)
                if total_kb > 0:
                    mem_used_percent = round(((total_kb - avail_kb) / total_kb) * 100.0, 2)
        except Exception:
            pass

    return {
        "cpu_count": cpu_count,
        "cpu_utilization_percent": cpu_percent,
        "memory_total_mb": mem_total_mb,
        "memory_available_mb": mem_avail_mb,
        "memory_utilization_percent": mem_used_percent,
        "metrics_available": cpu_percent is not None or mem_used_percent is not None,
    }


def collect_workload_metrics(con: sqlite3.Connection) -> dict[str, Any]:
    """Collect active execution, worker, queue depth, and recent completion latency metrics from SQLite."""
    active_executions = con.execute(
        "SELECT COUNT(*) FROM project_executions WHERE status IN ('initializing','running','waiting_for_prompt','waiting_for_agent','waiting_for_submission','waiting_for_review','waiting_for_correction')"
    ).fetchone()[0]
    active_workers = con.execute(
        "SELECT COUNT(*) FROM modules WHERE status IN ('executing','revising')"
    ).fetchone()[0]
    pending_bridge = con.execute(
        "SELECT COUNT(*) FROM bridge_queue WHERE status IN ('pending','delivered')"
    ).fetchone()[0]
    lat_row = con.execute(
        "SELECT AVG(completed_at - started_at) FROM execution_attempts WHERE completed_at IS NOT NULL AND started_at IS NOT NULL"
    ).fetchone()
    avg_latency = round(float(lat_row[0]), 3) if lat_row and lat_row[0] is not None else 0.0

    return {
        "active_project_executions": active_executions,
        "active_workers": active_workers,
        "pending_bridge_requests": pending_bridge,
        "queue_depth": pending_bridge,
        "recent_task_latency_seconds": avg_latency,
    }


def evaluate_resources(
    con: sqlite3.Connection,
    config: dict[str, Any],
    *,
    system_metrics_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate system and queue capacity to decide throttling and workload cap."""
    sys_m = system_metrics_override if system_metrics_override is not None else read_local_system_metrics()
    work_m = collect_workload_metrics(con)

    max_proj = int(config.get("max_concurrent_projects", 2))
    cpu_thresh = float(config.get("cpu_threshold_percent", 90.0))
    mem_thresh = float(config.get("memory_threshold_percent", 90.0))
    min_avail_mb = float(config.get("min_available_memory_mb", 256.0))
    max_q_depth = int(config.get("max_queue_depth", 20))

    reasons: list[str] = []
    cpu_val = sys_m.get("cpu_utilization_percent")
    mem_val = sys_m.get("memory_utilization_percent")
    avail_mb = sys_m.get("memory_available_mb")

    if cpu_val is not None and cpu_val >= cpu_thresh:
        reasons.append(f"CPU utilization {cpu_val}% >= threshold {cpu_thresh}%")
    if mem_val is not None and mem_val >= mem_thresh:
        reasons.append(f"Memory utilization {mem_val}% >= threshold {mem_thresh}%")
    if avail_mb is not None and avail_mb <= min_avail_mb:
        reasons.append(f"Available memory {avail_mb}MB <= minimum {min_avail_mb}MB")
    if work_m["queue_depth"] >= max_q_depth:
        reasons.append(f"Bridge queue depth {work_m['queue_depth']} >= max_queue_depth {max_q_depth}")

    throttled = len(reasons) > 0
    # Gradual workload reduction under pressure without terminating running projects.
    recommended_cap = max(1, max_proj // 2) if throttled else max_proj

    return {
        "timestamp": time.time(),
        "throttled": throttled,
        "throttle_reasons": reasons,
        "recommended_max_projects": recommended_cap,
        "system": sys_m,
        "workload": work_m,
    }
