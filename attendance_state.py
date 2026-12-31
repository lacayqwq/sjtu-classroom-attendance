#!/usr/bin/env python3
"""Concurrent, ordered operation journal and service status for attendance."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATUS_RANK = {
    "accepted": 0,
    "rejected": 10,
    "no_new": 10,
    "query_failed": 10,
    "timeout": 10,
    "queue_full": 10,
    "confirmed_new": 20,
    "already_recorded": 20,
}


def now_iso():
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="milliseconds")


def status_path():
    return Path(os.environ.get("ATTENDANCE_STATUS_FILE", str(ROOT / "status.json")))


def operation_path():
    return Path(os.environ.get("ATTENDANCE_OPERATIONS_FILE", str(ROOT / "operations.jsonl")))


@contextmanager
def status_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_status(path):
    data = {"eventSeq": 0, "service": {}, "operations": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except (OSError, ValueError):
            pass
    service = data.get("service")
    if not isinstance(service, dict):
        service = {}
    # Migrate the original flat daemon status without discarding unknown fields.
    for key in list(data):
        if key not in {"eventSeq", "service", "operations"}:
            service.setdefault(key, data.pop(key))
    data["service"] = service
    operations = data.get("operations")
    data["operations"] = operations if isinstance(operations, list) else []
    try:
        data["eventSeq"] = int(data.get("eventSeq", 0))
    except (TypeError, ValueError):
        data["eventSeq"] = 0
    return data


def write_status(path, data):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def merge_operation(existing, event):
    """Merge late events without allowing a waiting state to replace a final one."""
    if not existing:
        return copy.deepcopy(event)
    old_rank = STATUS_RANK.get(existing.get("status"), 0)
    new_rank = STATUS_RANK.get(event.get("status"), 0)
    if new_rank < old_rank:
        return {**copy.deepcopy(event), **copy.deepcopy(existing)}
    return {**copy.deepcopy(existing), **copy.deepcopy(event)}


def record_operation(event):
    """Append one immutable event and update its current status under the same lock."""
    path = status_path()
    journal = operation_path()
    event = copy.deepcopy(event)
    event.setdefault("statusUpdatedAt", now_iso())
    started = time.monotonic()
    with status_lock(path):
        journal.parent.mkdir(parents=True, exist_ok=True)
        with journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        log_ms = round((time.monotonic() - started) * 1000, 1)
        status_event = copy.deepcopy(event)
        status_event.setdefault("metrics", {})["logWriteMs"] = log_ms
        data = read_status(path)
        operation_id = status_event.get("operationId")
        operations = data["operations"]
        for index, existing in enumerate(operations):
            if existing.get("operationId") == operation_id:
                operations[index] = merge_operation(existing, status_event)
                break
        else:
            operations.append(status_event)
        data["operations"] = operations[-50:]
        data["eventSeq"] += 1
        write_status(path, data)
    return log_ms


def update_service(**updates):
    """Update daemon health independently from all attendance operations."""
    path = status_path()
    with status_lock(path):
        data = read_status(path)
        data["service"].update(copy.deepcopy(updates))
        data["eventSeq"] += 1
        write_status(path, data)
