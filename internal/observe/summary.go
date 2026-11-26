// Package observe turns the JSON lines written by ktest-agent samplers into
// summaries. Raw series stay in the run dir; summaries go to the scenario.
package observe

import (
	"bufio"
	"bytes"
	"encoding/json"
	"math"
	"sort"
)

// Summarize returns the summary of one sampler's records.
func Summarize(sampler string, data []byte) map[string]any {
	records := parse(data)
	switch sampler {
	case "xtables_lock":
		return lockSummary(records)
	case "cni_exec":
		return execSummary(records)
	case "pressure":
		return pressureSummary(records)
	case "kube_proxy":
		return kubeProxySummary(records)
	}
	return map[string]any{"records": len(records)}
}

type record map[string]any

func (r record) num(key string) float64 {
	if v, ok := r[key].(float64); ok {
		return v
	}
	return 0
}

func (r record) str(key string) string {
	if v, ok := r[key].(string); ok {
		return v
	}
	return ""
}

func parse(data []byte) []record {
	var out []record
	scanner := bufio.NewScanner(bytes.NewReader(data))
	scanner.Buffer(make([]byte, 64*1024), 16*1024*1024)
	for scanner.Scan() {
		var r record
		if json.Unmarshal(scanner.Bytes(), &r) == nil {
			out = append(out, r)
		}
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].num("t") < out[j].num("t") })
	return out
}

func round(f float64) float64 {
	return math.Round(f*1000) / 1000
}

// lockSummary treats the records as a step function: each record's state
// holds until the next record.
func lockSummary(records []record) map[string]any {
	held := 0.0
	waiting := 0.0
	maxWaiters := 0.0
	byComm := map[string]float64{}
	waitersByComm := map[string]float64{}
	type hold struct {
		pid       float64
		comm, cmd string
		start     float64
	}
	var current *hold
	longest := map[string]any{}
	longestSeconds := 0.0
	endHold := func(at float64) {
		if current == nil {
			return
		}
		if d := at - current.start; d > longestSeconds {
			longestSeconds = d
			longest = map[string]any{"comm": current.comm, "cmd": current.cmd, "seconds": round(d), "at": round(current.start)}
		}
		current = nil
	}
	for i, r := range records {
		next := r.num("t")
		if i+1 < len(records) {
			next = records[i+1].num("t")
		}
		span := next - r.num("t")
		waiters := r.num("waiters")
		if waiters > maxWaiters {
			maxWaiters = waiters
		}
		if waiters > 0 {
			waiting += span
		}
		if counts, ok := r["waiting"].(map[string]any); ok {
			for comm, n := range counts {
				if f, ok := n.(float64); ok && f > waitersByComm[comm] {
					waitersByComm[comm] = f
				}
			}
		}
		holders, _ := r["holders"].([]any)
		if len(holders) == 0 {
			endHold(r.num("t"))
			continue
		}
		h := record(holders[0].(map[string]any))
		held += span
		byComm[h.str("comm")] += span
		if current == nil || current.pid != h.num("pid") {
			endHold(r.num("t"))
			current = &hold{pid: h.num("pid"), comm: h.str("comm"), cmd: h.str("cmd"), start: r.num("t")}
		}
	}
	if len(records) > 0 {
		endHold(records[len(records)-1].num("t"))
	}
	for k, v := range byComm {
		byComm[k] = round(v)
	}
	return map[string]any{
		"records":             len(records),
		"window":              window(records),
		"held_seconds":        round(held),
		"held_by_comm":        byComm,
		"waiting_seconds":     round(waiting),
		"max_waiters":         maxWaiters,
		"max_waiters_by_comm": waitersByComm,
		"longest_hold":        longest,
	}
}

func window(records []record) map[string]any {
	if len(records) == 0 {
		return nil
	}
	return map[string]any{"from": records[0].num("t"), "to": records[len(records)-1].num("t")}
}

type stats struct {
	values []float64
}

func (s *stats) add(v float64) {
	s.values = append(s.values, v)
}

func (s *stats) summary() map[string]any {
	if len(s.values) == 0 {
		return map[string]any{"count": 0}
	}
	sort.Float64s(s.values)
	total := 0.0
	for _, v := range s.values {
		total += v
	}
	pct := func(p float64) float64 {
		return round(s.values[int(math.Ceil(p*float64(len(s.values))))-1])
	}
	return map[string]any{
		"count": len(s.values),
		"total": round(total),
		"p50":   pct(0.5),
		"p90":   pct(0.9),
		"max":   round(s.values[len(s.values)-1]),
	}
}

// execSummary groups traced processes by program and by CNI command.
func execSummary(records []record) map[string]any {
	byProgram := map[string]*stats{}
	byCNI := map[string]*stats{}
	type edge struct {
		t     float64
		delta int
	}
	var edges []edge
	var longest []record
	method := ""
	lost := 0.0
	var traced []record
	for _, r := range records {
		if m := r.str("method"); m != "" {
			method = m
			continue
		}
		if l := r.num("lost_events"); l > lost {
			lost = l
			continue
		}
		traced = append(traced, r)
	}
	for _, r := range traced {
		program := r.str("program")
		if byProgram[program] == nil {
			byProgram[program] = &stats{}
		}
		byProgram[program].add(r.num("duration"))
		if cmd := r.str("cni_command"); cmd != "" {
			key := program + " " + cmd
			if byCNI[key] == nil {
				byCNI[key] = &stats{}
			}
			byCNI[key].add(r.num("duration"))
		}
		edges = append(edges, edge{r.num("start"), 1}, edge{r.num("end"), -1})
		longest = append(longest, r)
	}
	sort.Slice(edges, func(i, j int) bool {
		if edges[i].t == edges[j].t {
			return edges[i].delta < edges[j].delta
		}
		return edges[i].t < edges[j].t
	})
	concurrent, maxConcurrent := 0, 0
	for _, e := range edges {
		concurrent += e.delta
		if concurrent > maxConcurrent {
			maxConcurrent = concurrent
		}
	}
	sort.Slice(longest, func(i, j int) bool { return longest[i].num("duration") > longest[j].num("duration") })
	if len(longest) > 5 {
		longest = longest[:5]
	}
	programs := map[string]any{}
	for k, s := range byProgram {
		programs[k] = s.summary()
	}
	cni := map[string]any{}
	for k, s := range byCNI {
		cni[k] = s.summary()
	}
	return map[string]any{
		"method":         method,
		"lost_events":    lost,
		"processes":      len(traced),
		"by_program":     programs,
		"by_cni_command": cni,
		"max_concurrent": maxConcurrent,
		"longest":        longest,
	}
}

func pressureSummary(records []record) map[string]any {
	maxes := map[string]float64{}
	for _, r := range records {
		for k, v := range r {
			f, ok := v.(float64)
			if !ok || k == "t" || k == "ts" {
				continue
			}
			if len(k) > 6 && k[len(k)-6:] == "_total" {
				continue
			}
			if f > maxes[k] {
				maxes[k] = f
			}
		}
	}
	return map[string]any{"records": len(records), "window": window(records), "max": maxes}
}

// kubeProxySummary derives syncs during the window from counter deltas.
func kubeProxySummary(records []record) map[string]any {
	var first, last record
	maxSync := 0.0
	unreachable := 0
	var prev record
	for _, r := range records {
		if r.str("error") != "" {
			unreachable++
			continue
		}
		if first == nil {
			first = r
		}
		if prev != nil {
			dc := r.num("syncs") - prev.num("syncs")
			ds := r.num("sync_seconds") - prev.num("sync_seconds")
			if dc > 0 && ds/dc > maxSync {
				maxSync = ds / dc
			}
		}
		prev = r
		last = r
	}
	out := map[string]any{"records": len(records), "unreachable_samples": unreachable}
	if first == nil {
		return out
	}
	out["first_reachable"] = first.num("t")
	out["syncs"] = last.num("syncs") - first.num("syncs")
	out["sync_seconds"] = round(last.num("sync_seconds") - first.num("sync_seconds"))
	out["max_mean_sync_seconds"] = round(maxSync)
	out["restore_failures"] = last.num("restore_failures") - first.num("restore_failures")
	out["last"] = last
	return out
}
