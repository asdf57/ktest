#!/usr/bin/env bash
# cni-trace-summary.sh <label>: port of lab-data/cni-trace-summary.sh, run ON the node (ktest reads the
# exec_trace output of the current boot directly instead of from the collected tarball; the awk is unchanged).
# Reports what ran before and after Flannel wrote subnet.env: multus and portmap execs, iptables commands by parent.
set -uo pipefail
L=$1
cat "/var/log/homelab-runs/$(cat /proc/sys/kernel/random/boot_id)/cni-trace.txt" 2>/dev/null | awk -v label="$L" '
  function ts(   i) { for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+\.[0-9]+:$/) return $i + 0; return -1 }
  /tracing_mark_write: FLANNEL_READY/ { ready = ts(); next }
  /sched_process_fork:/ {
      split($0, a, "child_pid="); cp = a[2] + 0
      pc = $0; sub(/.*sched_process_fork: comm=/, "", pc); sub(/ .*/, "", pc); parent[cp] = pc; next }
  /sched_process_exec:/ {
      t = ts(); f = $0; sub(/.*filename=/, "", f); sub(/ .*/, "", f); n = split(f, b, "/"); base = b[n]
      p = $0; sub(/.* pid=/, "", p); p = p + 0
      # Before the first CNI request (first multus exec) the real plugin is only run by the script, checking its gate.
      if (base == "portmap.real") { gated = 1; ev[++m] = t (seen_multus ? " portmap-real" : " portmap-real(script-check)"); next }
      if (base == "multus") seen_multus = 1
      if (base == "multus" || base == "portmap") { ev[++m] = t " " base; next }
      who = (p in parent) ? parent[p] : "other"; if (who == "portmap.real") who = "portmap"
      ev[++m] = t " iptables<-" who; next }
  END {
      if (!ready) { print label ": NO FLANNEL_READY marker in trace (invalid)"; exit 1 }
      for (i = 1; i <= m; i++) { split(ev[i], e, " "); k = (e[1] < ready ? "before" : "after"); c[k, e[2]]++; names[e[2]] = 1
          if (!(e[2] in first)) first[e[2]] = e[1] }
      printf "%s: Flannel ready at %.3fs (monotonic)\n", label, ready
      for (nme in names) printf "  %-22s before ready: %5d   after: %6d   first at %.3fs (%+.3fs vs ready)\n", nme, c["before", nme], c["after", nme], first[nme], first[nme] - ready
      if (gated) printf "  (node-local gate: \"portmap\" = the gate stub answering, \"portmap-real\" = the real plugin)\n"
      printf "  VERDICT: CNI iptables commands before Flannel ready = %d; portmap runs before ready = %d\n", c["before", "iptables<-portmap"], gated ? c["before", "portmap-real"] : c["before", "portmap"] }'
