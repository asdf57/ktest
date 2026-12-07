//go:build linux

// Command ktest-agent runs ktest's samplers on a node. The engine copies it to
// /run/ktest/<run>/ (tmpfs: a reboot removes it) and runs it as a transient
// systemd unit. Point-in-time reads are plain commands over SSH, not agent code.
package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/asdf57/ktest/internal/agent"
)

const usage = `usage: ktest-agent sample --out DIR --samplers a,b [options]   (runs until SIGTERM)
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
	opts := agent.DefaultOptions()
	fs := flag.NewFlagSet("sample", flag.ContinueOnError)
	out := fs.String("out", "", "output directory")
	names := fs.String("samplers", "", "comma-separated samplers: "+strings.Join(agent.Samplers(), ", "))
	fs.StringVar(&opts.LockFile, "lock-file", opts.LockFile, "xtables lock file")
	fs.DurationVar(&opts.LockEvery, "lock-every", opts.LockEvery, "xtables lock sampling interval")
	fs.DurationVar(&opts.ExecEvery, "exec-every", opts.ExecEvery, "process scan interval")
	fs.StringVar(&opts.CNIBinDir, "cni-bin-dir", opts.CNIBinDir, "trace every program run from here")
	watch := fs.String("watch", "", "extra program names to trace (comma-separated prefixes)")
	fs.StringVar(&opts.MetricsURL, "metrics-url", opts.MetricsURL, "kube-proxy metrics URL")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *out == "" || *names == "" {
		fmt.Fprint(os.Stderr, usage)
		return 2
	}
	opts.Watch = list(*watch)
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	if err := agent.Sample(ctx, *out, list(*names), opts); err != nil {
		fmt.Fprintln(os.Stderr, "ktest-agent:", err)
		return 1
	}
	return 0
}
