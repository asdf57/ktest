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
// (/proc scans). A scan finds each traced process that runs its program at the
// time of the scan. Thus a poll can miss a process that runs for less than the
// scan interval. The start is the fork time, and the end is a multiple of the interval.
func sampleExec(ctx context.Context, w *Writer) error {
	pc, err := openProcConnector()
	if err == nil {
		w.Write(map[string]any{"method": "proc_connector"})
		return traceWithConnector(ctx, pc, w)
	}
	w.Write(map[string]any{"method": "poll", "interval": execEvery.Seconds(), "reason": err.Error()})
	return pollExec(ctx, w)
}

// procKey names one process. The start time makes a reused pid a new process.
type procKey struct {
	pid   int
	start float64
}

// poller has the state of the /proc scans of cni_exec.
type poller struct {
	seen map[procKey]string   // the comm of each examined process that the agent does not trace
	live map[procKey]*tracked // the traced processes that run
}

func pollExec(ctx context.Context, w *Writer) error {
	p := &poller{seen: map[procKey]string{}, live: map[procKey]*tracked{}}
	every(ctx, execEvery, func() { p.scan(w, readStats(), Uptime()) })
	now := Uptime()
	for _, t := range p.live {
		finishTracked(w, t, now, true)
	}
	return nil
}

// scan examines the processes of one /proc scan. Between fork and exec, a process
// has the comm and the command line of its parent. Thus scan examines a process
// again when its comm changes, and the record of the new program replaces the
// earlier record. A traced process that is not in the scan ended.
func (p *poller) scan(w *Writer, stats map[int]procStat, now float64) {
	current := map[procKey]bool{}
	for pid, st := range stats {
		key := procKey{pid, st.start}
		current[key] = true
		if t, ok := p.live[key]; ok && t.record["comm"] == st.comm {
			continue
		}
		if c, ok := p.seen[key]; ok && c == st.comm {
			continue
		}
		delete(p.live, key)
		delete(p.seen, key)
		rec, known := examine(pid, st, now)
		if rec != nil {
			p.live[key] = &tracked{start: st.start, record: rec}
		} else if known {
			p.seen[key] = st.comm
		}
	}
	for key := range p.seen {
		if !current[key] {
			delete(p.seen, key)
		}
	}
	for key, t := range p.live {
		if !current[key] {
			finishTracked(w, t, now, false)
			delete(p.live, key)
		}
	}
}

// examine returns the record of a process that cni_exec traces, or nil for
// another process. known is false if the command line is empty: an exec that is
// not complete, or a process that ended. A kernel thread (a child of kthreadd,
// pid 2) is known.
func examine(pid int, st procStat, now float64) (rec map[string]any, known bool) {
	argv := cmdline(pid, 600)
	if len(argv) == 0 {
		return nil, pid == 2 || st.ppid == 2
	}
	if !traced(argv[0], st.comm, cniBinDir, tracedPrefixes) {
		return nil, true
	}
	rec = map[string]any{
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
	return rec, true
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
