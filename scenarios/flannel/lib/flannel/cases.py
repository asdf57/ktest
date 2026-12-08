"""The trials: every combination of conditions the lab ran with the final v14 startup script.

Each case is the question it answers, the lab's label for it (how compare_lab.py finds the lab's runs)
and its conditions. Every case also has Flannel and Multus reach the API server directly and one backend
Deployment rolling-restarted every 5 s, as all of the lab's final runs did."""

from dataclasses import dataclass, replace

from .conditions import Chaos, Conditions


@dataclass(frozen=True)
class Case:
    question: str
    label: str
    conditions: Conditions


BASE = Conditions(api_endpoint_direct=True, endpoint_churn_every=5)
EVERYTHING = replace(BASE, lock_contention_loops=200, cpu_hog_loops=128, hostport_daemonset=True, flannel_delay=240,
                     delete_kube_proxy_while_held=True, delete_pods_before_flannel=True)
"""Every disruption but the chaos at once."""

# The startup script itself is attacked while it holds: Flannel kept off for 240 s, 8 hostPort pods.
HELD = replace(BASE, hostport_pods=8, flannel_delay=240)

CASES: dict[str, Case] = {
    "kill_hold_script": Case(
        "Does the node recover when the hold script is SIGKILLed mid-boot?",
        "envapi-late240-chaoskill9-c5-hp8",
        replace(HELD, chaos=Chaos.KILL_HOLD_SCRIPT)),
    "restart_hold_service": Case(
        "Does the node recover when the hold service is restarted mid-boot?",
        "envapi-late240-chaosrestart-c5-hp8",
        replace(HELD, chaos=Chaos.RESTART_HOLD_SERVICE)),
    "stop_start_hold_service_loop": Case(
        "Does the node recover when the hold service is stopped, started and killed over and over?",
        "envapi-late240-chaosstopstart-c5-hp8",
        replace(HELD, chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP)),
    "delete_hold_script_then_kill": Case(
        "Does the node recover when the hold script is deleted from disk and its service killed?",
        "envapi-late240-chaosrmkill-c5-hp8",
        replace(HELD, chaos=Chaos.DELETE_HOLD_SCRIPT_THEN_KILL)),
    "delete_hold_script_then_kill_flannel_late_700s": Case(
        "The same, with Flannel kept off for 700 s: longer than the hold lasts?",
        "envapi-late700-chaosrmkill-c5-hp8",
        replace(HELD, flannel_delay=700, chaos=Chaos.DELETE_HOLD_SCRIPT_THEN_KILL)),
    "overwrite_gated_portmap": Case(
        "Can anything overwrite the gated portmap plugin while the hold is active?",
        "envapi-late240-chaospmwrite-c5-hp8",
        replace(HELD, chaos=Chaos.OVERWRITE_GATED_PORTMAP)),
    "clock_jump": Case(
        "Does the hold survive the wall clock jumping forward and back?",
        "envapi-late240-chaosclockjump-c5-hp8",
        replace(HELD, chaos=Chaos.CLOCK_JUMP)),
    "clock_jump_without_ntp": Case(
        "Does the hold survive wall clock jumps that NTP cannot correct?",
        "envapi-late240-chaosclockhold-c5-hp8",
        replace(HELD, chaos=Chaos.CLOCK_JUMP_WITHOUT_NTP)),
    # kube-proxy, flanneld, kubelet and containerd disrupted around Flannel becoming ready, 80 hostPort pods.
    "remove_held_kube_proxy_container": Case(
        "Does the node recover when the frozen kube-proxy container is removed while held?",
        "envapi-late240-chaoskpkill-c5-hp80",
        replace(BASE, hostport_pods=80, flannel_delay=240, chaos=Chaos.REMOVE_HELD_KUBE_PROXY_CONTAINER)),
    "remove_kube_proxy_container_while_settling": Case(
        "Does the node recover when kube-proxy's container is removed just after Flannel is ready?",
        "envapi-chaossettlekpkill-c5-hp80",
        replace(BASE, hostport_pods=80, chaos=Chaos.REMOVE_KUBE_PROXY_CONTAINER_WHILE_SETTLING)),
    "kill_flanneld_before_ready": Case(
        "Does the node recover when flanneld is killed repeatedly before it becomes ready?",
        "envapi-chaosflannelkill-c5-hp80",
        replace(BASE, hostport_pods=80, chaos=Chaos.KILL_FLANNELD_BEFORE_READY)),
    "kill_flanneld_after_ready_lock_contention": Case(
        "Does the node recover when flanneld is killed right after it becomes ready, under lock contention?",
        "envapi-chaosflanneldel-h64-c5-hp80",
        replace(BASE, hostport_pods=80, lock_contention_loops=64, chaos=Chaos.KILL_FLANNELD_AFTER_READY)),
    "restart_kubelet_while_settling_lock_contention": Case(
        "Does the node recover when kubelet restarts just after Flannel is ready, under lock contention?",
        "envapi-chaossettlekubelet-h64-c5-hp80",
        replace(BASE, hostport_pods=80, lock_contention_loops=64, chaos=Chaos.RESTART_KUBELET_WHILE_SETTLING)),
    "restart_containerd_while_settling": Case(
        "Does the node recover when containerd restarts just after Flannel is ready?",
        "envapi-chaossettlecontainerd-c5-hp80",
        replace(BASE, hostport_pods=80, chaos=Chaos.RESTART_CONTAINERD_WHILE_SETTLING)),
    "stop_start_hold_service_loop_lock_contention": Case(
        "Does the node recover from the hold service stop/start/kill loop under lock contention, with 80 hostPort pods?",
        "envapi-late240-h64-chaosstopstart-c5-hp80",
        replace(BASE, hostport_pods=80, lock_contention_loops=64, flannel_delay=240, chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP)),
    # Load: xtables lock contention and CPU starvation.
    "decaying_lock_contention": Case(
        "How fast does the node recover under xtables lock contention that fades as pods come up (2 hostPort pods)?",
        "envapi-g64-c5-hp2",
        replace(BASE, hostport_pods=2, lock_contention_loops=64, lock_contention_decays=True)),
    "cpu_hog_heavy_lock_contention": Case(
        "Does the node recover when its CPU is starved (128 hogs) and the xtables lock is heavily contended (200 loops)?",
        "envapi-hog128-h200-c5-hp80",
        replace(BASE, hostport_pods=80, lock_contention_loops=200, cpu_hog_loops=128)),
    "cpu_hog_heavy_lock_contention_hostport_daemonset": Case(
        "The same, with a hostPort DaemonSet pod on the node?",
        "envapi-dshp-hog128-h200-c5-hp80",
        replace(BASE, hostport_pods=80, lock_contention_loops=200, cpu_hog_loops=128, hostport_daemonset=True)),
    # Everything at once.
    "everything_at_once": Case(
        "Does the node recover when every disruption but the chaos happens in one boot?",
        "envapi-hog128-h200-dshp-late240-earlydel-kpdel-c5-hp80",
        replace(EVERYTHING, hostport_pods=80)),
    "stop_start_hold_service_loop_under_everything": Case(
        "Does the node recover from the hold service stop/start/kill loop with every other disruption at once (8 hostPort pods)?",
        "envapi-hog128-h200-dshp-late240-earlydel-kpdel-chaosstopstart-c5-hp8",
        replace(EVERYTHING, hostport_pods=8, chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP)),
}
