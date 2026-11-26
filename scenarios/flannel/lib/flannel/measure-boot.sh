# Read-only, run as root on the node after it settles. Times are seconds since boot.
btime=$(awk '/^btime/{print $2}' /proc/stat)
kubelet_us=$(systemctl show kubelet -p ExecMainStartTimestampMonotonic --value)
since_boot() { echo $(( $1 - btime )); }
kubelet=$((kubelet_us / 1000000))
subnet=$(since_boot "$(stat -c %Y /run/flannel/subnet.env)")
echo "cgroup:          $(stat -fc %T /sys/fs/cgroup)"
echo "iptables:        $(/usr/sbin/iptables --version)"
echo "kubelet start:   ${kubelet}s"
echo "subnet.env:      ${subnet}s"
echo "FLANNEL STARTUP: $((subnet - kubelet))s after kubelet"
python3 - "$btime" <<'PY'
import re, sys, urllib.request
btime = int(sys.argv[1])
m = urllib.request.urlopen('http://127.0.0.1:10249/metrics').read().decode()
def val(pattern):
    for line in m.splitlines():
        if re.match(pattern, line):
            return float(line.split()[-1])
start = val(r'process_start_time_seconds ')
count = val(r'kubeproxy_sync_full_proxy_rules_duration_seconds_count\{ip_family="IPv4"') or val(r'kubeproxy_sync_proxy_rules_duration_seconds_count ')
total = val(r'kubeproxy_sync_full_proxy_rules_duration_seconds_sum\{ip_family="IPv4"') or val(r'kubeproxy_sync_proxy_rules_duration_seconds_sum ')
print(f"kube-proxy start: {start - btime:.0f}s")
print(f"kube-proxy syncs (all full on 1.23): {count:.0f}, total {total:.0f}s, mean {total / count:.1f}s")
PY
echo "gate journal:"; journalctl -b -u flannel-first -o short-monotonic --no-pager 2>/dev/null | grep flannel-first: || echo "  (gate not installed)"
# CNI DEL swarm before Flannel was ready: sandbox teardowns in the boot journal,
# split at the moment subnet.env was written (seconds since boot).
journalctl -b -u containerd -o short-monotonic --no-pager 2>/dev/null | awk -v ready="$subnet" '
  /StopPodSandbox for/ && !/returns/ { line = $0; sub(/^\[ */, "", line); t = line + 0; if (t <= ready) before++; else after++ }
  /TearDown network for sandbox/    { line = $0; sub(/^\[ */, "", line); t = line + 0; if (t <= ready) tdb++; else tda++ }
  END { printf "CNI DEL (StopPodSandbox): %d before flannel ready, %d after; network teardowns: %d before, %d after\n", before, after, tdb, tda }'
# containerd 1.4 logs failed sandbox network teardowns (CNI DEL) itself, with the reason.
journalctl -b -u containerd -o short-monotonic --no-pager 2>/dev/null | awk -v ready="$subnet" '
  /Failed to destroy network for sandbox/ { line = $0; sub(/^\[ */, "", line); t = line + 0; if (t <= ready) b++; else a++
    r = $0; sub(/.*error="/, "", r); sub(/".*/, "", r); sub(/: Get .*/, "", r); reasons[substr(r, 1, 70)]++ }
  END { printf "containerd failed CNI DELs: %d before flannel ready, %d after\n", b, a; for (k in reasons) printf "  %4d %s\n", reasons[k], k }'
# Flannel's own iptables phase from its pod log: rule setup start -> subnet.env written.
log=$(ls -t /var/log/pods/kube-flannel_*/kube-flannel/*.log 2>/dev/null | head -1)
[ -n "$log" ] && awk '/trying to recycle old iptables rules|Setting up masking rules|Wrote subnet file/ { print "flannel: " substr($1, 12, 12) " " substr($0, index($0, "]") + 2) }' "$log" | cut -c1-110
# Prod-flow extras: teardown failures, and the wipe/prefetch boot units.
echo "kubelet KillPodSandbox errors: $(journalctl -b -u kubelet --no-pager -o cat | grep -c 'KillPodSandbox')  'failed to destroy network': $(journalctl -b -u kubelet --no-pager -o cat | grep -c 'failed to destroy network')"
for u in homelab-containerd-wipe homelab-flannel-prefetch; do
  s=$(systemctl show $u -p ExecMainStartTimestampMonotonic --value 2>/dev/null); e=$(systemctl show $u -p ExecMainExitTimestampMonotonic --value 2>/dev/null)
  [ -n "$s" ] && [ "$s" != 0 ] && echo "$u: $((s / 1000000))s -> $((e / 1000000))s after boot"
done
# Shutdown drain (previous boot) and boot uncordon (this boot).
echo "shutdown drain (previous boot): $(journalctl -b -1 -u homelab-node-drain --no-pager -o cat 2>/dev/null | grep -c 'evicting pod') evictions; $(journalctl -b -1 -u homelab-node-drain --no-pager -o cat 2>/dev/null | grep -E 'drained|error|Error' | tail -1 | cut -c1-120)"
u=$(systemctl show homelab-node-uncordon -p ExecMainExitTimestampMonotonic --value 2>/dev/null); [ -n "$u" ] && [ "$u" != 0 ] && echo "uncordon done: $((u / 1000000))s after boot"
# Lock sampler: time each source held the xtables lock between kubelet start and
# subnet.env, and over the whole sampled window (10 min).
L=/var/log/homelab-lock-samples.log
[ -s $L ] && awk -v k="$kubelet" -v r="$subnet" '
  # Each sample covers the time until the next one (the loop is ~0.15 s, not 0.1 s).
  NR > 1 { d = $1 - pt; if (po != "none") { if (pt >= k && pt <= r) pre[po] += d; all[po] += d } }
  { split($2, h, "/"); po = h[1]; pt = $1; if ($3 > q) q = $3 }
  END { printf "lock held kubelet->flannel-ready:"; for (o in pre) printf " %s=%.1fs", o, pre[o]
        printf "\nlock held whole sample window:"; for (o in all) printf " %s=%.1fs", o, all[o]
        printf "\nmax queued iptables processes: %d\n", q }' $L
# Prod startup guard (if installed): its own timeline from syslog, seconds since boot.
if journalctl -b -t kube-flannel-startup --no-pager -q -n 1 >/dev/null 2>&1 && [ -n "$(journalctl -b -t kube-flannel-startup --no-pager -q -n 1)" ]; then
  journalctl -b -t kube-flannel-startup -o short-monotonic --no-pager | awk '
    { line = $0; sub(/^\[ */, "", line); t = line + 0 }
    /Tracking kube-flannel container/ && !first { first = t }
    /killing [0-9]+ iptables/            { kp++ }
    /^.*killed [0-9]+ /                  { match($0, /killed [0-9]+/); k += substr($0, RSTART + 7, RLENGTH - 7) }
    /Removing kube-flannel container/    { rm++ }
    /OK: kube-flannel .* is ready/       { ok = t }
    /Killing off rules/                  { s2++ }
    /we can exit now|Giving up/          { end = t; how = $0 }
    END { printf "guard: tracked flannel at %ss, ready seen at %ss, stage-1 kill passes %d (killed %d procs total), flannel containers removed %d, stage-2 kill passes %d, ended at %ss\n", first, ok, kp, k, rm, s2, end }'
fi
