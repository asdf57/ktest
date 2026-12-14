"""The checks, metrics and timeline of one run. At the end, this module writes verdicts.json,
metrics.json and junit.xml."""

import datetime
import json
import os
import threading
import xml.sax.saxutils
from collections.abc import Callable
from typing import Any, TypeAlias

PASSED = "passed"
FAILED = "failed"
ERROR = "error"  # the test did not start
STOPPED = "stopped"  # the test stopped before its end: its cleanup may not have run
EXIT_CODES = {PASSED: 0, FAILED: 1, ERROR: 2, STOPPED: 3}

Record: TypeAlias = dict[str, Any]


def timestamp(fraction: bool = True) -> str:
    """The current time as an RFC 3339 UTC time: 2026-12-07T10:00:00.123456Z (fraction=False: whole seconds)."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ" if fraction else "%Y-%m-%dT%H:%M:%SZ")


def write_json(path: str, v: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(v, indent=2) + "\n")


def first_line(s: str) -> str:
    i = s.find("\n")
    return s if i < 0 else s[:i] + " ..."


def compute_status(checks: list[Record], errors: list[str], started: bool, completed: bool) -> str:
    """The status of a run: error if the test did not start, stopped if it did not reach its end,
    failed if a check failed or an error occurred, else passed."""
    if not started:
        return ERROR
    if not completed:
        return STOPPED
    if errors or any(c.get("verdict") == "fail" for c in checks):
        return FAILED
    return PASSED


class Results:
    def __init__(self, directory: str) -> None:
        self.dir = directory
        self._lock = threading.Lock()
        self.checks: list[Record] = []
        self.metrics: list[Record] = []
        self.errors: list[str] = []
        self._timeline = open(os.path.join(directory, "timeline.jsonl"), "a", encoding="utf-8")  # noqa: SIM115 - closed in finish

    def event(self, source: str, name: str, node: str = "", attrs: dict[str, Any] | None = None) -> None:
        """Add an event to the timeline."""
        line: Record = {"ts": timestamp(), "source": source, "name": name}
        if node:
            line["node"] = node
        if attrs:
            line["attrs"] = attrs
        with self._lock:
            if self._timeline.closed:
                return
            try:
                text = json.dumps(line)
            except (TypeError, ValueError):
                return
            self._timeline.write(text + "\n")
            self._timeline.flush()

    def metric(self, name: str, value: float, unit: str, node: str) -> None:
        m: Record = {"name": name, "value": value, "ts": timestamp()}
        if unit:
            m["unit"] = unit
        if node:
            m["node"] = node
        with self._lock:
            self.metrics.append(m)
        self.event("metric", name, node, {"value": value, "unit": unit})

    def check(self, name: str, ok: bool, severity: str, node: str, evidence: Any, compared: Any = None) -> str:
        verdict = "pass"
        if not ok:
            verdict = "warn" if severity == "warn" else "fail"
        c: Record = {"name": name, "verdict": verdict, "severity": severity, "ts": timestamp()}
        if node:
            c["node"] = node
        if evidence is not None:
            c["evidence"] = evidence
        if compared:
            c["compared"] = compared
        with self._lock:
            self.checks.append(c)
        self.event("check", name, node, {"verdict": verdict})
        return verdict

    def error(self, msg: str) -> None:
        with self._lock:
            self.errors.append(msg)

    def close(self) -> None:
        with self._lock:
            self._timeline.close()

    def finish(self, scenario: str, started_at: str, started: bool, completed: bool) -> Record:
        """Compute the status. Write verdicts.json, metrics.json and junit.xml (started_at: an RFC 3339
        time; started: the test body started; completed: the test body reached its end)."""
        with self._lock:
            v: Record = {
                "status": compute_status(self.checks, self.errors, started, completed),
                "checks": list(self.checks),
            }
            if self.errors:
                v["errors"] = list(self.errors)
            v["completed"] = completed
            v["started_at"] = started_at
            v["finished_at"] = timestamp(fraction=False)
            self._timeline.close()
            write_json(os.path.join(self.dir, "metrics.json"), list(self.metrics))
            write_json(os.path.join(self.dir, "verdicts.json"), v)
            write_junit(os.path.join(self.dir, "junit.xml"), scenario, v)
            return v


def print_verdicts(v: Record, out: Callable[[str], None], run_dir: str) -> None:
    """Write a short summary for a person, under the header [results]."""
    lines = ["", "[results]"]
    for c in v.get("checks") or []:
        node = f" [{c['node']}]" if c.get("node") else ""
        label = {"pass": "ok", "fail": "FAIL", "warn": "warn"}.get(c["verdict"], "")
        lines.append(f"  {label:<4} {c['name']}{node}")
    for e in v.get("errors") or []:
        lines.append(f"  ERROR {first_line(e)}")
    if v["status"] == STOPPED:
        lines.append(
            "  STOPPED: the test stopped before its end. Its cleanup may not have run."
            " The next run of the test removes the leftovers at its start."
        )
    lines.append("")
    lines.append(f"{v['status']}  ({run_dir})")
    out("\n".join(lines) + "\n")


def _xml(s: str) -> str:
    """The string s, escaped for an XML attribute or an XML element."""
    return xml.sax.saxutils.escape(s, {'"': "&quot;", "\n": "&#10;", "\r": "&#13;", "\t": "&#9;"})


def write_junit(path: str, scenario: str, v: Record) -> None:
    cases: list[str] = []
    failures = errors = 0
    for c in v.get("checks") or []:
        if c["verdict"] == "fail":
            evidence = json.dumps(c.get("evidence"))
            cases.append(
                f'  <testcase name="{_xml(c["name"])}">\n'
                f'    <failure message="check failed">{_xml(evidence)}</failure>\n  </testcase>'
            )
            failures += 1
        else:
            cases.append(f'  <testcase name="{_xml(c["name"])}"></testcase>')
    for e in v.get("errors") or []:
        cases.append(
            f'  <testcase name="scenario error">\n'
            f'    <error message="{_xml(first_line(e))}">{_xml(e)}</error>\n  </testcase>'
        )
        errors += 1
    if v["status"] == STOPPED:
        cases.append(
            '  <testcase name="end of the test">\n'
            '    <error message="the test stopped before its end"></error>\n  </testcase>'
        )
        errors += 1
    head = f'<testsuite name="{_xml(scenario)}" tests="{len(cases)}" failures="{failures}" errors="{errors}">'
    body = head + ("\n" + "\n".join(cases) + "\n" if cases else "") + "</testsuite>"
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n' + body)
