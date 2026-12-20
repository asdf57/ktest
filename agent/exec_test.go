//go:build linux

package main

import (
	"bufio"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

// tracedSleep copies the sleep program to a file whose name cni_exec traces.
func tracedSleep(t *testing.T) string {
	t.Helper()
	src, err := exec.LookPath("sleep")
	if err != nil {
		t.Skip("no sleep program")
	}
	in, err := os.Open(src)
	if err != nil {
		t.Fatal(err)
	}
	defer in.Close()
	path := filepath.Join(t.TempDir(), "iptables-sleep")
	out, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY, 0o700)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := io.Copy(out, in); err != nil {
		t.Fatal(err)
	}
	if err := out.Close(); err != nil {
		t.Fatal(err)
	}
	return path
}

func startProcess(t *testing.T, name string, args ...string) *exec.Cmd {
	t.Helper()
	cmd := exec.Command(name, args...)
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { stopProcess(cmd) })
	return cmd
}

func stopProcess(cmd *exec.Cmd) {
	cmd.Process.Kill()
	cmd.Wait()
}

func testWriter(t *testing.T) (*Writer, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "x.jsonl")
	w, err := newWriter(path, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { w.close() })
	return w, path
}

func readRecords(t *testing.T, path string) []map[string]any {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var out []map[string]any
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		rec := map[string]any{}
		if err := json.Unmarshal(sc.Bytes(), &rec); err != nil {
			t.Fatal(err)
		}
		out = append(out, rec)
	}
	return out
}

// waitForExec waits until the process runs the program with the comm want. The comm
// changes before the command line, so it also waits for the command line.
func waitForExec(t *testing.T, pid int, want string) {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		if comm(pid) == want && len(cmdline(pid, 600)) > 0 {
			return
		}
	}
	t.Fatalf("pid %d: comm is not %q", pid, want)
}

func TestPollFindsAProcessThatExecsAfterTheFirstScan(t *testing.T) {
	prog := tracedSleep(t)
	w, path := testWriter(t)
	p := &poller{seen: map[procKey]string{}, live: map[procKey]*tracked{}}
	// The shell has the comm "sh" until it reads a line. Then it execs the traced program.
	cmd := exec.Command("sh", "-c", `read x; exec "$0" 30`, prog)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { stopProcess(cmd) })
	pid := cmd.Process.Pid
	waitForExec(t, pid, "sh")
	p.scan(w, readStats(), Uptime())
	if len(p.live) != 0 {
		t.Fatalf("the shell is traced before its exec: %v", p.live)
	}
	if _, err := io.WriteString(stdin, "go\n"); err != nil {
		t.Fatal(err)
	}
	waitForExec(t, pid, "iptables-sleep")
	p.scan(w, readStats(), Uptime())
	stopProcess(cmd)
	p.scan(w, readStats(), Uptime())
	recs := readRecords(t, path)
	if len(recs) != 1 || recs[0]["program"] != "iptables-sleep" || recs[0]["pid"] != float64(pid) {
		t.Fatalf("records %v: want one record of iptables-sleep, pid %d", recs, pid)
	}
}

func TestPollTreatsAReusedPidAsANewProcess(t *testing.T) {
	prog := tracedSleep(t)
	w, path := testWriter(t)
	p := &poller{seen: map[procKey]string{}, live: map[procKey]*tracked{}}
	cmd := startProcess(t, prog, "30")
	pid := cmd.Process.Pid
	waitForExec(t, pid, "iptables-sleep")
	st := procStat{comm: "iptables-sleep", ppid: os.Getpid(), start: 10}
	p.scan(w, map[int]procStat{pid: st}, 11)
	st.start = 20 // the same pid, with a new start time: a new process
	p.scan(w, map[int]procStat{pid: st}, 21)
	recs := readRecords(t, path)
	if len(recs) != 1 || recs[0]["start"] != 10.0 || recs[0]["end"] != 21.0 {
		t.Fatalf("records %v: want the record of the first process, from 10 to 21", recs)
	}
	if _, ok := p.live[procKey{pid, 20}]; !ok || len(p.live) != 1 {
		t.Fatalf("live %v: want only the new process", p.live)
	}
}

func TestConnectorWritesTheRecordOfAnEarlierExec(t *testing.T) {
	prog := tracedSleep(t)
	w, path := testWriter(t)
	cmd := startProcess(t, prog, "30")
	pid := cmd.Process.Pid
	waitForExec(t, pid, "iptables-sleep")
	live := map[int]*tracked{}
	handleEvent(w, live, procEvent{exec: true, pid: pid, tgid: pid}, 1)
	handleEvent(w, live, procEvent{exec: true, pid: pid, tgid: pid}, 2)
	handleEvent(w, live, procEvent{exec: false, pid: pid, tgid: pid}, 3)
	recs := readRecords(t, path)
	if len(recs) != 2 || recs[0]["start"] != 1.0 || recs[0]["end"] != 2.0 || recs[1]["start"] != 2.0 || recs[1]["end"] != 3.0 {
		t.Fatalf("records %v: want one record from 1 to 2 and one from 2 to 3", recs)
	}
	if len(live) != 0 {
		t.Fatalf("live %v after the exit", live)
	}
}

func TestSampleStopsAtTheUntilTime(t *testing.T) {
	out := t.TempDir()
	until := time.Now().Unix() + 1
	done := make(chan int, 1)
	go func() {
		done <- sample([]string{"--out", out, "--samplers", "procs", "--until", strconv.FormatInt(until, 10)})
	}()
	select {
	case rc := <-done:
		if rc != 0 {
			t.Fatalf("exit status %d", rc)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the agent did not stop at the --until time")
	}
	if time.Now().Unix() < until {
		t.Fatal("the agent stopped before the --until time")
	}
	data, err := os.ReadFile(filepath.Join(out, "meta.json"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), `"stopped"`) {
		t.Fatalf("meta.json has no stop time: %s", data)
	}
}
