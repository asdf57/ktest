//go:build linux

package main

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"path/filepath"
	"strings"

	"golang.org/x/sys/unix"
)

// The kernel proc connector (linux/cn_proc.h) gives the exec and exit events of
// each process, with kernel timestamps. The connector exists only in the initial
// network namespace. In another network namespace (for example a kind node), the
// subscription fails, and cni_exec polls /proc. The connector needs root in the
// initial user and PID namespaces. In other user or PID namespaces, the kernel
// ignores the subscription and sends no events.
const (
	cnIdxProc         = 1
	cnValProc         = 1
	procCnMcastListen = 1
	procEventExec     = 0x00000002
	procEventExit     = 0x80000000
	nlmsgHdrLen       = 16
	cnMsgLen          = 20
)

type procConnector struct {
	fd int
}

func openProcConnector() (*procConnector, error) {
	fd, err := unix.Socket(unix.AF_NETLINK, unix.SOCK_DGRAM|unix.SOCK_CLOEXEC, unix.NETLINK_CONNECTOR)
	if err != nil {
		return nil, fmt.Errorf("netlink socket: %w", err)
	}
	// A burst of CNI calls makes many events. A full buffer loses events, and the agent counts them as lost.
	// If the kernel refuses the larger buffer, the default size stays.
	unix.SetsockoptInt(fd, unix.SOL_SOCKET, unix.SO_RCVBUFFORCE, 16<<20)
	// A receive returns after this timeout without an event. Thus the agent sees the stop in time.
	if err := unix.SetsockoptTimeval(fd, unix.SOL_SOCKET, unix.SO_RCVTIMEO, &unix.Timeval{Sec: 1}); err != nil {
		unix.Close(fd)
		return nil, fmt.Errorf("netlink receive timeout: %w", err)
	}
	if err := unix.Bind(fd, &unix.SockaddrNetlink{Family: unix.AF_NETLINK, Groups: cnIdxProc}); err != nil {
		unix.Close(fd)
		return nil, fmt.Errorf("netlink bind: %w", err)
	}
	msg := make([]byte, nlmsgHdrLen+cnMsgLen+4)
	binary.LittleEndian.PutUint32(msg[0:], uint32(len(msg)))
	binary.LittleEndian.PutUint16(msg[4:], unix.NLMSG_DONE)
	binary.LittleEndian.PutUint32(msg[16:], cnIdxProc)
	binary.LittleEndian.PutUint32(msg[20:], cnValProc)
	binary.LittleEndian.PutUint16(msg[32:], 4)
	binary.LittleEndian.PutUint32(msg[36:], procCnMcastListen)
	if err := unix.Sendto(fd, msg, 0, &unix.SockaddrNetlink{Family: unix.AF_NETLINK}); err != nil {
		unix.Close(fd)
		return nil, fmt.Errorf("subscribing to proc events: %w", err)
	}
	return &procConnector{fd: fd}, nil
}

// procEvent is one exec or exit event; ts is CLOCK_MONOTONIC nanoseconds.
type procEvent struct {
	exec bool
	pid  int
	tgid int
	ts   uint64
}

// read waits for the next batch of events, at most the receive timeout. It
// returns no events after the timeout, and lost=true after a receive overflow.
func (p *procConnector) read(buf []byte) ([]procEvent, bool, error) {
	n, _, err := unix.Recvfrom(p.fd, buf, 0)
	if errors.Is(err, unix.ENOBUFS) {
		return nil, true, nil
	}
	if errors.Is(err, unix.EAGAIN) || errors.Is(err, unix.EINTR) {
		return nil, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	var events []procEvent
	data := buf[:n]
	for len(data) >= nlmsgHdrLen {
		length := int(binary.LittleEndian.Uint32(data[0:]))
		if length < nlmsgHdrLen || length > len(data) {
			break
		}
		body := data[nlmsgHdrLen:length]
		if len(body) >= cnMsgLen+16 {
			ev := body[cnMsgLen:]
			what := binary.LittleEndian.Uint32(ev[0:])
			ts := binary.LittleEndian.Uint64(ev[8:])
			if (what == procEventExec || what == procEventExit) && len(ev) >= 24 {
				events = append(events, procEvent{
					exec: what == procEventExec,
					pid:  int(binary.LittleEndian.Uint32(ev[16:])),
					tgid: int(binary.LittleEndian.Uint32(ev[20:])),
					ts:   ts,
				})
			}
		}
		data = data[(length+3)&^3:]
	}
	return events, false, nil
}

func (p *procConnector) close() {
	unix.Close(p.fd)
}

// monotonicToBoot is the offset that changes CLOCK_MONOTONIC into seconds since the boot.
func monotonicToBoot() float64 {
	var mono, boot unix.Timespec
	unix.ClockGettime(unix.CLOCK_MONOTONIC, &mono)
	unix.ClockGettime(unix.CLOCK_BOOTTIME, &boot)
	return float64(boot.Sec-mono.Sec) + float64(boot.Nsec-mono.Nsec)/1e9
}

// traceWithConnector records traced processes from exec/exit events until ctx is
// done. Then it closes the connector.
func traceWithConnector(ctx context.Context, pc *procConnector, w *Writer) error {
	defer pc.close()
	offset := monotonicToBoot()
	live := map[int]*tracked{}
	lost := 0
	buf := make([]byte, 1<<16)
	for ctx.Err() == nil {
		events, overflow, err := pc.read(buf)
		if err != nil {
			return err
		}
		if overflow {
			lost++
			w.Write(map[string]any{"lost_events": lost})
			continue
		}
		for _, e := range events {
			handleEvent(w, live, e, round6(float64(e.ts)/1e9+offset))
		}
	}
	now := Uptime()
	for _, tr := range live {
		finishTracked(w, tr, now, true)
	}
	return nil
}

// handleEvent updates the traced processes for one event at time t (seconds since the boot). An exec
// or an exit ends the record of the earlier program of the process. An exec of a traced program
// starts a new record. The agent ignores the events of threads.
func handleEvent(w *Writer, live map[int]*tracked, e procEvent, t float64) {
	if e.pid != e.tgid {
		return
	}
	if tr, ok := live[e.pid]; ok {
		finishTracked(w, tr, t, false)
		delete(live, e.pid)
	}
	if !e.exec {
		return
	}
	if rec := identify(e.pid, cniBinDir, tracedPrefixes); rec != nil {
		live[e.pid] = &tracked{start: t, record: rec}
	}
}

// identify reads a process that started now. It returns nil if the agent does not
// trace the process, or if the process ended.
func identify(pid int, cniDir string, prefixes []string) map[string]any {
	argv := cmdline(pid, 600)
	st, ok := readStat(pid)
	if !ok {
		return nil
	}
	argv0 := st.comm
	if len(argv) > 0 {
		argv0 = argv[0]
	}
	if !traced(argv0, st.comm, cniDir, prefixes) {
		return nil
	}
	rec := map[string]any{
		"pid":        pid,
		"comm":       st.comm,
		"program":    filepath.Base(argv0),
		"parent":     comm(st.ppid),
		"parent_pid": st.ppid,
	}
	if len(argv) > 1 {
		rec["args"] = strings.Join(argv[1:], " ")
	}
	if strings.HasPrefix(argv0, cniDir) {
		addCNIEnv(rec, pid)
	}
	return rec
}

func finishTracked(w *Writer, t *tracked, end float64, running bool) {
	t.record["start"] = round6(t.start)
	t.record["end"] = round6(end)
	t.record["duration"] = round6(end - t.start)
	t.record["t"] = round6(end)
	if running {
		t.record["running"] = true
	}
	w.Write(t.record)
}

func round6(f float64) float64 {
	return float64(int64(f*1e6+0.5)) / 1e6
}
