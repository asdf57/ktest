//go:build linux

package agent

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

// lockEntry is one line of /proc/locks for the watched file.
type lockEntry struct {
	PID     int  `json:"pid"`
	Blocked bool `json:"-"`
}

// parseLocks returns the holders and the blocked waiters of the file with the
// given device and inode. Blocked requests are the lines marked "->".
func parseLocks(data string, major, minor uint32, ino uint64) (holders, waiters []lockEntry) {
	want := fmt.Sprintf("%02x:%02x:%d", major, minor, ino)
	for _, line := range strings.Split(data, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 6 {
			continue
		}
		blocked := fields[1] == "->"
		if blocked {
			fields = fields[1:]
		}
		// fields: id: type advisory mode pid dev:ino start end
		if len(fields) < 6 || fields[5] != want {
			continue
		}
		pid, err := strconv.Atoi(fields[4])
		if err != nil {
			continue
		}
		e := lockEntry{PID: pid, Blocked: blocked}
		if blocked {
			waiters = append(waiters, e)
		} else {
			holders = append(holders, e)
		}
	}
	return holders, waiters
}

// sampleLock records who holds the lock file and how many processes wait for
// it. A record is written whenever that changes, and at least once a second.
func sampleLock(ctx context.Context, opts Options, w *Writer) error {
	prev := ""
	lastWrite := time.Time{}
	cmds := map[int]string{}
	var lastErr error
	every(ctx, opts.LockEvery, func() {
		var st syscall.Stat_t
		if err := syscall.Stat(opts.LockFile, &st); err != nil {
			// The lock file appears with the first iptables call after boot.
			if lastErr == nil || lastErr.Error() != err.Error() {
				w.Write(map[string]any{"absent": true})
			}
			lastErr = err
			return
		}
		lastErr = nil
		data, err := os.ReadFile("/proc/locks")
		if err != nil {
			return
		}
		holders, waiters := parseLocks(string(data), unix.Major(st.Dev), unix.Minor(st.Dev), st.Ino)
		key := fmt.Sprint(holders, len(waiters))
		if key == prev && time.Since(lastWrite) < time.Second {
			return
		}
		prev = key
		lastWrite = time.Now()
		rec := map[string]any{"waiters": len(waiters)}
		var held []map[string]any
		for _, h := range holders {
			cmd, ok := cmds[h.PID]
			if !ok {
				cmd = strings.Join(cmdline(h.PID, 300), " ")
				cmds[h.PID] = cmd
			}
			held = append(held, map[string]any{"pid": h.PID, "comm": comm(h.PID), "cmd": cmd})
		}
		if held != nil {
			rec["holders"] = held
		}
		if len(waiters) > 0 {
			counts := map[string]int{}
			for i, wt := range waiters {
				if i >= 64 {
					break
				}
				counts[comm(wt.PID)]++
			}
			rec["waiting"] = counts
		}
		if len(cmds) > 4096 {
			cmds = map[int]string{}
		}
		w.Write(rec)
	})
	return nil
}
