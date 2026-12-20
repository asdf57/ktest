//go:build linux

package main

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"math"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

// samplePressure records PSI (cpu/memory/io, "some" and "full": avg10 and total)
// and the load average each second.
func samplePressure(ctx context.Context, w *Writer) error {
	if _, err := os.Stat("/proc/pressure/cpu"); err != nil {
		return fmt.Errorf("no PSI on this kernel: %w", err)
	}
	every(ctx, time.Second, func() {
		rec := map[string]any{}
		for _, resource := range []string{"cpu", "memory", "io"} {
			data, err := os.ReadFile("/proc/pressure/" + resource)
			if err != nil {
				continue
			}
			for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
				fields := strings.Fields(line)
				if len(fields) < 5 {
					continue
				}
				kind := fields[0] // some | full
				for _, kv := range fields[1:] {
					key, value, ok := strings.Cut(kv, "=")
					if !ok || (key != "avg10" && key != "total") {
						continue
					}
					f, err := strconv.ParseFloat(value, 64)
					if err == nil {
						rec[resource+"_"+kind+"_"+key] = f
					}
				}
			}
		}
		if data, err := os.ReadFile("/proc/loadavg"); err == nil {
			fields := strings.Fields(string(data))
			if len(fields) >= 4 {
				load, _ := strconv.ParseFloat(fields[0], 64)
				rec["load1"] = load
				rec["runnable"] = fields[3]
			}
		}
		w.Write(rec)
	})
	return nil
}

// The kube-proxy metrics that the agent records. The agent adds the values of
// one name with different labels.
var kubeProxyMetrics = map[string]string{
	"kubeproxy_sync_proxy_rules_duration_seconds_count":          "syncs",
	"kubeproxy_sync_proxy_rules_duration_seconds_sum":            "sync_seconds",
	"kubeproxy_sync_full_proxy_rules_duration_seconds_count":     "full_syncs",
	"kubeproxy_sync_full_proxy_rules_duration_seconds_sum":       "full_sync_seconds",
	"kubeproxy_sync_partial_proxy_rules_duration_seconds_count":  "partial_syncs",
	"kubeproxy_sync_partial_proxy_rules_duration_seconds_sum":    "partial_sync_seconds",
	"kubeproxy_sync_proxy_rules_last_timestamp_seconds":          "last_sync_timestamp",
	"kubeproxy_sync_proxy_rules_iptables_restore_failures_total": "restore_failures",
	"kubeproxy_sync_proxy_rules_iptables_total":                  "iptables_rules",
	"kubeproxy_sync_proxy_rules_endpoint_changes_pending":        "endpoint_changes_pending",
	"kubeproxy_sync_proxy_rules_service_changes_pending":         "service_changes_pending",
}

// parseMetrics gets the recorded kube-proxy metrics from the Prometheus text.
func parseMetrics(r io.Reader) map[string]float64 {
	out := map[string]float64{}
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 64*1024), 1024*1024)
	for scanner.Scan() {
		line := scanner.Text()
		if line == "" || line[0] == '#' {
			continue
		}
		name := line
		if i := strings.IndexAny(line, "{ "); i >= 0 {
			name = line[:i]
		}
		key, ok := kubeProxyMetrics[name]
		if !ok {
			continue
		}
		// The value comes after the name and the optional {labels}. An optional timestamp can come after the value.
		rest := line[len(name):]
		if i := strings.LastIndexByte(rest, '}'); i >= 0 {
			rest = rest[i+1:]
		}
		fields := strings.Fields(rest)
		if len(fields) == 0 {
			continue
		}
		// JSON has no NaN and no Inf. The writer cannot write a record with them.
		v, err := strconv.ParseFloat(fields[0], 64)
		if err == nil && !math.IsNaN(v) && !math.IsInf(v, 0) {
			out[key] += v
		}
	}
	return out
}

// readKubeProxy returns one record of the kube-proxy metrics at url. The record
// has "error" if kube-proxy does not answer, or if its answer is not 200 OK.
func readKubeProxy(client *http.Client, url string) map[string]any {
	resp, err := client.Get(url)
	if err != nil {
		return map[string]any{"error": "unreachable"}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return map[string]any{"error": resp.Status}
	}
	rec := map[string]any{}
	for k, v := range parseMetrics(resp.Body) {
		rec[k] = v
	}
	return rec
}

// sampleKubeProxy reads the kube-proxy metrics each 5 s. It records them when
// they change, and at least once a minute. It also records when kube-proxy is
// unreachable: a kube-proxy that has not started after a boot is an observation.
func sampleKubeProxy(ctx context.Context, w *Writer) error {
	client := &http.Client{Timeout: 3 * time.Second}
	prev := ""
	last := time.Time{}
	every(ctx, 5*time.Second, func() {
		rec := readKubeProxy(client, metricsURL)
		key := fmt.Sprint(rec)
		if key == prev && time.Since(last) < time.Minute {
			return
		}
		prev = key
		last = time.Now()
		w.Write(rec)
	})
	return nil
}
