"""Summaries of the JSON lines ktest-agent samplers write (internal/observe). Raw series
stay in the run dir; summaries go to the scenario. Numbers are float64 like in Go."""

import json
import math
from typing import Any

type Record = dict[str, Any]


def summarize(sampler: str, data: bytes) -> dict[str, Any]:
    records = _parse(data)
    if sampler == "xtables_lock":
        return _lock(records)
    if sampler == "cni_exec":
        return _exec(records)
    if sampler == "pressure":
        return _pressure(records)
    if sampler == "kube_proxy":
        return _kube_proxy(records)
    return {"records": len(records)}


def _num(r: Record, key: str) -> float:
    v = r.get(key)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return 0.0


def _str(r: Record, key: str) -> str:
    v = r.get(key)
    return v if isinstance(v, str) else ""


def _floats(v: Any) -> Any:
    """encoding/json decodes every number into float64."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, dict):
        return {k: _floats(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_floats(x) for x in v]
    return v


def _parse(data: bytes) -> list[Record]:
    out: list[Record] = []
    for line in data.split(b"\n"):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(_floats(r))
        elif r is None:
            out.append({})  # Go unmarshals `null` into a nil map
    out.sort(key=lambda r: _num(r, "t"))  # stable, like sort.SliceStable
    return out


def _round(f: float) -> float:
    """math.Round(f*1000)/1000: halves away from zero."""
    x = f * 1000
    r = float(math.trunc(x))
    if abs(x - r) >= 0.5:
        r += math.copysign(1.0, x)
    return r / 1000


def _window(records: list[Record]) -> dict[str, Any] | None:
    if not records:
        return None
    return {"from": _num(records[0], "t"), "to": _num(records[-1], "t")}


def _lock(records: list[Record]) -> dict[str, Any]:
    """A step function: each record's state holds until the next record."""
    held = waiting = max_waiters = 0.0
    by_comm: dict[str, float] = {}
    waiters_by_comm: dict[str, float] = {}
    current: dict[str, Any] | None = None
    longest: dict[str, Any] = {}
    longest_seconds = 0.0

    def end_hold(at: float) -> None:
        nonlocal current, longest, longest_seconds
        if current is None:
            return
        d = at - current["start"]
        if d > longest_seconds:
            longest_seconds = d
            longest = {"comm": current["comm"], "cmd": current["cmd"], "seconds": _round(d), "at": _round(current["start"])}
        current = None

    for i, r in enumerate(records):
        nxt = _num(records[i + 1], "t") if i + 1 < len(records) else _num(r, "t")
        span = nxt - _num(r, "t")
        waiters = _num(r, "waiters")
        if waiters > max_waiters:
            max_waiters = waiters
        if waiters > 0:
            waiting += span
        counts = r.get("waiting")
        if isinstance(counts, dict):
            for comm, n in counts.items():
                if isinstance(n, float) and n > waiters_by_comm.get(comm, 0.0):
                    waiters_by_comm[comm] = n
        holders = r.get("holders")
        if not isinstance(holders, list) or not holders:
            end_hold(_num(r, "t"))
            continue
        h: Record = holders[0]
        held += span
        comm = _str(h, "comm")
        by_comm[comm] = by_comm.get(comm, 0.0) + span
        if current is None or current["pid"] != _num(h, "pid"):
            end_hold(_num(r, "t"))
            current = {"pid": _num(h, "pid"), "comm": comm, "cmd": _str(h, "cmd"), "start": _num(r, "t")}
    if records:
        end_hold(_num(records[-1], "t"))
    return {
        "records": len(records),
        "window": _window(records),
        "held_seconds": _round(held),
        "held_by_comm": {k: _round(v) for k, v in by_comm.items()},
        "waiting_seconds": _round(waiting),
        "max_waiters": max_waiters,
        "max_waiters_by_comm": waiters_by_comm,
        "longest_hold": longest,
    }


def _stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    values = sorted(values)

    def pct(p: float) -> float:
        return _round(values[math.ceil(p * len(values)) - 1])

    return {"count": len(values), "total": _round(sum(values)), "p50": pct(0.5), "p90": pct(0.9), "max": _round(values[-1])}


def _exec(records: list[Record]) -> dict[str, Any]:
    """Traced processes by program and by CNI command."""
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
    edges: list[tuple[float, int]] = []
    for r in traced:
        program = _str(r, "program")
        by_program.setdefault(program, []).append(_num(r, "duration"))
        cmd = _str(r, "cni_command")
        if cmd:
            by_cni.setdefault(program + " " + cmd, []).append(_num(r, "duration"))
        edges += [(_num(r, "start"), 1), (_num(r, "end"), -1)]
    edges.sort()
    concurrent = max_concurrent = 0
    for _, delta in edges:
        concurrent += delta
        max_concurrent = max(max_concurrent, concurrent)
    longest = sorted(traced, key=lambda r: -_num(r, "duration"))[:5]
    return {
        "method": method,
        "lost_events": lost,
        "processes": len(traced),
        "by_program": {k: _stats(v) for k, v in by_program.items()},
        "by_cni_command": {k: _stats(v) for k, v in by_cni.items()},
        "max_concurrent": max_concurrent,
        "longest": longest,
    }


def _pressure(records: list[Record]) -> dict[str, Any]:
    maxes: dict[str, float] = {}
    for r in records:
        for k, v in r.items():
            if not isinstance(v, float) or k in ("t", "ts"):
                continue
            if len(k) > 6 and k.endswith("_total"):
                continue
            if v > maxes.get(k, 0.0):
                maxes[k] = v
    return {"records": len(records), "window": _window(records), "max": maxes}


def _kube_proxy(records: list[Record]) -> dict[str, Any]:
    """Syncs during the window, from counter deltas."""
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
    out: dict[str, Any] = {"records": len(records), "unreachable_samples": unreachable}
    if first is None or last is None:
        return out
    out["first_reachable"] = _num(first, "t")
    out["syncs"] = _num(last, "syncs") - _num(first, "syncs")
    out["sync_seconds"] = _round(_num(last, "sync_seconds") - _num(first, "sync_seconds"))
    out["max_mean_sync_seconds"] = _round(max_sync)
    out["restore_failures"] = _num(last, "restore_failures") - _num(first, "restore_failures")
    out["last"] = last
    return out
