//go:build linux

package main

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"golang.org/x/sys/unix"
)

// clockTicks is USER_HZ, the unit of the start times in /proc/<pid>/stat. It is
// 100 on each Linux architecture that ktest supports.
const clockTicks = 100

// Uptime returns the seconds since the boot (CLOCK_BOOTTIME, the clock that /proc uses).
func Uptime() float64 {
	var ts unix.Timespec
	if err := unix.ClockGettime(unix.CLOCK_BOOTTIME, &ts); err != nil {
		return 0
	}
	return float64(ts.Sec) + float64(ts.Nsec)/1e9
}

// The sampler settings.
const (
	lockFile   = "/run/xtables.lock"              // xtables_lock: the lock file
	lockEvery  = 100 * time.Millisecond           // xtables_lock: the sample interval
	execEvery  = 50 * time.Millisecond            // cni_exec: the /proc scan interval
	cniBinDir  = "/opt/cni/bin/"                  // cni_exec: the agent traces each program that runs from this directory
	metricsURL = "http://127.0.0.1:10249/metrics" // kube_proxy: the metrics endpoint
)

// sampler writes the records until ctx is done.
type sampler func(ctx context.Context, w *Writer) error

var samplers = map[string]sampler{
	"xtables_lock": sampleLock,
	"cni_exec":     sampleExec,
	"pressure":     samplePressure,
	"kube_proxy":   sampleKubeProxy,
	"procs":        sampleProcs,
}

// Writer appends JSON lines to one file. Each record gets "t" (the seconds since
// the boot) and "ts" (unix seconds). When the next record does not fit in max
// bytes, the writer sets full and drops that record and all later records. When
// a write fails, the writer keeps the error and drops all later records.
type Writer struct {
	mu      sync.Mutex
	f       *os.File
	max     int64
	written int64
	full    bool
	err     error
}

func newWriter(path string, max int64) (*Writer, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err != nil {
		f.Close()
		return nil, err
	}
	return &Writer{f: f, max: max, written: info.Size()}, nil
}

// Write adds the time fields to one record and appends it.
func (w *Writer) Write(rec map[string]any) {
	if _, ok := rec["t"]; !ok {
		rec["t"] = round3(Uptime())
	}
	rec["ts"] = round3(float64(time.Now().UnixNano()) / 1e9)
	data, err := json.Marshal(rec)
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.full || w.err != nil {
		return
	}
	if err != nil {
		w.err = err
		return
	}
	if w.written+int64(len(data))+1 > w.max {
		w.full = true
		return
	}
	n, err := w.f.Write(append(data, '\n'))
	w.written += int64(n)
	if err != nil {
		w.err = err
	}
}

// isFull reports whether the writer dropped records because the file has max bytes.
func (w *Writer) isFull() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.full
}

// writeErr returns the first error of a write, or nil.
func (w *Writer) writeErr() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.err
}

func (w *Writer) close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.f.Close()
}

// Sample runs the named samplers until ctx is done. Each sampler writes
// <out>/<name>.jsonl, at most maxBytes. When a sampler or a write fails, the
// agent writes <out>/<name>.error. The other samplers continue.
func Sample(ctx context.Context, out string, names []string, maxBytes int64) error {
	if err := os.MkdirAll(out, 0o700); err != nil {
		return err
	}
	for _, name := range names {
		if _, ok := samplers[name]; !ok {
			return fmt.Errorf("unknown sampler %q (known: %s)", name, strings.Join(slices.Sorted(maps.Keys(samplers)), ", "))
		}
	}
	bootID, _ := os.ReadFile("/proc/sys/kernel/random/boot_id")
	meta := map[string]any{
		"boot_id":    strings.TrimSpace(string(bootID)),
		"started":    round3(Uptime()),
		"started_ts": round3(float64(time.Now().UnixNano()) / 1e9),
		"samplers":   names,
	}
	if err := writeJSONFile(filepath.Join(out, "meta.json"), meta); err != nil {
		return err
	}
	var wg sync.WaitGroup
	writers := map[string]*Writer{}
	for _, name := range names {
		w, err := newWriter(filepath.Join(out, name+".jsonl"), maxBytes)
		if err != nil {
			return err
		}
		writers[name] = w
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer w.close()
			err := samplers[name](ctx, w)
			if ctx.Err() != nil {
				err = nil // the stop of the samplers can interrupt a read
			}
			if err == nil {
				err = w.writeErr()
			}
			if err != nil {
				writeError(filepath.Join(out, name+".error"), name, err)
			}
		}()
	}
	wg.Wait()
	meta["stopped"] = round3(Uptime())
	full := []string{}
	for _, name := range names {
		if writers[name].isFull() {
			full = append(full, name)
		}
	}
	if len(full) > 0 {
		meta["full"] = full
	}
	return writeJSONFile(filepath.Join(out, "meta.json"), meta)
}

// every calls fn at each interval until ctx is done.
func every(ctx context.Context, interval time.Duration, fn func()) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	fn()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			fn()
		}
	}
}

// writeError writes the error of a sampler to path, and to stderr (the journal of the unit).
func writeError(path, name string, err error) {
	fmt.Fprintf(os.Stderr, "ktest-agent: %s: %v\n", name, err)
	if werr := os.WriteFile(path, []byte(err.Error()+"\n"), 0o600); werr != nil {
		fmt.Fprintf(os.Stderr, "ktest-agent: %s: %v\n", name, werr)
	}
}

func writeJSONFile(path string, v any) error {
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(data, '\n'), 0o600)
}

func round3(f float64) float64 {
	return float64(int64(f*1000+0.5)) / 1000
}
