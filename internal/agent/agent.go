// Package agent is the node side of ktest: samplers that write time series to
// files while a scenario runs, and probes that print one JSON document. It
// only uses the standard library and /proc, so the ktest-agent binary stays
// small enough to copy to every node on every boot.
package agent

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"golang.org/x/sys/unix"
)

// clockTicks is USER_HZ, the unit of /proc/<pid>/stat start times. It is 100 on
// every Linux architecture ktest supports.
const clockTicks = 100

// Uptime returns seconds since boot (CLOCK_BOOTTIME, the clock /proc uses).
func Uptime() float64 {
	var ts unix.Timespec
	if err := unix.ClockGettime(unix.CLOCK_BOOTTIME, &ts); err != nil {
		return 0
	}
	return float64(ts.Sec) + float64(ts.Nsec)/1e9
}

// Options configure the samplers.
type Options struct {
	LockFile   string        // xtables_lock: the lock file
	LockEvery  time.Duration // xtables_lock: sampling interval
	ExecEvery  time.Duration // cni_exec: /proc scan interval
	CNIBinDir  string        // cni_exec: every program run from here is traced
	Watch      []string      // cni_exec: extra program names (argv0 basename prefixes) to trace
	MetricsURL string        // kube_proxy: metrics endpoint
}

// DefaultOptions are the sampler defaults.
func DefaultOptions() Options {
	return Options{
		LockFile:   "/run/xtables.lock",
		LockEvery:  100 * time.Millisecond,
		ExecEvery:  50 * time.Millisecond,
		CNIBinDir:  "/opt/cni/bin",
		MetricsURL: "http://127.0.0.1:10249/metrics",
	}
}

// sampler writes records until ctx is done.
type sampler func(ctx context.Context, opts Options, w *Writer) error

var samplers = map[string]sampler{
	"xtables_lock": sampleLock,
	"cni_exec":     sampleExec,
	"pressure":     samplePressure,
	"kube_proxy":   sampleKubeProxy,
}

// Samplers lists the sampler names.
func Samplers() []string {
	names := make([]string, 0, len(samplers))
	for name := range samplers {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

// Writer appends JSON lines to one file; every record gets "t" (seconds since
// boot) and "ts" (unix seconds).
type Writer struct {
	mu sync.Mutex
	f  *os.File
}

func newWriter(path string) (*Writer, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	return &Writer{f: f}, nil
}

// Write stamps and appends one record.
func (w *Writer) Write(rec map[string]any) {
	if _, ok := rec["t"]; !ok {
		rec["t"] = round3(Uptime())
	}
	rec["ts"] = round3(float64(time.Now().UnixNano()) / 1e9)
	data, err := json.Marshal(rec)
	if err != nil {
		return
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	w.f.Write(append(data, '\n'))
}

func (w *Writer) close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.f.Close()
}

// Sample runs the named samplers, each writing <out>/<name>.jsonl, until ctx
// is done. A sampler that fails writes <out>/<name>.error; the others go on.
func Sample(ctx context.Context, out string, names []string, opts Options) error {
	if err := os.MkdirAll(out, 0o700); err != nil {
		return err
	}
	for _, name := range names {
		if _, ok := samplers[name]; !ok {
			return fmt.Errorf("unknown sampler %q (known: %s)", name, strings.Join(Samplers(), ", "))
		}
	}
	bootID, _ := os.ReadFile("/proc/sys/kernel/random/boot_id")
	meta := map[string]any{
		"boot_id":  strings.TrimSpace(string(bootID)),
		"started":  round3(Uptime()),
		"samplers": names,
		"options":  opts,
	}
	if err := writeJSONFile(filepath.Join(out, "meta.json"), meta); err != nil {
		return err
	}
	var wg sync.WaitGroup
	for _, name := range names {
		w, err := newWriter(filepath.Join(out, name+".jsonl"))
		if err != nil {
			return err
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer w.close()
			if err := samplers[name](ctx, opts, w); err != nil && ctx.Err() == nil {
				os.WriteFile(filepath.Join(out, name+".error"), []byte(err.Error()+"\n"), 0o600)
			}
		}()
	}
	wg.Wait()
	meta["stopped"] = round3(Uptime())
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
