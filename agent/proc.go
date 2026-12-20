//go:build linux

package main

import (
	"bytes"
	"os"
	"strconv"
	"strings"
)

// procStat has the fields that the agent needs from /proc/<pid>/stat.
type procStat struct {
	comm  string
	ppid  int
	start float64 // seconds since the boot
}

// readStat parses /proc/<pid>/stat. The comm field is in parentheses and can
// contain spaces or parentheses. Thus readStat counts the fields from the last ')'.
func readStat(pid int) (procStat, bool) {
	data, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/stat")
	if err != nil {
		return procStat{}, false
	}
	return parseStat(data)
}

func parseStat(data []byte) (procStat, bool) {
	open := bytes.IndexByte(data, '(')
	closing := bytes.LastIndexByte(data, ')')
	if open < 0 || closing < open {
		return procStat{}, false
	}
	rest := strings.Fields(string(data[closing+1:]))
	// rest[0] is field 3 (state). ppid is field 4. starttime is field 22.
	if len(rest) < 20 {
		return procStat{}, false
	}
	ppid, _ := strconv.Atoi(rest[1])
	ticks, _ := strconv.ParseFloat(rest[19], 64)
	return procStat{comm: string(data[open+1 : closing]), ppid: ppid, start: ticks / clockTicks}, true
}

// cmdline returns the argv of the process. It reads at most max bytes of the command line.
func cmdline(pid int, max int) []string {
	data, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/cmdline")
	if err != nil || len(data) == 0 {
		return nil
	}
	if len(data) > max {
		data = data[:max]
	}
	return strings.Split(strings.TrimRight(string(data), "\x00"), "\x00")
}

// environValues returns the values of the requested variables from /proc/<pid>/environ.
func environValues(pid int, keys ...string) map[string]string {
	data, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/environ")
	if err != nil {
		return nil
	}
	out := map[string]string{}
	for _, kv := range strings.Split(string(data), "\x00") {
		key, value, ok := strings.Cut(kv, "=")
		if !ok {
			continue
		}
		for _, want := range keys {
			if key == want {
				out[key] = value
			}
		}
	}
	return out
}

// comm returns the comm of the process, or "" if the process ended.
func comm(pid int) string {
	data, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/comm")
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(data))
}

// pids returns the numeric entries of /proc.
func pids() []int {
	f, err := os.Open("/proc")
	if err != nil {
		return nil
	}
	defer f.Close()
	names, err := f.Readdirnames(-1)
	if err != nil {
		return nil
	}
	out := make([]int, 0, len(names))
	for _, name := range names {
		pid, err := strconv.Atoi(name)
		if err == nil {
			out = append(out, pid)
		}
	}
	return out
}

// readStats reads /proc/<pid>/stat of each process. A process that ends during the scan is not in the result.
func readStats() map[int]procStat {
	stats := map[int]procStat{}
	for _, pid := range pids() {
		if st, ok := readStat(pid); ok {
			stats[pid] = st
		}
	}
	return stats
}
