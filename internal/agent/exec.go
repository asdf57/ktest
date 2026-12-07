//go:build linux

package agent

import (
	"context"
	"path/filepath"
	"strings"
)

// Programs traced by cni_exec besides everything run from the CNI bin dir.
var tracedPrefixes = []string{"iptables", "ip6tables", "nft", "ebtables", "arptables", "xtables"}

type tracked struct {
	pid    int
	start  float64
	record map[string]any
}

// sampleExec traces CNI plugin and iptables/nft processes. Each traced process
// becomes one record when it exits: start, end, duration, argv, parent, and
// CNI_COMMAND/CNI_CONTAINERID for CNI plugins. The first record names the
// method: "proc_connector" (kernel exec/exit events, exact) or, where the
// kernel refuses it, "poll" (/proc scans: processes shorter than the scan
// interval can be missed and times are quantized to it).
func sampleExec(ctx context.Context, opts Options, w *Writer) error {
	pc, err := openProcConnector()
	if err == nil {
		w.Write(map[string]any{"method": "proc_connector"})
		return traceWithConnector(ctx, pc, opts, w)
	}
	w.Write(map[string]any{"method": "poll", "interval": opts.ExecEvery.Seconds(), "reason": err.Error()})
	return pollExec(ctx, opts, w)
}

func pollExec(ctx context.Context, opts Options, w *Writer) error {
	seen := map[int]float64{} // pid -> start time, to tell a reused pid from the same process
	live := map[int]*tracked{}
	cniDir := strings.TrimRight(opts.CNIBinDir, "/") + "/"
	prefixes := append(append([]string{}, tracedPrefixes...), opts.Watch...)
	finish := func(t *tracked, end float64, running bool) {
		finishTracked(w, t, end, running)
	}
	every(ctx, opts.ExecEvery, func() {
		now := Uptime()
		current := map[int]bool{}
		for _, pid := range pids() {
			current[pid] = true
			if _, ok := seen[pid]; ok {
				continue
			}
			st, ok := readStat(pid)
			if !ok {
				continue
			}
			seen[pid] = st.start
			argv := cmdline(pid, 600)
			if len(argv) == 0 {
				continue // kernel thread or already gone
			}
			if !traced(argv[0], st.comm, cniDir, prefixes) {
				continue
			}
			rec := map[string]any{
				"pid":        pid,
				"comm":       st.comm,
				"program":    filepath.Base(argv[0]),
				"args":       strings.Join(argv[1:], " "),
				"parent":     comm(st.ppid),
				"parent_pid": st.ppid,
				"seen_after": round3(now - st.start),
			}
			if strings.HasPrefix(argv[0], cniDir) {
				env := environValues(pid, "CNI_COMMAND", "CNI_CONTAINERID", "CNI_IFNAME")
				if env["CNI_COMMAND"] != "" {
					rec["cni_command"] = env["CNI_COMMAND"]
				}
				if id := env["CNI_CONTAINERID"]; id != "" {
					if len(id) > 12 {
						id = id[:12]
					}
					rec["container"] = id
				}
			}
			live[pid] = &tracked{pid: pid, start: st.start, record: rec}
		}
		for pid := range seen {
			if current[pid] {
				continue
			}
			delete(seen, pid)
			if t, ok := live[pid]; ok {
				finish(t, now, false)
				delete(live, pid)
			}
		}
	})
	now := Uptime()
	for _, t := range live {
		finish(t, now, true)
	}
	return nil
}

func traced(argv0, comm, cniDir string, prefixes []string) bool {
	if strings.HasPrefix(argv0, cniDir) {
		return true
	}
	base := filepath.Base(argv0)
	for _, p := range prefixes {
		if strings.HasPrefix(base, p) || strings.HasPrefix(comm, p) {
			return true
		}
	}
	return false
}
