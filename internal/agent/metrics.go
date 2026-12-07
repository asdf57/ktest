//go:build linux

package agent

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

// samplePressure records PSI (cpu/memory/io "some avg10" and totals) and the
// load average every second.
func samplePressure(ctx context.Context, opts Options, w *Writer) error {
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

// kube-proxy metrics worth following; values of the same name with different
// labels are summed.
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

// parseMetrics extracts the followed kube-proxy metrics from Prometheus text.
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
		// The value follows the name and optional {labels}; an optional timestamp may follow it.
		rest := line[len(name):]
		if i := strings.LastIndexByte(rest, '}'); i >= 0 {
			rest = rest[i+1:]
		}
		fields := strings.Fields(rest)
		if len(fields) == 0 {
			continue
		}
		v, err := strconv.ParseFloat(fields[0], 64)
		if err == nil {
			out[key] += v
		}
	}
	return out
}

// sampleKubeProxy scrapes kube-proxy's metrics every 5 s and records them
// when they change (at least once a minute). Unreachable is recorded too:
// kube-proxy not yet started after a boot is an observation.
func sampleKubeProxy(ctx context.Context, opts Options, w *Writer) error {
	client := &http.Client{Timeout: 3 * time.Second}
	prev := ""
	last := time.Time{}
	every(ctx, 5*time.Second, func() {
		rec := map[string]any{}
		resp, err := client.Get(opts.MetricsURL)
		if err != nil {
			rec["error"] = "unreachable"
		} else {
			for k, v := range parseMetrics(resp.Body) {
				rec[k] = v
			}
			resp.Body.Close()
		}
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
