"""Summaries of the JSON lines that the ktest-agent samplers write. The raw records
stay in the run directory. The summaries go to the test."""

import json
import math
from typing import Any, TypeAlias, TypeGuard

Record: TypeAlias = dict[str, Any]


def summarize(sampler: str, data: bytes) -> dict[str, Any]:
    """The summary of the records of a sampler. Each summary has "records" (the number of records) and
    "window" (the first and the last "t", or None if there are no records)."""
    records = _parse(data)
    if sampler == "xtables_lock":
        return _lock(records)
    if sampler == "cni_exec":
        return _exec(records)
    if sampler == "pressure":
        return _pressure(records)
    if sampler == "kube_proxy":
        return _kube_proxy(records)
    if sampler == "procs":
        return _procs(records)
    return {"records": len(records), "window": _window(records)}


def _is_num(v: object) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _num(r: Record, key: str) -> float:
    v = r.get(key)
    return float(v) if _is_num(v) else 0.0


def _str(r: Record, key: str) -> str:
    v = r.get(key)
    return v if isinstance(v, str) else ""


def _parse(data: bytes) -> list[Record]:
    out: list[Record] = []
    for line in data.split(b"\n"):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    out.sort(key=lambda r: _num(r, "t"))
    return out


def _window(records: list[Record]) -> dict[str, Any] | None:
    if not records:
        return None
    return {"from": _num(records[0], "t"), "to": _num(records[-1], "t")}


def _end_hold(
    current: dict[str, Any] | None, at: float, longest: dict[str, Any], longest_seconds: float
) -> tuple[dict[str, Any], float]:
    """End the current hold at `at`. Returns the longest hold and its length: the current hold if it
    is longer, else the old longest hold."""
    if current is None or at - current["start"] <= longest_seconds:
        return longest, longest_seconds
    d = at - current["start"]
    return {"comm": current["comm"], "cmd": current["cmd"], "seconds": round(d, 3), "at": round(current["start"], 3)}, d


def _lock(records: list[Record]) -> dict[str, Any]:
    """A step function: the state of each record stays until the next record."""
    held = waiting = max_waiters = 0.0
    by_comm: dict[str, float] = {}
    waiters_by_comm: dict[str, float] = {}
    current: dict[str, Any] | None = None
    longest: dict[str, Any] = {}
    longest_seconds = 0.0

    for i, r in enumerate(records):
        nxt = _num(records[i + 1], "t") if i + 1 < len(records) else _num(r, "t")
        span = nxt - _num(r, "t")
        waiters = _num(r, "waiters")
        max_waiters = max(max_waiters, waiters)
        if waiters > 0:
            waiting += span
        counts = r.get("waiting")
        if isinstance(counts, dict):
            for comm, n in counts.items():
                if _is_num(n) and n > waiters_by_comm.get(comm, 0.0):
                    waiters_by_comm[comm] = n
        holders = r.get("holders")
        if not isinstance(holders, list) or not holders:
            longest, longest_seconds = _end_hold(current, _num(r, "t"), longest, longest_seconds)
            current = None
            continue
        h: Record = holders[0]
        held += span
        comm = _str(h, "comm")
        by_comm[comm] = by_comm.get(comm, 0.0) + span
        if current is None or current["pid"] != _num(h, "pid"):
            longest, longest_seconds = _end_hold(current, _num(r, "t"), longest, longest_seconds)
            current = {"pid": _num(h, "pid"), "comm": comm, "cmd": _str(h, "cmd"), "start": _num(r, "t")}
    if records:
        longest, longest_seconds = _end_hold(current, _num(records[-1], "t"), longest, longest_seconds)
    return {
        "records": len(records),
        "window": _window(records),
        "held_seconds": round(held, 3),
        "held_by_comm": {k: round(v, 3) for k, v in by_comm.items()},
        "waiting_seconds": round(waiting, 3),
        "max_waiters": max_waiters,
        "max_waiters_by_comm": waiters_by_comm,
        "longest_hold": longest,
    }


def _pct(values: list[float], p: float) -> float:
    """The p-quantile of the sorted values."""
    return round(values[math.ceil(p * len(values)) - 1], 3)


def _stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    values = sorted(values)

    return {
        "count": len(values),
        "total": round(sum(values), 3),
        "p50": _pct(values, 0.5),
        "p90": _pct(values, 0.9),
        "max": round(values[-1], 3),
    }


def _exec(records: list[Record]) -> dict[str, Any]:
    """The traced processes, by program and by CNI command."""
    by_program: dict[str, list[float]] = {}
    by_cni: dict[str, list[float]] = {}
    method = ""
    lost = 0.0
    traced: list[Record] = []
    for r in records:
        m = _str(r, "method")
        if m:
            method = m
            continue
        lost_now = _num(r, "lost_events")
        if lost_now > lost:
            lost = lost_now
            continue
        traced.append(r)
    by_parent: dict[str, int] = {}
    edges: list[tuple[float, int, str]] = []
    for r in traced:
        program = _str(r, "program")
        by_program.setdefault(program, []).append(_num(r, "duration"))
        cmd = _str(r, "cni_command")
        if cmd:
            by_cni.setdefault(program + " " + cmd, []).append(_num(r, "duration"))
        key = program + "<-" + _str(r, "parent")
        by_parent[key] = by_parent.get(key, 0) + 1
        edges += [(_num(r, "start"), 1, program), (_num(r, "end"), -1, program)]
    edges.sort()
    concurrent = max_concurrent = 0
    now: dict[str, int] = {}
    peak: dict[str, int] = {}
    for _, delta, program in edges:
        concurrent += delta
        max_concurrent = max(max_concurrent, concurrent)
        now[program] = now.get(program, 0) + delta
        peak[program] = max(peak.get(program, 0), now[program])
    longest = sorted(traced, key=lambda r: -_num(r, "duration"))[:5]
    return {
        "records": len(records),
        "window": _window(records),
        "method": method,
        "lost_events": lost,
        "processes": len(traced),
        "by_program": {k: _stats(v) for k, v in by_program.items()},
        "by_cni_command": {k: _stats(v) for k, v in by_cni.items()},
        "by_parent": by_parent,  # the process count by "program<-parent", for example "iptables<-portmap"
        "max_concurrent": max_concurrent,
        "max_concurrent_by_program": peak,
        "longest": longest,
    }


def _pressure(records: list[Record]) -> dict[str, Any]:
    maxes: dict[str, float] = {}
    for r in records:
        for k, v in r.items():
            if not _is_num(v) or k in ("t", "ts"):
                continue
            if len(k) > 6 and k.endswith("_total"):
                continue
            if v > maxes.get(k, 0.0):
                maxes[k] = v
    return {"records": len(records), "window": _window(records), "max": maxes}


def _kube_proxy(records: list[Record]) -> dict[str, Any]:
    """The syncs during the window, from the differences of the counters."""
    first: Record | None = None
    last: Record | None = None
    prev: Record | None = None
    max_sync = 0.0
    unreachable = 0
    for r in records:
        if _str(r, "error"):
            unreachable += 1
            continue
        if first is None:
            first = r
        if prev is not None:
            dc = _num(r, "syncs") - _num(prev, "syncs")
            ds = _num(r, "sync_seconds") - _num(prev, "sync_seconds")
            if dc > 0 and ds / dc > max_sync:
                max_sync = ds / dc
        prev = r
        last = r
    out: dict[str, Any] = {"records": len(records), "window": _window(records), "unreachable_samples": unreachable}
    if first is None or last is None:
        return out
    out["first_reachable"] = _num(first, "t")
    out["syncs"] = _num(last, "syncs") - _num(first, "syncs")
    out["sync_seconds"] = round(_num(last, "sync_seconds") - _num(first, "sync_seconds"), 3)
    out["max_mean_sync_seconds"] = round(max_sync, 3)
    out["restore_failures"] = _num(last, "restore_failures") - _num(first, "restore_failures")
    out["last"] = last
    return out


PEAK_EVERY = 5.0  # seconds: the procs summary has the highest counts of each span of this length


def _procs(records: list[Record]) -> dict[str, Any]:
    """The highest process counts by program, for all records and for each PEAK_EVERY seconds. Thus a
    pile-up and its trend show without the raw records. "last" is the count in the last record: the
    processes that stay at the end."""
    maxima: dict[str, dict[str, float]] = {"count": {}, "orphaned": {}, "oldest": {}, "by_parent": {}}
    peaks: dict[int, dict[str, float]] = {}
    first = _num(records[0], "t") if records else 0.0
    for r in records:
        for field, highest in maxima.items():
            values = r.get(field)
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if _is_num(value) and value > highest.get(key, 0):
                    highest[key] = value
        counts = r.get("count")
        if isinstance(counts, dict):
            span = peaks.setdefault(int((_num(r, "t") - first) // PEAK_EVERY), {})
            for key, value in counts.items():
                if _is_num(value) and value > span.get(key, 0):
                    span[key] = value
    last = records[-1].get("count") if records else None
    return {
        "records": len(records),
        "window": _window(records),
        "max_count": maxima["count"],
        "max_orphaned": maxima["orphaned"],
        "oldest": maxima["oldest"],
        "max_by_parent": maxima["by_parent"],
        "last": last if isinstance(last, dict) else {},
        "peaks": [{"t": n * PEAK_EVERY, "count": counts} for n, counts in sorted(peaks.items())],
    }
