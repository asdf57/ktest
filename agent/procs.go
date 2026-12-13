//go:build linux

package main

import (
	"context"
	"maps"
	"os"
	"strings"
	"time"
)

// procsEvery is the interval of the procs sampler.
const procsEvery = 100 * time.Millisecond

// procCounts is one sample of the traced processes, by comm.
type procCounts struct {
	Count    map[string]int     `json:"count"`     // processes
	Orphaned map[string]int     `json:"orphaned"`  // processes whose parent is 1 (the original parent ended)
	Oldest   map[string]float64 `json:"oldest"`    // the age of the oldest process, in seconds
	ByParent map[string]int     `json:"by_parent"` // processes by "comm<-parent comm"
}

func (c procCounts) equal(o procCounts) bool {
	return maps.Equal(c.Count, o.Count) && maps.Equal(c.Orphaned, o.Orphaned) && maps.Equal(c.ByParent, o.ByParent)
}

// countProcs counts the traced processes in one scan of /proc.
func countProcs(stats map[int]procStat, now float64, traced func(comm string) bool) procCounts {
	c := procCounts{Count: map[string]int{}, Orphaned: map[string]int{}, Oldest: map[string]float64{}, ByParent: map[string]int{}}
	for _, st := range stats {
		if !traced(st.comm) {
			continue
		}
		c.Count[st.comm]++
		if st.ppid == 1 {
			c.Orphaned[st.comm]++
		}
		if age := round3(now - st.start); age > c.Oldest[st.comm] {
			c.Oldest[st.comm] = age
		}
		if parent, ok := stats[st.ppid]; ok {
			c.ByParent[st.comm+"<-"+parent.comm]++
		}
	}
	return c
}

// cniPrograms returns the names in the CNI bin directory. The comm of a process is at most 15 bytes.
func cniPrograms() map[string]bool {
	names := map[string]bool{}
	entries, _ := os.ReadDir(cniBinDir)
	for _, e := range entries {
		name := e.Name()
		if len(name) > 15 {
			name = name[:15]
		}
		names[name] = true
	}
	return names
}

// sampleProcs counts the CNI plugin and iptables/nft processes (the programs
// that cni_exec traces) each 100 ms. It records the number that run, the number
// that lost their parent, the age of the oldest, and their parents. It writes a
// record when the counts change, and at least once a second.
func sampleProcs(ctx context.Context, w *Writer) error {
	cni := cniPrograms()
	refreshed := time.Now()
	traced := func(comm string) bool {
		if cni[comm] {
			return true
		}
		for _, p := range tracedPrefixes {
			if strings.HasPrefix(comm, p) {
				return true
			}
		}
		return false
	}
	var last procCounts
	written := time.Time{}
	every(ctx, procsEvery, func() {
		if time.Since(refreshed) > 10*time.Second {
			cni = cniPrograms()
			refreshed = time.Now()
		}
		stats := map[int]procStat{}
		for _, pid := range pids() {
			if st, ok := readStat(pid); ok {
				stats[pid] = st
			}
		}
		c := countProcs(stats, Uptime(), traced)
		if written.IsZero() || !c.equal(last) || time.Since(written) >= time.Second {
			w.Write(map[string]any{"count": c.Count, "orphaned": c.Orphaned, "oldest": c.Oldest, "by_parent": c.ByParent})
			last = c
			written = time.Now()
		}
	})
	return nil
}
