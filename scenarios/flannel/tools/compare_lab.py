"""Compare ktest Flannel trial runs with the lab runs of the same condition combo.

    python3 compare_lab.py <lab-data dir> <ktest run dir | sweep dir>...

Both sides are read the same way: the lab's ab-<trial>.txt and ktest's
measure.txt are both measure-boot.sh output and go through report.boot_numbers;
"all pods running" comes from ab-scale.sh's ALL PODS RUNNING line on both
sides. The reference is the lab runs that used the final v14 (copied into
guard-v14 at 2026-11-13 15:03 UTC). Per number those runs give a range; a
ktest value inside it, or within the tolerance of it, is "in range". The
outcome (all pods running or not, STALL, Flannel ready or not) must equal at
least one reference run.
"""

import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

from flannel.report import boot_numbers  # noqa: E402

FINAL = "2026-11-13T15:03"
KEYS = ["kubelet_start", "flannel_ready", "flannel_startup_after_kubelet", "kube_proxy_start", "kube_proxy_syncs",
        "cni_del_before_ready", "cni_del_after_ready", "failed_dels_before_ready", "failed_dels_after_ready", "all_pods_running"]
# Slack on top of the reference range, (absolute, relative): the lab's own run-to-run noise. Repeats of one
# combo with the same script differed by up to ~10 s in kubelet/kube-proxy/Flannel start (boot timing), by
# 2-18 in failed DELs and by 11-49 in kube-proxy syncs, and all-pods times by tens of percent.
TOLERANCE: dict[str, tuple[float, float]] = {
    "kubelet_start": (10, 0), "flannel_ready": (10, 0.1), "flannel_startup_after_kubelet": (10, 0.1), "kube_proxy_start": (10, 0.1),
    "kube_proxy_syncs": (5, 0.5), "cni_del_before_ready": (3, 0.5), "cni_del_after_ready": (3, 0.5),
    "failed_dels_before_ready": (5, 0.5), "failed_dels_after_ready": (5, 0.5), "all_pods_running": (30, 0.3),
}

type Numbers = dict[str, float | None]

# kubelet's start is set by the boot itself (firmware-less uptime, the containerd wipe and prefetch before it),
# not by the trial's conditions: it is judged against the spread of all lab v14 boots, and times counted from
# boot (Flannel ready, kube-proxy start) may move by the same amount.
BOOT_SHIFTED = ("flannel_ready", "kube_proxy_start")


def lab_wide(lab: str, key: str) -> tuple[float, float] | None:
    """p10..p90 of a number over every v14 lab boot."""
    values = sorted(v for f in glob.glob(os.path.join(lab, "ab-*-v14.txt"))
                    if (v := outcome_numbers(open(f, errors="replace").read())[key]) is not None)
    if len(values) < 10:
        return None
    return values[len(values) // 10], values[9 * len(values) // 10]


def outcome_numbers(text: str) -> Numbers:
    """measure-boot.sh numbers plus ab-scale.sh's outcome lines, from either side's text."""
    n: Numbers = dict(boot_numbers(text))
    m = re.search(r"ALL PODS RUNNING: (\d+)s", text)
    n["all_pods_running"] = None
    if m:
        n["all_pods_running"] = float(m.group(1))
    n["stall"] = 0.0
    if "STALL:" in text:
        n["stall"] = 1.0
    return n


def end_states(text: str) -> str:
    m = re.search(r"NOT ALL PODS RUNNING[^:]*:(.*)", text)
    if m is None:
        return ""
    return " ".join(m.group(1).split())


def finished_at(lab: str) -> dict[str, str]:
    text = open(os.path.join(lab, "TRIALS-auto.log"), errors="replace").read()
    return {m.group(1): m.group(2) for m in re.finditer(r"################ (\S+) \(script: \S+\) finished (\S+)", text)}


def lab_runs(lab: str, label: str, any_version: bool = False) -> list[tuple[str, Numbers, str]]:
    """The reference runs of a combo: finished after FINAL (or all with any_version), with a complete
    ab-scale.sh output."""
    finished = finished_at(lab)
    out = []
    for f in sorted(glob.glob(os.path.join(lab, f"ab-{label}-t*-*.txt"))):
        trial = os.path.basename(f)[3:-4]
        if re.sub(r"-t\d+-(v\d+|none)$", "", trial) != label:
            continue
        if not any_version and finished.get(trial, "") <= FINAL:
            continue
        text = open(f, errors="replace").read()
        if "ALL PODS RUNNING" not in text:
            continue
        out.append((trial, outcome_numbers(text), end_states(text)))
    return out


def ktest_run(run: str) -> tuple[str, str, Numbers, str]:
    log = open(os.path.join(run, "log.txt"), errors="replace").read()
    m = re.search(r"trial (\S+) script=(\S+)", log)
    if not m:
        raise ValueError(f"{run}: not a Flannel trial run")
    measure_path = os.path.join(run, "artifacts", "measure.txt")
    measure = ""
    if os.path.exists(measure_path):
        measure = open(measure_path).read()
    return str(m.group(1)), str(m.group(2)), outcome_numbers(measure + "\n" + log), end_states(log)


def fmt(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{v:.0f}"


def yes_no(value: bool) -> str:
    if value:
        return "yes"
    return "no"


def describe(o: tuple[bool, bool, bool]) -> str:
    running, stall, flannel_ready = o
    return f"all pods running={yes_no(running)}, STALL={yes_no(stall)}, Flannel ready={yes_no(flannel_ready)}"


def outcome(n: Numbers) -> tuple[bool, bool, bool]:
    return n["all_pods_running"] is not None, n["stall"] == 1.0, n["flannel_ready"] is not None


def compare(lab: str, run: str, any_version: bool = False) -> bool:
    label, script, k, k_end = ktest_run(run)
    runs = lab_runs(lab, label, any_version)
    print(f"\n{label} (script {script})  ktest: {os.path.basename(run)}  reference: {', '.join(r[0] for r in runs) or 'none'}")
    if not runs:
        print("  no final-v14 lab run of this combo")
        return False
    lab_outcomes = {outcome(n) for _, n, _ in runs}
    ok = outcome(k) in lab_outcomes
    same = "DIFFERENT"
    if ok:
        same = "SAME"
    print(f"  outcome      {same:9s} ktest: {describe(outcome(k))}; lab: {' | '.join(sorted(describe(o) for o in lab_outcomes))}")
    if k_end or any(e for _, _, e in runs):
        print(f"  end states   ktest: {k_end or '-'}; lab: {' | '.join(e or '-' for _, _, e in runs)}")
    for key in KEYS:
        values: list[float] = [v for _, n, _ in runs if (v := n[key]) is not None]
        lab_missing = any(n[key] is None for _, n, _ in runs)
        kv = k[key]
        if not values and kv is None:
            continue
        if kv is None:
            # No number (e.g. Flannel never ready): the same as a reference run without one.
            verdict = "DIFFERENT"
            if lab_missing:
                verdict = "SAME"
        elif not values:
            verdict = "DIFFERENT"
        else:
            absolute, relative = TOLERANCE.get(key, (0, 0))
            lo, hi = min(values), max(values)
            if key in BOOT_SHIFTED and k["kubelet_start"] is not None:
                # Allow the shift of this boot's kubelet start against the nearest reference run.
                starts = [v for _, n, _ in runs if (v := n["kubelet_start"]) is not None]
                if starts:
                    absolute += min(abs(k["kubelet_start"] - st) for st in starts)
            if key == "kubelet_start":
                # kubelet's start varies with the boot itself: judge it against every final-v14 lab run.
                wide = lab_wide(lab, key)
                if wide:
                    lo, hi = min(lo, wide[0]), max(hi, wide[1])
            verdict = "OUT"
            if lo - absolute - relative * lo <= kv <= hi + absolute + relative * hi:
                verdict = "in range"
        if verdict in ("OUT", "DIFFERENT"):
            ok = False
        print(f"  {key:30s} {verdict:9s} ktest {fmt(kv):>6s}   lab {', '.join(fmt(n[key]) for _, n, _ in runs)}")
    return ok


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    any_version = "--any-version" in sys.argv
    lab, targets = args[0], args[1:]
    runs: list[str] = []
    for t in targets:
        ledger = os.path.join(t, "trials.jsonl")
        if not os.path.exists(ledger):
            runs.append(t)
            continue
        # A resumed sweep appends a new line per attempt: only the latest attempt of each entry counts.
        latest: dict[int, dict[str, str]] = {}
        for line in open(ledger):
            if line.strip():
                entry = json.loads(line)
                latest[entry["index"]] = entry
        for entry in latest.values():
            run = entry["run_dir"]
            if not os.path.exists(run):
                # The ledger holds the runner's paths (e.g. inside a container): run dirs sit next to the sweep dir.
                run = os.path.join(os.path.dirname(os.path.abspath(t)), os.path.basename(run))
            if entry["status"] == "error":
                print(f"skipped {os.path.basename(run)}: the run errored, so the trial did not happen")
                continue
            runs.append(run)
    results = []
    for r in runs:
        log = os.path.join(r, "log.txt")
        if not os.path.exists(log) or not re.search(r"trial \S+ script=", open(log, errors="replace").read()):
            continue  # a lab step (settle_node, end_of_batch), not a trial
        results.append(compare(lab, r, any_version))
    print(f"\n{sum(results)}/{len(results)} runs match the lab")
    if all(results):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
