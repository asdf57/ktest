//go:build linux

// Command ktest-agent runs the samplers of ktest on a node. The observer of ktest
// (sdk/python/ktest/observe) copies it to /var/lib/ktest/<test name>/ on the disk
// of the node. A systemd unit starts it now and early in each next boot. Each boot
// writes one directory. The observer stops the unit at the end of the observation.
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
)

const usage = `usage: ktest-agent sample --out DIR --samplers a,b [--max-file-mb 256]   (runs until SIGTERM or SIGINT)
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
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *out == "" || *names == "" {
		fmt.Fprint(os.Stderr, usage)
		return 2
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	if err := Sample(ctx, *out, list(*names), *maxMB<<20); err != nil {
		fmt.Fprintln(os.Stderr, "ktest-agent:", err)
		return 1
	}
	return 0
}
