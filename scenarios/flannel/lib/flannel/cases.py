"""The cases. Each case has the question that it answers, and its conditions. In each case, Flannel
and Multus connect directly to the API server, and a task restarts one backend Deployment (rolling)
each 5 s."""

from dataclasses import dataclass, replace

from .conditions import Chaos, Conditions


@dataclass(frozen=True)
class Case:
    question: str
    conditions: Conditions


BASE = Conditions(api_endpoint_direct=True, endpoint_churn_every=5)
EVERYTHING = replace(BASE,
                     lock_contention_loops=200,
                     cpu_hog_loops=128,
                     hostport_daemonset=True,
                     flannel_delay=240,
                     delete_kube_proxy_while_held=True,
                     delete_pods_before_flannel=True)
"""All disruptions except the chaos."""

# Chaos against the startup script during the hold: Flannel is off for 240 s, with 8 hostPort pods.
HELD = replace(BASE, hostport_pods=8, flannel_delay=240)

CASES: dict[str, Case] = {
    "kill_hold_script":
    Case("Does the node recover when the hold script gets SIGKILL during the boot?",
         replace(HELD, chaos=Chaos.KILL_HOLD_SCRIPT)),
    "restart_hold_service":
    Case("Does the node recover when the hold service restarts during the boot?",
         replace(HELD, chaos=Chaos.RESTART_HOLD_SERVICE)),
    "stop_start_hold_service_loop":
    Case("Does the node recover when a loop stops, starts and kills the hold service again and again?",
         replace(HELD, chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP)),
    "delete_hold_script_then_kill":
    Case("Does the node recover when a task deletes the hold script from the disk and kills its service?",
         replace(HELD, chaos=Chaos.DELETE_HOLD_SCRIPT_THEN_KILL)),
    "delete_hold_script_then_kill_flannel_late_700s":
    Case("The same case, with Flannel off for 700 s (longer than the hold): does the node recover?",
         replace(HELD, flannel_delay=700, chaos=Chaos.DELETE_HOLD_SCRIPT_THEN_KILL)),
    "overwrite_gated_portmap":
    Case("Can a process overwrite the gated portmap plugin while the hold is active?",
         replace(HELD, chaos=Chaos.OVERWRITE_GATED_PORTMAP)),
    "clock_jump":
    Case("Does the hold stay correct when the wall clock jumps forward and back?", replace(HELD,
                                                                                           chaos=Chaos.CLOCK_JUMP)),
    "clock_jump_without_ntp":
    Case("Does the hold stay correct when the wall clock jumps and NTP cannot correct it?",
         replace(HELD, chaos=Chaos.CLOCK_JUMP_WITHOUT_NTP)),
    # Disruptions of kube-proxy, flanneld, kubelet and containerd near the time when Flannel becomes
    # ready, with 80 hostPort pods.
    "remove_held_kube_proxy_container":
    Case("Does the node recover when a task removes the frozen kube-proxy container during the hold?",
         replace(BASE, hostport_pods=80, flannel_delay=240, chaos=Chaos.REMOVE_HELD_KUBE_PROXY_CONTAINER)),
    "remove_kube_proxy_container_while_settling":
    Case("Does the node recover when a task removes the kube-proxy container just after Flannel is ready?",
         replace(BASE, hostport_pods=80, chaos=Chaos.REMOVE_KUBE_PROXY_CONTAINER_WHILE_SETTLING)),
    "kill_flanneld_before_ready":
    Case("Does the node recover when a task kills flanneld again and again before it is ready?",
         replace(BASE, hostport_pods=80, chaos=Chaos.KILL_FLANNELD_BEFORE_READY)),
    "kill_flanneld_after_ready_lock_contention":
    Case("Does the node recover when a task kills flanneld just after it is ready, with lock contention?",
         replace(BASE, hostport_pods=80, lock_contention_loops=64, chaos=Chaos.KILL_FLANNELD_AFTER_READY)),
    "restart_kubelet_while_settling_lock_contention":
    Case("Does the node recover when kubelet restarts just after Flannel is ready, with lock contention?",
         replace(BASE, hostport_pods=80, lock_contention_loops=64, chaos=Chaos.RESTART_KUBELET_WHILE_SETTLING)),
    "restart_containerd_while_settling":
    Case("Does the node recover when containerd restarts just after Flannel is ready?",
         replace(BASE, hostport_pods=80, chaos=Chaos.RESTART_CONTAINERD_WHILE_SETTLING)),
    "stop_start_hold_service_loop_lock_contention":
    Case(
        "Does the node recover from the stop, start and kill loop of the hold service, with lock contention"
        " and 80 hostPort pods?",
        replace(BASE,
                hostport_pods=80,
                lock_contention_loops=64,
                flannel_delay=240,
                chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP)),
    # Load: xtables lock contention and CPU starvation.
    "decaying_lock_contention":
    Case("How fast does the node recover when the lock contention decreases as the pods start (2 hostPort pods)?",
         replace(BASE, hostport_pods=2, lock_contention_loops=64, lock_contention_decays=True)),
    "cpu_hog_heavy_lock_contention":
    Case("Does the node recover when 128 CPU hogs and 200 lock contention loops run?",
         replace(BASE, hostport_pods=80, lock_contention_loops=200, cpu_hog_loops=128)),
    "cpu_hog_heavy_lock_contention_hostport_daemonset":
    Case("The same case, with a hostPort DaemonSet pod on the node: does the node recover?",
         replace(BASE, hostport_pods=80, lock_contention_loops=200, cpu_hog_loops=128, hostport_daemonset=True)),
    # All disruptions in one boot.
    "everything_at_once":
    Case("Does the node recover when all disruptions except the chaos occur in one boot?",
         replace(EVERYTHING, hostport_pods=80)),
    "stop_start_hold_service_loop_under_everything":
    Case(
        "Does the node recover from the stop, start and kill loop of the hold service, with all other"
        " disruptions (8 hostPort pods)?", replace(EVERYTHING,
                                                   hostport_pods=8,
                                                   chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP)),
}
