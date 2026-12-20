"""Summaries of the JSON lines that the ktest-agent samplers write. The raw records
stay in the run directory. The summaries go to the test: summarize() makes the summary dict of a
sampler, and one class for each sampler (LockSummary and the others) gives its typed fields."""

import json
import math
from dataclasses import dataclass, field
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
        for kind, highest in maxima.items():
            values = r.get(kind)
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


# The typed summaries. Each class reads the summary dict of its sampler (summarize). The dict stays in
# .raw. Missing data (no records, or no file) gives records=0, window=None, zero numbers and empty
# dicts and lists. The kube_proxy fields that need a record with metrics are None then.


def _int(r: Record, key: str) -> int:
    return int(_num(r, key))


def _dict(r: Record, key: str) -> dict[str, Any]:
    v = r.get(key)
    return v if isinstance(v, dict) else {}


def _list(r: Record, key: str) -> list[Any]:
    v = r.get(key)
    return v if isinstance(v, list) else []


def _floats(r: Record, key: str) -> dict[str, float]:
    return {str(k): float(v) for k, v in _dict(r, key).items() if _is_num(v)}


def _ints(r: Record, key: str) -> dict[str, int]:
    return {str(k): int(v) for k, v in _dict(r, key).items() if _is_num(v)}


@dataclass(frozen=True)
class Window:
    """The time of the first and the last record, in seconds since the boot."""

    start: float
    end: float


def _window_of(raw: Record) -> Window | None:
    w = raw.get("window")
    if not isinstance(w, dict):
        return None
    return Window(_num(w, "from"), _num(w, "to"))


@dataclass(frozen=True)
class LockHold:
    """One hold of the iptables lock."""

    comm: str  # the comm of the holder
    cmd: str  # the command line of the holder
    seconds: float
    at: float  # the start of the hold, in seconds since the boot


@dataclass(frozen=True)
class LockSummary:
    """The summary of the xtables_lock sampler."""

    records: int
    window: Window | None
    held_seconds: float  # the time that a process held the lock
    held_by_comm: dict[str, float]  # the hold time by the comm of the holder
    waiting_seconds: float  # the time that one or more processes waited for the lock
    max_waiters: int  # the highest number of waiters
    max_waiters_by_comm: dict[str, int]  # the highest number of waiters by comm
    longest_hold: LockHold | None  # None if no process held the lock
    raw: dict[str, Any] = field(compare=False, repr=False)  # the summary dict

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "LockSummary":
        """The LockSummary of a summary dict. A missing field gets its empty value."""
        hold = _dict(raw, "longest_hold")
        return cls(
            records=_int(raw, "records"),
            window=_window_of(raw),
            held_seconds=_num(raw, "held_seconds"),
            held_by_comm=_floats(raw, "held_by_comm"),
            waiting_seconds=_num(raw, "waiting_seconds"),
            max_waiters=_int(raw, "max_waiters"),
            max_waiters_by_comm=_ints(raw, "max_waiters_by_comm"),
            longest_hold=(
                LockHold(_str(hold, "comm"), _str(hold, "cmd"), _num(hold, "seconds"), _num(hold, "at"))
                if hold
                else None
            ),
            raw=raw,
        )


@dataclass(frozen=True)
class ProgramStats:
    """The durations of the traced processes of one program, in seconds. All are 0 if count is 0."""

    count: int
    total: float
    p50: float
    p90: float
    max: float


def _stats_of(raw: Record, key: str) -> dict[str, ProgramStats]:
    out: dict[str, ProgramStats] = {}
    for name, value in _dict(raw, key).items():
        s = value if isinstance(value, dict) else {}
        out[str(name)] = ProgramStats(
            _int(s, "count"), _num(s, "total"), _num(s, "p50"), _num(s, "p90"), _num(s, "max")
        )
    return out


@dataclass(frozen=True)
class Process:
    """One traced process of the cni_exec sampler."""

    program: str  # the base name of the program
    args: str  # the arguments
    parent: str  # the comm of the parent
    cni_command: str  # CNI_COMMAND of a CNI plugin, for example "ADD"; "" for other programs
    start: float  # in seconds since the boot
    end: float
    duration: float
    raw: dict[str, Any] = field(compare=False, repr=False)  # the record


@dataclass(frozen=True)
class CniExecSummary:
    """The summary of the cni_exec sampler."""

    records: int
    window: Window | None
    method: str  # "proc_connector" or "poll" (the /proc scan)
    lost_events: int  # the number of receive overflows of the proc connector
    processes: int  # the number of traced processes
    by_program: dict[str, ProgramStats]  # the durations by program
    by_cni_command: dict[str, ProgramStats]  # the durations by "program CNI_COMMAND", for example "portmap ADD"
    by_parent: dict[str, int]  # the process count by "program<-parent", for example "iptables<-portmap"
    max_concurrent: int  # the highest number of traced processes at the same time
    max_concurrent_by_program: dict[str, int]  # the same number by program
    longest: list[Process]  # the five longest processes
    raw: dict[str, Any] = field(compare=False, repr=False)  # the summary dict

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "CniExecSummary":
        """The CniExecSummary of a summary dict. A missing field gets its empty value."""
        longest = [r for r in _list(raw, "longest") if isinstance(r, dict)]
        return cls(
            records=_int(raw, "records"),
            window=_window_of(raw),
            method=_str(raw, "method"),
            lost_events=_int(raw, "lost_events"),
            processes=_int(raw, "processes"),
            by_program=_stats_of(raw, "by_program"),
            by_cni_command=_stats_of(raw, "by_cni_command"),
            by_parent=_ints(raw, "by_parent"),
            max_concurrent=_int(raw, "max_concurrent"),
            max_concurrent_by_program=_ints(raw, "max_concurrent_by_program"),
            longest=[
                Process(
                    _str(r, "program"),
                    _str(r, "args"),
                    _str(r, "parent"),
                    _str(r, "cni_command"),
                    _num(r, "start"),
                    _num(r, "end"),
                    _num(r, "duration"),
                    r,
                )
                for r in longest
            ],
            raw=raw,
        )


@dataclass(frozen=True)
class Peak:
    """The highest process counts by program in one span of PEAK_EVERY seconds."""

    t: float  # the start of the span, in seconds after the first record
    count: dict[str, int]


@dataclass(frozen=True)
class ProcsSummary:
    """The summary of the procs sampler."""

    records: int
    window: Window | None
    max_count: dict[str, int]  # the highest process count by program
    max_orphaned: dict[str, int]  # the highest count of processes whose parent is PID 1, by program
    oldest: dict[str, float]  # the highest age of a process by program, in seconds
    max_by_parent: dict[str, int]  # the highest process count by "program<-parent"
    last: dict[str, int]  # the process count by program in the last record
    peaks: list[Peak]
    raw: dict[str, Any] = field(compare=False, repr=False)  # the summary dict

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "ProcsSummary":
        """The ProcsSummary of a summary dict. A missing field gets its empty value."""
        peaks = [p for p in _list(raw, "peaks") if isinstance(p, dict)]
        return cls(
            records=_int(raw, "records"),
            window=_window_of(raw),
            max_count=_ints(raw, "max_count"),
            max_orphaned=_ints(raw, "max_orphaned"),
            oldest=_floats(raw, "oldest"),
            max_by_parent=_ints(raw, "max_by_parent"),
            last=_ints(raw, "last"),
            peaks=[Peak(_num(p, "t"), _ints(p, "count")) for p in peaks],
            raw=raw,
        )


@dataclass(frozen=True)
class PressureSummary:
    """The summary of the pressure sampler."""

    records: int
    window: Window | None
    max: dict[str, float]  # the highest value of each PSI avg10 field (for example cpu_some_avg10) and of load1
    raw: dict[str, Any] = field(compare=False, repr=False)  # the summary dict

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "PressureSummary":
        """The PressureSummary of a summary dict. A missing field gets its empty value."""
        return cls(records=_int(raw, "records"), window=_window_of(raw), max=_floats(raw, "max"), raw=raw)


@dataclass(frozen=True)
class KubeProxySummary:
    """The summary of the kube_proxy sampler. The fields that are None need a record with metrics."""

    records: int
    window: Window | None
    unreachable_samples: int  # the records with no metrics
    first_reachable: float | None  # the time of the first record with metrics, in seconds since the boot
    syncs: int | None  # the number of syncs of the proxy rules
    sync_seconds: float | None  # the total time of these syncs
    max_mean_sync_seconds: float | None  # the highest mean sync time between two records
    restore_failures: int | None  # the number of failed iptables-restore calls
    last: dict[str, float]  # the metrics of the last record with metrics; {} if there is none
    raw: dict[str, Any] = field(compare=False, repr=False)  # the summary dict

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "KubeProxySummary":
        """The KubeProxySummary of a summary dict. A missing field gets its empty value."""
        reached = "first_reachable" in raw
        return cls(
            records=_int(raw, "records"),
            window=_window_of(raw),
            unreachable_samples=_int(raw, "unreachable_samples"),
            first_reachable=_num(raw, "first_reachable") if reached else None,
            syncs=_int(raw, "syncs") if reached else None,
            sync_seconds=_num(raw, "sync_seconds") if reached else None,
            max_mean_sync_seconds=_num(raw, "max_mean_sync_seconds") if reached else None,
            restore_failures=_int(raw, "restore_failures") if reached else None,
            last=_floats(raw, "last"),
            raw=raw,
        )


@dataclass(frozen=True)
class Summaries:
    """The summary of each sampler for one boot. A sampler with no data has an empty summary."""

    xtables_lock: LockSummary
    cni_exec: CniExecSummary
    procs: ProcsSummary
    pressure: PressureSummary
    kube_proxy: KubeProxySummary
    raw: dict[str, dict[str, Any]] = field(compare=False, repr=False)  # the summary dict of each sampler

    @classmethod
    def from_raw(cls, raw: dict[str, dict[str, Any]]) -> "Summaries":
        """The Summaries of the summary dicts by sampler name. A missing sampler gets an empty summary."""
        return cls(
            xtables_lock=LockSummary.from_raw(raw.get("xtables_lock") or {}),
            cni_exec=CniExecSummary.from_raw(raw.get("cni_exec") or {}),
            procs=ProcsSummary.from_raw(raw.get("procs") or {}),
            pressure=PressureSummary.from_raw(raw.get("pressure") or {}),
            kube_proxy=KubeProxySummary.from_raw(raw.get("kube_proxy") or {}),
            raw=raw,
        )
