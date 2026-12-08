"""What a trial records: collect-run.sh's raw data, measure-boot.sh's numbers,
summarize-run.sh's summary, cni-trace-summary.sh, trial.sh's end-state line,
and ktest's sampler summaries, all as artifacts and metrics."""

import os
import re
from ktest import JSON, Json, Observation

from .lab import Lab

HERE = os.path.dirname(os.path.abspath(__file__))


def register_collectors(lab: Lab) -> None:
    """collect-run.sh: every raw datapoint of the new boot, gathered at the end on every exit path."""
    n = lab.node
    for u in ("kubelet", "containerd", "homelab-containerd-wipe", "homelab-flannel-prefetch", "homelab-node-uncordon", "homelab-lock-sampler", "flannel-first"):
        n.collect(f"journal-{u}.log", f"journalctl -b -u {u} -o short-monotonic --no-pager")
    n.collect("journal-guard.log", "journalctl -b -t kube-flannel-startup -o short-monotonic --no-pager")
    n.collect("journal-kernel.log", "journalctl -b -k -o short-monotonic --no-pager")
    n.collect("journal-prev-drain.log", "journalctl -b -1 -u homelab-node-drain -o short-monotonic --no-pager")
    n.collect("node-run-dir.tar.gz", "tar -C /var/log/homelab-runs -czf - $(cat /proc/sys/kernel/random/boot_id)")
    n.collect("iptables-legacy-nat-count.txt", "iptables-legacy-save -t nat | wc -l")
    n.collect("cni-chains.txt", "iptables-legacy-save -t nat | awk '/^:CNI-DN-/{dn++} /^-A CNI-HOSTPORT-DNAT/{hp++} END{print \"CNI-DN chains:\", dn+0, \"CNI-HOSTPORT-DNAT rules:\", hp+0}'")
    n.collect("kube-proxy-metrics.txt", "python3 -c 'import urllib.request; print(urllib.request.urlopen(\"http://127.0.0.1:10249/metrics\", timeout=10).read().decode())'")
    n.collect("boot-chaos.log", "journalctl -b -t homelab-boot-chaos --no-pager; cat /var/log/homelab-boot-chaos.log 2>/dev/null")


def measure_boot(lab: Lab) -> str:
    """measure-boot.sh, unchanged, on the node."""
    # ab-scale.sh ran it with no timeout: its kube-proxy metrics read blocks while kube-proxy is still
    # frozen (e.g. after the hold script was killed) and completes once it is thawed.
    res = lab.node.run_script(os.path.join(HERE, "measure-boot.sh"), timeout=1800)
    lab.t.artifact("measure.txt", res.stdout)
    if res.stderr.strip():
        # The lab discarded it; kept here to see why a part of the script printed nothing.
        lab.t.artifact("measure.stderr", res.stderr)
    return res.stdout


def _num(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text)
    if m is None:
        return None
    return float(m.group(1))


def boot_numbers(measure: str) -> dict[str, float | None]:
    """The numbers TRIALS-auto.log took from measure-boot.sh."""
    numbers = {
        "kubelet_start": _num(r"kubelet start:\s+(\d+)s", measure),
        "flannel_ready": _num(r"subnet\.env:\s+(-?\d+)s", measure),
        "flannel_startup_after_kubelet": _num(r"FLANNEL STARTUP: (-?\d+)s", measure),
        "kube_proxy_start": _num(r"kube-proxy start: (\d+)s", measure),
        "kube_proxy_syncs": _num(r"kube-proxy syncs \(all full on 1\.23\): (\d+)", measure),
        "kube_proxy_sync_seconds": _num(r"kube-proxy syncs .*total (\d+)s", measure),
        "cni_del_before_ready": _num(r"CNI DEL \(StopPodSandbox\): (\d+) before", measure),
        "cni_del_after_ready": _num(r"CNI DEL \(StopPodSandbox\): \d+ before flannel ready, (\d+) after", measure),
        "failed_dels_before_ready": _num(r"containerd failed CNI DELs: (\d+) before", measure),
        "failed_dels_after_ready": _num(r"containerd failed CNI DELs: \d+ before flannel ready, (\d+) after", measure),
        "max_queued_iptables": _num(r"max queued iptables processes: (\d+)", measure),
    }
    if numbers["kube_proxy_syncs"] is None and numbers["kube_proxy_start"] is not None:
        # measure-boot.sh divides by the sync count: with 0 syncs its kube-proxy line is missing.
        numbers["kube_proxy_syncs"] = numbers["kube_proxy_sync_seconds"] = 0.0
    ready = numbers["flannel_ready"]
    if ready is None or ready < 0:
        # measure-boot.sh prints 0 - btime when subnet.env never appeared: Flannel was not ready, there is no number.
        numbers["flannel_ready"] = numbers["flannel_startup_after_kubelet"] = None
    return numbers


def cni_trace_summary(lab: Lab) -> str:
    """cni-trace-summary.sh (exec_trace): CNI and iptables execs before/after Flannel ready."""
    text = lab.node.run_script(os.path.join(HERE, "cni-trace-summary.sh"), lab.label, timeout=120).stdout
    lab.t.artifact("cni-trace-summary.txt", text)
    return text


def run_summary(lab: Lab, pre_reboot: JSON) -> Json:
    """summarize-run.sh: kubelet NotReady messages, node events, taint evictions, failed CNI DELs by
    reason, pod states, Terminating pods, the StatefulSet, Flannel restarts and crash loops."""
    t, n = lab.t, lab.node
    failed = n.journal(units=["containerd"], grep=r"Failed to destroy network", group=r'error="([^"]{0,70})')
    notready = n.journal(units=["kubelet"], grep=r"Message:", group=r"Message:([^}]*)")
    events = t.k8s.list("v1", "Event", all_namespaces=True)
    node_events = [e for e in events if e.str("involvedObject", "kind", default="") == "Node"
                   and e.str("involvedObject", "name", default="") == n.name]
    messages = [m for e in events if isinstance(m := e.get("message"), str)]
    pods = t.k8s.pods(node=n)
    summary: JSON = {
        "kubelet_notready_messages": {k: v for k, v in notready.groups.items()},
        "node_events": {r: sum(1 for e in node_events if e.get("reason") == r) for r in ("NodeNotReady", "NodeReady", "Rebooted")},
        "taint_evictions_marked": sum("Marking for deletion" in m for m in messages),
        "taint_evictions_cancelled": sum("Cancelling deletion" in m for m in messages),
        "failed_cni_dels": failed.matched,
        "failed_cni_del_reasons": {k: v for k, v in failed.groups.items()},
        "pods_at_end": {s: sum(1 for p in pods if p.state == s) for s in {p.state for p in pods}},
        "terminating_at_end": sum(p.deleting for p in pods),
        "statefulset": {p.name: p.state for p in pods if re.fullmatch(r"pod-\d", p.name)},
        "flannel_restarts": {p.name: p.restarts for p in pods if p.name.startswith("kube-flannel-ds")},
        "crashlooping": [f"{p.namespace}/{p.name}" for p in pods if p.state == "CrashLoopBackOff"],
        "pre_reboot": pre_reboot,
    }
    t.artifact("summary.json", summary)
    return Json(summary)


def end_state(lab: Lab) -> dict[str, str]:
    """trial.sh's end-state line: what the startup script left on the node."""
    cmd = ("echo kube-proxy=$(cat /sys/fs/cgroup/freezer$(grep freezer /proc/$(pgrep -xo kube-proxy)/cgroup | cut -d: -f3)/freezer.state) "
           "hold-mounts=$(grep -c flannel-startup-hold /proc/self/mountinfo) "
           "portmap=$(mountpoint -q /opt/cni/bin/portmap && echo GATED || echo real) "
           "elf=$(head -c 4 /opt/cni/bin/portmap | tail -c 3) "
           "timers=$(systemctl list-units --all --no-legend 'flannel-startup-hold-release-*.timer' | grep -c .) "
           "uptime=$(cut -d. -f1 /proc/uptime) boots-chaos=$(journalctl -b -t homelab-boot-chaos --no-pager -q | wc -l)")
    line = lab.node.run(cmd, timeout=60, check=False).stdout.strip()
    lab.note("end-state.log", f"end state: {line}")
    return dict(kv.split("=", 1) for kv in line.split() if "=" in kv)


def sampler_summaries(lab: Lab, obs: Observation) -> dict[str, Json]:
    """ktest's samplers for the new boot: xtables lock and exact CNI/iptables process times."""
    segments = obs.segments.get(lab.node.name) or []
    lab.t.artifact("observations.json", segments)
    if not segments:
        return {}
    last = segments[-1]
    lab.t.log(f"observed the boot from {last.started:.1f}s (boot sampler: {last.from_boot}); exec tracing: {(last.summaries.get('cni_exec') or Json()).str('method', default=None)}")
    return last.summaries
