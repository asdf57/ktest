//go:build linux

// Command ktest-agent runs the samplers of ktest on a node. The observer of ktest
// (sdk/python/ktest/observe) copies it to /var/lib/ktest/<test name>/ on the disk
// of the node. A systemd unit starts it now and early in each next boot. Each boot
// writes one directory. The agent stops at the deadline of the observation (--until),
// or when the observer stops the unit at the end of the observation.
// A single read of the node state is an SSH command, not agent code.
package main

import (
	"context"
	"flag"
	"fmt"
	"maps"
	"os"
	"os/signal"
	"slices"
	"strings"
	"syscall"
	"time"
)

const usage = `usage: ktest-agent sample --out DIR --samplers a,b [--max-file-mb 256] [--until UNIX_SECONDS]
  (runs until SIGTERM, SIGINT or the --until time)
`

func list(s string) []string {
	if s == "" {
		return nil
	}
	return strings.Split(s, ",")
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	switch os.Args[1] {
	case "sample":
		os.Exit(sample(os.Args[2:]))
	default:
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
}

func sample(args []string) int {
	fs := flag.NewFlagSet("sample", flag.ContinueOnError)
	out := fs.String("out", "", "output directory")
	names := fs.String("samplers", "", "comma-separated samplers: "+strings.Join(slices.Sorted(maps.Keys(samplers)), ", "))
	maxMB := fs.Int64("max-file-mb", 256, "the maximum size of each sampler file, in MiB")
	until := fs.Int64("until", 0, "the time at which the samplers stop, in unix seconds (0: no time limit)")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *out == "" || *names == "" {
		fmt.Fprint(os.Stderr, usage)
		return 2
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	if *until > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithDeadline(ctx, time.Unix(*until, 0))
		defer cancel()
	}
	if err := Sample(ctx, *out, list(*names), *maxMB<<20); err != nil {
		fmt.Fprintln(os.Stderr, "ktest-agent:", err)
		return 1
	}
	return 0
}
