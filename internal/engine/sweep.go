package engine

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"text/tabwriter"
	"time"
)

// SweepOptions for `ktest sweep`.
type SweepOptions struct {
	SitePath  string
	Scenarios []string
	Sets      []string // applied to every scenario that declares the param
	Repeat    int
	Resume    string // an existing sweep dir to continue
	Yes       bool
	Out       io.Writer
}

// SweepEntry is one line of trials.jsonl.
type SweepEntry struct {
	Index    int    `json:"index"`
	Scenario string `json:"scenario"`
	Repeat   int    `json:"repeat"`
	RunDir   string `json:"run_dir"`
	Status   string `json:"status"`
	Exit     int    `json:"exit"`
	Finished string `json:"finished"`
}

// Sweep runs every scenario Repeat times, interleaved (all scenarios once,
// then all again) so drift over hours does not favour one of them. Finished
// (passed or failed) entries of a resumed sweep are skipped; errored ones run again. It stops when a run leaves cleanup
// incomplete: the cluster may be changed and later runs would not be valid.
func Sweep(ctx context.Context, opts SweepOptions) (int, error) {
	if opts.Repeat < 1 {
		opts.Repeat = 1
	}
	env, err := LoadEnv(ctx, opts.SitePath, opts.Out)
	if err != nil {
		return 2, err
	}
	dir := opts.Resume
	if dir == "" {
		dir = filepath.Join(env.Site.Results.Dir, "sweep-"+time.Now().UTC().Format("20060102T150405Z"))
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return 2, err
	}
	ledger := filepath.Join(dir, "trials.jsonl")
	done := map[int]SweepEntry{}
	for _, e := range readLedger(ledger) {
		// Only finished runs count as done: an error (e.g. the node could not be rebooted) or an incomplete
		// cleanup produced no result, so a resumed sweep runs that entry again.
		if e.Status == statusPassed || e.Status == statusFailed {
			done[e.Index] = e
		}
	}
	type item struct {
		scenario string
		meta     Meta
		params   map[string]any
	}
	var items []item
	for _, sc := range opts.Scenarios {
		abs, err := filepath.Abs(sc)
		if err != nil {
			return 2, err
		}
		meta, err := Describe(ctx, abs)
		if err != nil {
			return 2, err
		}
		var sets []string
		for _, kv := range opts.Sets {
			key, _, _ := strings.Cut(kv, "=")
			if _, ok := meta.Params[key]; ok {
				sets = append(sets, kv)
			}
		}
		params, err := ResolveParams(meta, sets)
		if err != nil {
			return 2, fmt.Errorf("%s: %w", sc, err)
		}
		items = append(items, item{abs, meta, params})
	}
	total := len(items) * opts.Repeat
	fmt.Fprintf(opts.Out, "sweep %s: %d scenarios x %d = %d runs (%d already done)\n", dir, len(items), opts.Repeat, total, len(done))
	worst := 0
	for r := 1; r <= opts.Repeat; r++ {
		for i, it := range items {
			index := (r-1)*len(items) + i
			if _, ok := done[index]; ok {
				continue
			}
			if ctx.Err() != nil {
				return 2, ctx.Err()
			}
			fmt.Fprintf(opts.Out, "\n=== sweep %d/%d: %s (repeat %d)\n", index+1, total, it.meta.Name, r)
			code, runDir, err := runScenario(ctx, env, it.scenario, it.meta, it.params, Options{SitePath: opts.SitePath, Scenario: it.scenario, Yes: opts.Yes, Out: opts.Out})
			if err != nil {
				return 2, err
			}
			status := map[int]string{0: statusPassed, 1: statusFailed, 2: statusError, 3: statusIncomplete}[code]
			entry := SweepEntry{Index: index, Scenario: it.scenario, Repeat: r, RunDir: runDir, Status: status, Exit: code, Finished: time.Now().UTC().Format(time.RFC3339)}
			if err := appendLedger(ledger, entry); err != nil {
				return 2, err
			}
			if code > worst {
				worst = code
			}
			if healthBroken(runDir) {
				fmt.Fprintf(opts.Out, "sweep stopped: the system is unhealthy after %s (a health recipe could not fix it); fix it, check with `ktest health`, then resume with --resume %s\n", it.meta.Name, dir)
				return 2, nil
			}
			if interrupted.Load() {
				fmt.Fprintf(opts.Out, "sweep interrupted after %s; continue with: ktest sweep ... --resume %s\n", it.meta.Name, dir)
				return 2, nil
			}
			if code == 3 {
				fmt.Fprintf(opts.Out, "sweep stopped: %s left cleanup incomplete (ktest recover %s)\n", it.meta.Name, runDir)
				return 3, nil
			}
		}
	}
	fmt.Fprintf(opts.Out, "\nsweep done: %s (compare: ktest compare %s)\n", dir, dir)
	return worst, nil
}

func readLedger(path string) []SweepEntry {
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	var out []SweepEntry
	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		var e SweepEntry
		if json.Unmarshal(scanner.Bytes(), &e) == nil {
			out = append(out, e)
		}
	}
	return out
}

func appendLedger(path string, e SweepEntry) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	data, err := json.Marshal(e)
	if err != nil {
		return err
	}
	_, err = f.Write(append(data, '\n'))
	return err
}

// Compare prints, per scenario, the statuses and each metric's median, min and
// max over its runs. The argument is a sweep dir or run dirs.
func Compare(paths []string, out io.Writer) error {
	runs := map[string][]string{} // scenario name -> run dirs
	var order []string
	add := func(name, dir string) {
		if _, ok := runs[name]; !ok {
			order = append(order, name)
		}
		runs[name] = append(runs[name], dir)
	}
	for _, p := range paths {
		if entries := readLedger(filepath.Join(p, "trials.jsonl")); entries != nil {
			for _, e := range entries {
				add(strings.TrimSuffix(filepath.Base(e.Scenario), ".py"), e.RunDir)
			}
			continue
		}
		var info struct {
			Meta Meta `json:"meta"`
		}
		data, err := os.ReadFile(filepath.Join(p, "run.json"))
		if err != nil {
			return fmt.Errorf("%s: not a sweep or run dir", p)
		}
		json.Unmarshal(data, &info)
		add(info.Meta.Name, p)
	}
	w := tabwriter.NewWriter(out, 0, 4, 2, ' ', 0)
	defer w.Flush()
	for _, name := range order {
		values := map[string][]float64{}
		statuses := map[string]int{}
		for _, dir := range runs[name] {
			var v Verdicts
			if data, err := os.ReadFile(filepath.Join(dir, "verdicts.json")); err == nil {
				json.Unmarshal(data, &v)
			}
			statuses[v.Status]++
			var metrics []Metric
			if data, err := os.ReadFile(filepath.Join(dir, "metrics.json")); err == nil {
				json.Unmarshal(data, &metrics)
			}
			for _, m := range metrics {
				values[m.Name] = append(values[m.Name], m.Value)
			}
		}
		var st []string
		for k, n := range statuses {
			st = append(st, fmt.Sprintf("%s=%d", k, n))
		}
		sort.Strings(st)
		fmt.Fprintf(w, "%s\t%d runs\t%s\t\t\n", name, len(runs[name]), strings.Join(st, " "))
		names := make([]string, 0, len(values))
		for k := range values {
			names = append(names, k)
		}
		sort.Strings(names)
		for _, k := range names {
			v := values[k]
			sort.Float64s(v)
			fmt.Fprintf(w, "  %s\tmedian %.1f\tmin %.1f\tmax %.1f\tn=%d\n", k, v[len(v)/2], v[0], v[len(v)-1], len(v))
		}
	}
	return nil
}

func healthBroken(runDir string) bool {
	var v Verdicts
	data, err := os.ReadFile(filepath.Join(runDir, "verdicts.json"))
	if err != nil {
		return false
	}
	if json.Unmarshal(data, &v) != nil {
		return false
	}
	return v.HealthBroken
}
