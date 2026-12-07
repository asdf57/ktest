"""Checks, metrics, health findings and the timeline of one run; verdicts.json, metrics.json
and junit.xml at the end (internal/engine/results.go)."""

import os
import threading
import xml.sax.saxutils
from collections.abc import Callable
from typing import Any

from ._go import GoTime, Struct, dumps, plain

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
INCOMPLETE = "cleanup-incomplete"
EXIT_CODES = {PASSED: 0, FAILED: 1, ERROR: 2, INCOMPLETE: 3}


def write_json(path: str, v: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(dumps(v, indent="  ") + "\n")


def first_line(s: str) -> str:
    i = s.find("\n")
    return s if i < 0 else s[:i] + " ..."


def compute_status(checks: list[Struct], errors: list[str], undo_left: int) -> str:
    """cleanup incomplete > error > failed > passed."""
    if undo_left > 0:
        return INCOMPLETE
    if errors:
        return ERROR
    if any(c.get("verdict") == "fail" for c in checks):
        return FAILED
    return PASSED


def health_finding(raw: dict[str, Any], phase: str) -> Struct:
    """A HealthFinding as the engine decodes it from the SDK (its ts is set when recorded)."""
    f = Struct(phase=phase, recipe=str(raw.get("recipe") or ""), problem=str(raw.get("problem") or ""), fixed=bool(raw.get("fixed")))
    if raw.get("after"):
        f["after"] = str(raw["after"])
    if raw.get("error"):
        f["error"] = str(raw["error"])
    return f


class Results:
    def __init__(self, directory: str) -> None:
        self.dir = directory
        self._lock = threading.Lock()
        self.checks: list[Struct] = []
        self.metrics: list[Struct] = []
        self.errors: list[str] = []
        self.health_findings: list[Struct] = []
        self._timeline = open(os.path.join(directory, "timeline.jsonl"), "a", encoding="utf-8")  # noqa: SIM115 - closed in finish

    def event(self, source: str, name: str, node: str = "", attrs: dict[str, Any] | None = None) -> None:
        """Append to the timeline."""
        line = Struct(ts=GoTime.now(), source=source, name=name)
        if node:
            line["node"] = node
        if attrs:
            line["attrs"] = attrs
        with self._lock:
            if self._timeline.closed:
                return
            try:
                text = dumps(line)
            except (TypeError, ValueError):
                return
            self._timeline.write(text + "\n")
            self._timeline.flush()

    def health(self, findings: list[Struct]) -> None:
        with self._lock:
            for f in findings:
                f["ts"] = GoTime.now()
                self.health_findings.append(f)
        for f in findings:
            self.event("health", str(f["recipe"]), "", {"phase": f["phase"], "problem": f["problem"], "fixed": f["fixed"]})

    def counts(self) -> tuple[int, int]:
        """Failed checks and errors so far."""
        with self._lock:
            return sum(1 for c in self.checks if c["verdict"] == "fail"), len(self.errors)

    def metric(self, name: str, value: float, unit: str, node: str) -> None:
        m = Struct(name=name, value=value)
        if unit:
            m["unit"] = unit
        if node:
            m["node"] = node
        m["ts"] = GoTime.now()
        with self._lock:
            self.metrics.append(m)
        self.event("metric", name, node, {"value": value, "unit": unit})

    def check(self, name: str, ok: bool, severity: str, node: str, evidence: Any) -> str:
        verdict = "pass"
        if not ok:
            verdict = "warn" if severity == "warn" else "fail"
        c = Struct(name=name, verdict=verdict, severity=severity)
        if node:
            c["node"] = node
        if evidence is not None:
            c["evidence"] = evidence
        c["ts"] = GoTime.now()
        with self._lock:
            self.checks.append(c)
        self.event("check", name, node, {"verdict": verdict})
        return verdict

    def error(self, msg: str) -> None:
        with self._lock:
            self.errors.append(msg)

    def finish(self, scenario: str, started: GoTime, undo_left: int) -> Struct:
        """Compute the status, write verdicts.json, metrics.json and junit.xml."""
        with self._lock:
            v = Struct(status="")
            v["checks"] = list(self.checks)
            if self.errors:
                v["errors"] = list(self.errors)
            v["status"] = compute_status(self.checks, self.errors, undo_left)
            if self.health_findings:
                v["health"] = list(self.health_findings)
            if any(not f["fixed"] for f in self.health_findings):
                v["health_broken"] = True
            v["undo_left"] = undo_left
            v["started_at"] = started.rfc3339()
            v["finished_at"] = GoTime.now().rfc3339()
            self._timeline.close()
            write_json(os.path.join(self.dir, "metrics.json"), list(self.metrics))
            write_json(os.path.join(self.dir, "verdicts.json"), v)
            write_junit(os.path.join(self.dir, "junit.xml"), scenario, v)
            return v


def print_verdicts(v: Struct, out: Callable[[str], None], run_dir: str) -> None:
    """A short human summary (Verdicts.Print)."""
    lines = [""]
    for c in v.get("checks") or []:
        node = f" [{c['node']}]" if c.get("node") else ""
        label = {"pass": "ok", "fail": "FAIL", "warn": "warn"}.get(c["verdict"], "")
        lines.append(f"  {label:<4} {c['name']}{node}")
    for e in v.get("errors") or []:
        lines.append(f"  ERROR {first_line(e)}")
    for f in v.get("health") or []:
        state = "fixed" if f["fixed"] else "NOT FIXED"
        lines.append(f"  health {f['phase']:<6} {f['recipe']}: {first_line(f['problem'])} ({state})")
    if v.get("undo_left", 0) > 0:
        lines.append(f"  CLEANUP INCOMPLETE: {v['undo_left']} undo entries left; run: ktest recover {run_dir}")
    if v.get("health_broken"):
        lines.append("  SYSTEM UNHEALTHY: a health problem was not fixed; check before running more tests (ktest health)")
    lines.append("")
    lines.append(f"{v['status']}  ({run_dir})")
    out("\n".join(lines) + "\n")


def _attr(s: str) -> str:
    return xml.sax.saxutils.escape(s, {'"': "&#34;", "'": "&#39;", "\t": "&#x9;", "\n": "&#xA;", "\r": "&#xD;"})


def _text(s: str) -> str:
    return xml.sax.saxutils.escape(s, {'"': "&#34;", "'": "&#39;", "\t": "&#x9;", "\n": "&#xA;", "\r": "&#xD;"})


def write_junit(path: str, scenario: str, v: Struct) -> None:
    """junit.xml as encoding/xml.MarshalIndent writes it."""
    cases: list[str] = []
    failures = errors = 0
    for c in v.get("checks") or []:
        if c["verdict"] == "fail":
            evidence = dumps(plain(c.get("evidence")))
            cases.append(f'  <testcase name="{_attr(c["name"])}">\n    <failure message="check failed">{_text(evidence)}</failure>\n  </testcase>')
            failures += 1
        else:
            cases.append(f'  <testcase name="{_attr(c["name"])}"></testcase>')
    for e in v.get("errors") or []:
        cases.append(f'  <testcase name="scenario error">\n    <error message="{_attr(first_line(e))}">{_text(e)}</error>\n  </testcase>')
        errors += 1
    if v.get("undo_left", 0) > 0:
        cases.append(f'  <testcase name="cleanup">\n    <error message="{v["undo_left"]} undo entries left"></error>\n  </testcase>')
        errors += 1
    head = f'<testsuite name="{_attr(scenario)}" tests="{len(cases)}" failures="{failures}" errors="{errors}">'
    body = head + ("\n" + "\n".join(cases) + "\n" if cases else "") + "</testsuite>"
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n' + body)
