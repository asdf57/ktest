//go:build linux

package main

import (
	"context"
	"path/filepath"
	"strings"
)

// The programs that cni_exec traces, in addition to each program that runs from
// the CNI bin directory.
var tracedPrefixes = []string{"iptables", "ip6tables", "nft", "ebtables", "arptables", "xtables"}

type tracked struct {
	start  float64
	record map[string]any
}

// sampleExec traces the CNI plugin and iptables/nft processes. Each traced
// process becomes one record when it exits: start, end, duration, argv, parent,
// and CNI_COMMAND/CNI_CONTAINERID for CNI plugins. The first record names the
// method. "proc_connector" uses the exec and exit events of the kernel, and its
// times are exact. If the kernel refuses the connector, the method is "poll"
// (/proc scans). A poll can miss a process that is shorter than the scan
// interval, and its times are multiples of the interval.
func sampleExec(ctx context.Context, w *Writer) error {
	pc, err := openProcConnector()
	if err == nil {
		w.Write(map[string]any{"method": "proc_connector"})
		return traceWithConnector(ctx, pc, w)
	}
	w.Write(map[string]any{"method": "poll", "interval": execEvery.Seconds(), "reason": err.Error()})
	return pollExec(ctx, w)
}

func pollExec(ctx context.Context, w *Writer) error {
	seen := map[int]bool{} // the pids that a scan examined
	live := map[int]*tracked{}
	every(ctx, execEvery, func() {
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
			seen[pid] = true
			argv := cmdline(pid, 600)
			if len(argv) == 0 {
				continue // a kernel thread, or the process ended
			}
			if !traced(argv[0], st.comm, cniBinDir, tracedPrefixes) {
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
			if strings.HasPrefix(argv[0], cniBinDir) {
				addCNIEnv(rec, pid)
			}
			live[pid] = &tracked{start: st.start, record: rec}
		}
		for pid := range seen {
			if current[pid] {
				continue
			}
			delete(seen, pid)
			if t, ok := live[pid]; ok {
				finishTracked(w, t, now, false)
				delete(live, pid)
			}
		}
	})
	now := Uptime()
	for _, t := range live {
		finishTracked(w, t, now, true)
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

// addCNIEnv adds the CNI command and the short container ID of a CNI plugin
// process to its record.
func addCNIEnv(rec map[string]any, pid int) {
	env := environValues(pid, "CNI_COMMAND", "CNI_CONTAINERID")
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
