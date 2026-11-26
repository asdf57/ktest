// Command ktest is a modular Kubernetes platform tester. See DESIGN.md.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"strings"

	"github.com/asdf57/ktest/internal/engine"
	"github.com/asdf57/ktest/internal/site"
)

const usage = `usage: ktest <command> [flags]

commands:
  run <scenario.py>     run a scenario (--set key=value, --dry-run, --yes)
  sweep <scenario.py>...  run scenarios --repeat N times, interleaved (--set, --resume DIR, --yes)
  compare <dir>...      metrics per scenario over the runs of a sweep (or run dirs)
  describe <scenario.py> print a scenario's params and requirements
  doctor                check the site: API, SSH, sudo, clocks, tools on every node
  init                  write a site file (nodes, SSH, kubeconfig)
  recover <run-dir>     replay the pending undo entries of a run
  health                check the site's health recipes and fix what is broken
  version               print the version

global: --site FILE (default $KTEST_SITE or ./site.yaml)
`

type multiFlag []string

func (m *multiFlag) String() string {
	return strings.Join(*m, ",")
}

func (m *multiFlag) Set(v string) error {
	*m = append(*m, v)
	return nil
}

func main() {
	os.Exit(run(os.Args[1:]))
}

func run(args []string) int {
	if len(args) == 0 {
		fmt.Fprint(os.Stderr, usage)
		return 2
	}
	ctx := context.Background()
	command, args := args[0], args[1:]
	fs := flag.NewFlagSet("ktest "+command, flag.ContinueOnError)
	defaultSite := os.Getenv("KTEST_SITE")
	if defaultSite == "" {
		defaultSite = "site.yaml"
	}
	sitePath := fs.String("site", defaultSite, "site file")
	var code int
	var err error
	switch command {
	case "run":
		var sets multiFlag
		fs.Var(&sets, "set", "scenario param key=value (repeatable)")
		dryRun := fs.Bool("dry-run", false, "log changes instead of making them")
		yes := fs.Bool("yes", false, "do not ask before guarded actions (reboots)")
		pos, perr := parseInterspersed(fs, args)
		if perr != nil {
			return 2
		}
		if len(pos) != 1 {
			fmt.Fprintln(os.Stderr, "usage: ktest run <scenario.py> [--set key=value ...] [--dry-run] [--yes]")
			return 2
		}
		code, err = engine.Run(ctx, engine.Options{SitePath: *sitePath, Scenario: pos[0], Sets: sets, DryRun: *dryRun, Yes: *yes, Out: os.Stdout})
	case "sweep":
		var sets multiFlag
		fs.Var(&sets, "set", "param key=value for every scenario that declares it (repeatable)")
		repeat := fs.Int("repeat", 1, "runs per scenario")
		resume := fs.String("resume", "", "continue this sweep dir")
		yes := fs.Bool("yes", false, "do not ask before guarded actions (reboots)")
		pos, perr := parseInterspersed(fs, args)
		if perr != nil {
			return 2
		}
		if len(pos) == 0 {
			fmt.Fprintln(os.Stderr, "usage: ktest sweep <scenario.py>... [--repeat N] [--set key=value] [--resume DIR] [--yes]")
			return 2
		}
		code, err = engine.Sweep(ctx, engine.SweepOptions{SitePath: *sitePath, Scenarios: pos, Sets: sets, Repeat: *repeat, Resume: *resume, Yes: *yes, Out: os.Stdout})
	case "compare":
		pos, perr := parseInterspersed(fs, args)
		if perr != nil {
			return 2
		}
		if len(pos) == 0 {
			fmt.Fprintln(os.Stderr, "usage: ktest compare <sweep-or-run-dir>...")
			return 2
		}
		err = engine.Compare(pos, os.Stdout)
	case "describe":
		pos, perr := parseInterspersed(fs, args)
		if perr != nil {
			return 2
		}
		if len(pos) != 1 {
			fmt.Fprintln(os.Stderr, "usage: ktest describe <scenario.py>")
			return 2
		}
		var meta engine.Meta
		meta, err = engine.Describe(ctx, pos[0])
		if err == nil {
			data, _ := json.MarshalIndent(meta, "", "  ")
			fmt.Println(string(data))
		}
	case "doctor":
		if _, perr := parseInterspersed(fs, args); perr != nil {
			return 2
		}
		code, err = engine.Doctor(ctx, *sitePath, os.Stdout)
	case "health":
		dryRun := fs.Bool("dry-run", false, "only check, do not fix")
		if _, perr := parseInterspersed(fs, args); perr != nil {
			return 2
		}
		code, err = engine.Health(ctx, *sitePath, *dryRun, os.Stdout)
	case "recover":
		pos, perr := parseInterspersed(fs, args)
		if perr != nil {
			return 2
		}
		if len(pos) != 1 {
			fmt.Fprintln(os.Stderr, "usage: ktest recover <run-dir> [--site FILE]")
			return 2
		}
		siteGiven := false
		fs.Visit(func(f *flag.Flag) {
			if f.Name == "site" {
				siteGiven = true
			}
		})
		override := ""
		if siteGiven {
			override = *sitePath
		}
		code, err = engine.Recover(ctx, pos[0], override, os.Stdout)
	case "init":
		code, err = initSite(fs, args)
	case "version":
		fmt.Println(engine.Version)
	case "-h", "--help", "help":
		fmt.Print(usage)
	default:
		fmt.Fprintf(os.Stderr, "unknown command %q\n\n%s", command, usage)
		return 2
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "ktest:", err)
		if code == 0 {
			code = 2
		}
	}
	return code
}

func initSite(fs *flag.FlagSet, args []string) (int, error) {
	var opts site.InitOptions
	out := fs.Lookup("site")
	fs.StringVar(&opts.Kubeconfig, "kubeconfig", os.Getenv("KUBECONFIG"), "kubeconfig path (required)")
	fs.StringVar(&opts.User, "ssh-user", "", "SSH user")
	fs.StringVar(&opts.Identity, "identity", "", "SSH private key")
	fs.StringVar(&opts.Certificate, "certificate", "", "SSH certificate")
	fs.StringVar(&opts.ProxyJump, "proxy-jump", "", "SSH jump host")
	fs.StringVar(&opts.Become, "become", "sudo", "sudo or none")
	disruptable := fs.String("disruptable", "", "comma-separated nodes that may be rebooted")
	fs.StringVar(&opts.Inventory, "from-ansible-inventory", "", "take node addresses/users from this Ansible inventory")
	fs.StringVar(&opts.Group, "group", "", "inventory group to import (default all)")
	fs.StringVar(&opts.ProjectDir, "ansible-project-dir", "", "base dir for ansible.play paths")
	force := fs.Bool("force", false, "overwrite an existing site file")
	if _, err := parseInterspersed(fs, args); err != nil {
		return 2, nil
	}
	if opts.Kubeconfig == "" {
		return 2, errors.New("init: --kubeconfig is required (or set KUBECONFIG)")
	}
	if opts.Inventory != "" && opts.ProjectDir == "" {
		opts.ProjectDir = "."
	}
	if *disruptable != "" {
		opts.Disruptable = strings.Split(*disruptable, ",")
	}
	if opts.Become != "sudo" && opts.Become != "none" {
		return 2, errors.New("init: --become must be sudo or none")
	}
	path := out.Value.String()
	if _, err := os.Stat(path); err == nil && !*force {
		return 2, fmt.Errorf("init: %s exists (use --force to overwrite)", path)
	}
	data, err := site.Render(opts)
	if err != nil {
		return 2, err
	}
	if err := os.WriteFile(path, data, 0o644); err != nil {
		return 2, err
	}
	fmt.Printf("wrote %s; check it with: ktest doctor --site %s\n", path, path)
	return 0, nil
}

// parseInterspersed parses flags placed before, between or after positional args.
func parseInterspersed(fs *flag.FlagSet, args []string) ([]string, error) {
	var positional []string
	for {
		if err := fs.Parse(args); err != nil {
			return nil, err
		}
		args = fs.Args()
		if len(args) == 0 {
			return positional, nil
		}
		positional = append(positional, args[0])
		args = args[1:]
	}
}
