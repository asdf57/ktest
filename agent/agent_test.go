//go:build linux

package main

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

func TestParseLocks(t *testing.T) {
	data := `1: FLOCK  ADVISORY  WRITE 1234 00:19:567 0 EOF
1: -> FLOCK  ADVISORY  WRITE 2222 00:19:567 0 EOF
1: -> FLOCK  ADVISORY  WRITE 3333 00:19:567 0 EOF
2: POSIX  ADVISORY  WRITE 999 fd:01:567 0 EOF
3: FLOCK  ADVISORY  WRITE 4444 00:19:568 0 EOF
`
	holders, waiters := parseLocks(data, 0x00, 0x19, 567)
	if !slices.Equal(holders, []int{1234}) {
		t.Fatalf("holders %v", holders)
	}
	if !slices.Equal(waiters, []int{2222, 3333}) {
		t.Fatalf("waiters %v", waiters)
	}
}

func TestParseStat(t *testing.T) {
	// comm can contain spaces and parentheses. readStat counts the fields from the last ')'.
	line := "4242 (iptables (x) y) S 17 4242 4242 0 -1 4194560 100 0 0 0 0 0 0 0 20 0 1 0 12345 1000 10 18446744073709551615"
	st, ok := parseStat([]byte(line))
	if !ok || st.comm != "iptables (x) y" || st.ppid != 17 || st.start != 123.45 {
		t.Fatalf("got %+v ok=%v", st, ok)
	}
}

func TestParseMetrics(t *testing.T) {
	text := `# HELP kubeproxy_sync_proxy_rules_duration_seconds x
kubeproxy_sync_proxy_rules_duration_seconds_bucket{le="0.001"} 0
kubeproxy_sync_proxy_rules_duration_seconds_sum 12.5
kubeproxy_sync_proxy_rules_duration_seconds_count 7
kubeproxy_sync_full_proxy_rules_duration_seconds_count{ip_family="IPv4"} 3
kubeproxy_sync_full_proxy_rules_duration_seconds_count{ip_family="IPv6"} 2
kubeproxy_sync_proxy_rules_last_timestamp_seconds NaN
`
	m := parseMetrics(strings.NewReader(text))
	if m["syncs"] != 7 || m["sync_seconds"] != 12.5 || m["full_syncs"] != 5 {
		t.Fatalf("got %v", m)
	}
	if _, ok := m["last_sync_timestamp"]; ok {
		t.Fatalf("NaN is not a value: got %v", m)
	}
}

func TestTraced(t *testing.T) {
	for _, c := range []struct {
		argv0, comm string
		want        bool
	}{
		{"/opt/cni/bin/portmap", "portmap", true},
		{"/usr/sbin/iptables-legacy-restore", "iptables-legacy", true},
		{"nft", "nft", true},
		{"/usr/bin/sleep", "sleep", false},
	} {
		if got := traced(c.argv0, c.comm, "/opt/cni/bin/", tracedPrefixes); got != c.want {
			t.Errorf("%s: got %v", c.argv0, got)
		}
	}
}

func TestCountProcs(t *testing.T) {
	stats := map[int]procStat{
		1:  {comm: "systemd", ppid: 0, start: 0},
		10: {comm: "multus", ppid: 1, start: 5},
		11: {comm: "portmap", ppid: 10, start: 6},
		12: {comm: "iptables", ppid: 11, start: 8},
		13: {comm: "portmap", ppid: 1, start: 2},
	}
	traced := func(comm string) bool { return comm == "portmap" || comm == "iptables" }
	c := countProcs(stats, 10, traced)
	if c.Count["portmap"] != 2 || c.Count["iptables"] != 1 || c.Count["multus"] != 0 {
		t.Fatalf("count: %v", c.Count)
	}
	if c.Orphaned["portmap"] != 1 || c.Oldest["portmap"] != 8 {
		t.Fatalf("orphaned %v oldest %v", c.Orphaned, c.Oldest)
	}
	if c.ByParent["iptables<-portmap"] != 1 || c.ByParent["portmap<-multus"] != 1 || c.ByParent["portmap<-systemd"] != 1 {
		t.Fatalf("by parent: %v", c.ByParent)
	}
}

func TestReadKubeProxyRecordsAnErrorStatus(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/metrics" {
			http.Error(w, "no", http.StatusInternalServerError)
			return
		}
		fmt.Fprintln(w, "kubeproxy_sync_proxy_rules_duration_seconds_count 3")
	}))
	defer srv.Close()
	if rec := readKubeProxy(srv.Client(), srv.URL+"/metrics"); rec["syncs"] != 3.0 || rec["error"] != nil {
		t.Fatalf("got %v", rec)
	}
	if rec := readKubeProxy(srv.Client(), srv.URL+"/other"); rec["error"] != "500 Internal Server Error" {
		t.Fatalf("got %v", rec)
	}
	srv.Close()
	if rec := readKubeProxy(srv.Client(), srv.URL+"/metrics"); rec["error"] != "unreachable" {
		t.Fatalf("got %v", rec)
	}
}

func TestWriterDropsAllRecordsAfterTheFirstDrop(t *testing.T) {
	path := filepath.Join(t.TempDir(), "x.jsonl")
	w, err := newWriter(path, 30)
	if err != nil {
		t.Fatal(err)
	}
	w.Write(map[string]any{"t": 1.0, "long": "0123456789012345678901234567890"})
	w.Write(map[string]any{"t": 1.0})
	w.close()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(data) != 0 || !w.isFull() {
		t.Fatalf("file %q, full %v: want no records after the first drop", data, w.isFull())
	}
}

func TestWriterKeepsTheFirstWriteError(t *testing.T) {
	path := filepath.Join(t.TempDir(), "x.jsonl")
	w, err := newWriter(path, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	w.close()
	w.Write(map[string]any{"i": 1})
	if w.writeErr() == nil {
		t.Fatal("want the error of the write to a closed file")
	}
}

func TestTraceWithConnectorStopsWithoutEvents(t *testing.T) {
	fds, err := unix.Socketpair(unix.AF_UNIX, unix.SOCK_DGRAM, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer unix.Close(fds[1])
	if err := unix.SetsockoptTimeval(fds[0], unix.SOL_SOCKET, unix.SO_RCVTIMEO, &unix.Timeval{Usec: 50000}); err != nil {
		t.Fatal(err)
	}
	w, err := newWriter(filepath.Join(t.TempDir(), "x.jsonl"), 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	defer w.close()
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- traceWithConnector(ctx, &procConnector{fd: fds[0]}, w) }()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("traceWithConnector did not stop")
	}
	if _, err := unix.FcntlInt(uintptr(fds[0]), unix.F_GETFD, 0); err == nil {
		t.Fatal("the connector socket is open after the stop")
	}
}

func TestWriterDropsRecordsAtTheMaximumSize(t *testing.T) {
	path := filepath.Join(t.TempDir(), "x.jsonl")
	w, err := newWriter(path, 60)
	if err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 10; i++ {
		w.Write(map[string]any{"i": i})
	}
	w.close()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if info.Size() > 60 || info.Size() == 0 || !w.isFull() {
		t.Fatalf("size %d, full %v: want at most 60 bytes and full", info.Size(), w.isFull())
	}
}
