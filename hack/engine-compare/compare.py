#!/usr/bin/env python3
"""Run the same ktest commands under two engines and diff what they leave behind.

    hack/engine-compare/compare.py [--a go] [--b python] [case ...]

Each case is a ktest command run against hack/engine-compare/site.yaml (the kind cluster from
hack/kind.sh). Its stdout, stderr, exit code and run dir are normalized (run ids, timestamps,
timings, boot ids) and diffed. Go against Go shows the noise that is left."""

import argparse
import difflib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
RUNS = os.path.join(HERE, "runs")
OUT = os.path.join(HERE, "out")

# A case is one command, or several run one after another. In a command, {last} is the run (or
# sweep) dir the previous command made; a leading "@sigint=N" (or "@sigint=N,M") sends SIGINT after
# N (and again after M) seconds; "@touch=F" creates F in the fake node's state dir.
FAKE = ["--site", "fake/site.yaml", "--yes"]
CASES: dict[str, list[str] | list[list[str]]] = {
    "basics": ["run", "cases/basics.py", "--set", "count=3", "--set", "mode=b"],
    "basics-dry": ["run", "cases/basics.py", "--dry-run"],
    "errors": ["run", "cases/errors.py"],
    "exit": ["run", "cases/exit.py"],
    "observe": ["run", "cases/observe.py"],
    "smoke": ["run", "../../scenarios/smoke.py"],
    "health": ["health"],
    "health-dry": ["health", "--dry-run"],
    "describe": ["describe", "cases/basics.py"],
    "doctor": ["doctor"],
    "version": ["version"],
    "bad-set": ["run", "cases/basics.py", "--set", "count=x"],
    "bad-choice": ["run", "cases/basics.py", "--set", "mode=c"],
    "unknown-param": ["run", "cases/basics.py", "--set", "nope=1"],
    "no-args": ["run"],
    "bad-flag": ["run", "--nope", "cases/basics.py"],
    "unknown-command": ["frob"],
    "missing-scenario": ["run", "cases/none.py"],
    "missing-site": ["run", "cases/basics.py", "--site", "none.yaml"],
    "reboot": ["run", "fake/reboot.py", "--site", "fake/site.yaml", "--yes"],
    "undo-recover": [["run", "fake/undo_fail.py", *FAKE], ["recover", "{last}"], ["@touch=allow"], ["recover", "{last}"],
                     ["recover", "{last}"]],
    "interrupt": [["@sigint=4", "run", "fake/slow.py", *FAKE]],
    "interrupt-twice": [["@sigint=4,7", "run", "fake/slow.py", "--set", "undo_sleep=20", *FAKE], ["recover", "{last}", "--site", "fake/site.yaml"]],
    "sweep-compare": [["sweep", "../../scenarios/smoke.py", "--repeat", "2"], ["compare", "{last}"], ["sweep", "../../scenarios/smoke.py", "--repeat", "3", "--resume", "{last}"]],
    "reboot-exec": ["run", "fake/reboot_exec.py", "--site", "fake/site-exec.yaml", "--yes"],
    "confirm-no-tty": ["run", "fake/reboot_exec.py", "--site", "fake/site-exec.yaml"],
    "init": ["init", "--kubeconfig", "../../.cache/kind/kubeconfig", "--ssh-user", "root", "--from-ansible-inventory",
             "ansible/hosts.yaml", "--group", "k8s_workers", "--site", "runs/init-site.yaml"],
    "init-exists": ["init", "--kubeconfig", "x", "--site", "site.yaml"],
    "sweep": ["sweep", "../../scenarios/smoke.py", "cases/exit.py", "--repeat", "2"],
}

# The lab (hack/engine-compare/compare.py --lab, run inside the lab's runner container): the site's
# copy with its own results dir; only beelink is rebooted. Numbers there differ from run to run, so
# they are compared as N: the steps, checks, verdicts, events and files must match.
LAB_SITE = "/work/ktest-site/site-compare.yaml"
# The Flannel lab trials (scenarios/flannel/lab_sequence.txt), each once: "trial.py case=X ..." lines.
FLANNEL = sorted({" ".join(line.split()) for line in
                  open(os.path.join(ROOT, "scenarios/flannel/lab_sequence.txt")).read().splitlines()
                  if line.startswith("trial.py ")})
LAB_CASES: dict[str, list[str] | list[list[str]]] = {
    "lab-smoke": ["run", "../../scenarios/smoke.py"],
    "lab-doctor": ["doctor"],
    "lab-health-dry": ["health", "--dry-run"],
    "lab-flannel-dry": [["run", "../../scenarios/flannel/trial.py", *(a for kv in line.split()[1:] for a in ("--set", kv)),
                         "--dry-run"] for line in FLANNEL],
    "lab-pod-connectivity": ["run", "../../scenarios/examples/pod_connectivity.py"],
    "lab-observe-pods": ["run", "../../scenarios/examples/observe_pods.py", "--set", "node=zima", "--set", "pods=5"],
    "lab-restart-kubelet": ["run", "../../scenarios/examples/restart_kubelet.py", "--set", "node=beelink"],
    "lab-observe-reboot": ["run", "lab/observe_reboot.py", "--set", "node=beelink", "--yes"],
}
type Subst = list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]]

LOOSE: Subst = [
    (re.compile(r"\b[0-9a-f]{1,4}(:[0-9a-f]{0,4}){2,7}\b"), "IPV6"),  # pods' link-local addresses (random MACs)
    (re.compile(r"\b[0-9a-f]{8,}\b"), "H"),
    (re.compile(r"\d+(\.\d+)?"), "N"),
]

SUBST: Subst = [
    (re.compile(r'"resourceVersion": "\d+"'), '"resourceVersion": "N"'),
    (re.compile(r"\b\d{8}T\d{6}Z(-[a-z0-9_]+)?-[0-9a-f]{4}\b"), lambda m: "RUN" + (m.group(1) or "")),
    (re.compile(r"sweep-\d{8}T\d{6}Z"), "sweep-STAMP"),
    (re.compile(r"\b(ktest-[a-z]+)-[0-9a-f]{4}\b"), r"\1-SUF"),
    (re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)"), "TS"),
    (re.compile(r"^\d\d:\d\d:\d\d ", re.M), "HH:MM:SS "),
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "UUID"),
    (re.compile(r'"(duration|elapsed|seconds|started|stopped|first_reachable|t|from|to)": ?-?[0-9.e+-]+'), r'"\1": N'),
    (re.compile(r"/tmp/ktest-[^/\s\"]+"), "/tmp/ktest-X"),
    (re.compile(r"\b\d+(\.\d+)?s after the reboot"), "Ns after the reboot"),
    (re.compile(r"skew \S+|\s-?\d+\.\ds\s"), " SKEW "),
]


def normalize(text: str) -> str:
    for pattern, repl in SUBST + (LOOSE if LAB else []):
        text = pattern.sub(repl, text)
    return text


LAB = False


def reset() -> None:
    """The same cluster state before every case: the health probe missing (so it is fixed)."""
    sys.path.insert(0, os.path.join(ROOT, "sdk", "python"))
    from ktest.engine._go import background
    from ktest.engine.kube import Client, Ref

    k = Client(os.path.join(ROOT, ".cache", "kind", "kubeconfig"))
    k.delete(background(), Ref("v1", "ConfigMap", "ktest-compare-probe", "default"), 30)


def run_case(engine: str, name: str, case: list[str] | list[list[str]]) -> str:
    """Run one case; its outputs go to out/<name>/<engine>/."""
    if not LAB:
        reset()
    dest = os.path.join(OUT, name, engine)
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    env = dict(os.environ, KTEST_ENGINE=engine.rstrip("0123456789"), KTEST_SITE=LAB_SITE if LAB else "site.yaml")  # go2: Go again
    env.pop("KTEST_BIN", None)
    if env["KTEST_ENGINE"] == "go" and shutil.which("go") is None:
        env["KTEST_BIN"] = os.path.join(ROOT, ".cache", "ktest-dev")  # no toolchain: the binary deployed with the checkout
    state = os.path.join(dest, "node")
    os.makedirs(state)
    for f, v in (("boot_id", "boot-1"), ("count", "1")):
        with open(os.path.join(state, f), "w") as fh:
            fh.write(v + "\n")
    env["KTEST_FAKE_NODE"] = state
    env["PATH"] = os.path.join(HERE, "fake", "bin") + ":" + env["PATH"] if any("fake/" in a for a in _flat(case)) else env["PATH"]
    commands: list[list[str]] = [c for c in case if isinstance(c, list)] or [[c for c in case if isinstance(c, str)]]
    last = ""
    made: list[str] = []
    for i, command in enumerate(commands):
        args = [a.replace("{last}", last) for a in command]
        signals: list[float] = []
        if args and args[0].startswith("@touch="):
            open(os.path.join(state, args[0].split("=", 1)[1]), "w").close()
            continue
        if args and args[0].startswith("@sigint="):
            signals = [float(x) for x in args.pop(0).split("=", 1)[1].split(",")]
        before = set(os.listdir(RUNS)) if os.path.isdir(RUNS) else set()
        proc = subprocess.Popen([os.path.join(ROOT, "ktest"), *args], cwd=HERE, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True, start_new_session=True)
        start = time.monotonic()
        for at in signals:
            time.sleep(max(0.0, at - (time.monotonic() - start)))
            os.killpg(proc.pid, signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=900)
        suffix = "" if len(commands) == 1 else str(i)
        for f, text in (("stdout", stdout), ("stderr", stderr), ("exit", f"{proc.returncode}\n")):
            with open(os.path.join(dest, f + suffix), "w") as fh:
                fh.write(text)
        after = set(os.listdir(RUNS)) if os.path.isdir(RUNS) else set()
        for d in sorted(after - before - {"latest"}):
            made.append(d)
            last = os.path.join(RUNS, d)
    # Moved only now: later commands (recover, compare, --resume) read them where they were made.
    for i, d in enumerate(made):
        shutil.move(os.path.join(RUNS, d), os.path.join(dest, f"dir{i}"))
    return dest


def _flat(case: list[str] | list[list[str]]) -> list[str]:
    return [a for c in case for a in (c if isinstance(c, list) else [c])]


SKIP_CONTENT = {"nodes.json", "pods.json", "events.json"}  # cluster dumps change by themselves


def snapshot(dest: str) -> dict[str, str]:
    """Every file under a case's output: normalized content (or just its presence)."""
    out: dict[str, str] = {}
    for base, dirs, files in os.walk(dest):
        dirs.sort()
        for f in sorted(files):
            path = os.path.join(base, f)
            rel = normalize(os.path.relpath(path, dest))
            live = LAB and "/collect/" in path  # node state collected at the end: changes by itself
            if f in SKIP_CONTENT or "/series/" in path or "/node/" in path or live:
                out[rel] = "(present)"
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            except UnicodeDecodeError:
                out[rel] = "(binary)"
                continue
            if f in ("trials.jsonl",):
                text = "\n".join(json.dumps({k: v for k, v in json.loads(line).items() if k != "finished"}) for line in text.splitlines())
            out[rel] = normalize(text)
    return out


def diff(name: str, a: str, b: str) -> int:
    sa, sb = snapshot(os.path.join(OUT, name, a)), snapshot(os.path.join(OUT, name, b))
    n = 0
    for rel in sorted(set(sa) | set(sb)):
        x, y = sa.get(rel), sb.get(rel)
        if x == y:
            continue
        n += 1
        if x is None or y is None:
            print(f"--- {name}/{rel}: only in {a if y is None else b}")
            continue
        if sorted(x.splitlines()) == sorted(y.splitlines()):
            # Lines from concurrent work (t.nodes.run) come in either order under any engine.
            print(f"--- {name}/{rel}: same lines, other order")
            n -= 1
            continue
        lines = difflib.unified_diff(x.splitlines(), y.splitlines(), f"{a}/{rel}", f"{b}/{rel}", lineterm="", n=1)
        print(f"--- {name}/{rel}")
        print("\n".join(list(lines)[2:]))
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", default="go")
    ap.add_argument("--b", default="python")
    ap.add_argument("--lab", action="store_true", help="the lab cases (inside the lab's runner container)")
    ap.add_argument("--diff-only", action="store_true", help="diff the last outputs again")
    ap.add_argument("cases", nargs="*")
    opts = ap.parse_args()
    global LAB, RUNS
    LAB = opts.lab
    cases = LAB_CASES if LAB else CASES
    if LAB:
        RUNS = os.path.join(os.path.dirname(LAB_SITE), "runs-compare")
    names = opts.cases or list(cases)
    total = 0
    for name in names:
        if not opts.diff_only:
            run_case(opts.a, name, cases[name])
            run_case(opts.b, name, cases[name])
        n = diff(name, opts.a, opts.b)
        print(f"== {name}: {'same' if n == 0 else f'{n} files differ'}", flush=True)
        total += n
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
