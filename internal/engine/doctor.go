package engine

import (
	"context"
	"fmt"
	"io"
	"math"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"text/tabwriter"
	"time"

	"github.com/asdf57/ktest/internal/backend/ansible"
	"github.com/asdf57/ktest/internal/site"
)

// Tools the node-side checks use; missing ones are reported, not fatal.
var nodeTools = []string{"iptables", "iptables-save", "nft", "tc", "ip", "bridge", "conntrack", "journalctl", "systemctl", "systemd-run", "crictl"}

type nodeReport struct {
	node    site.Node
	bootID  string
	sudo    string
	skew    float64
	kernel  string
	missing []string
	err     error
}

// Doctor checks that the site works: API, every node over SSH, sudo, clocks,
// tools. It returns the exit code (1 when any node is unusable).
func Doctor(ctx context.Context, sitePath string, out io.Writer) (int, error) {
	env, err := LoadEnv(ctx, sitePath, out)
	if err != nil {
		return 2, err
	}
	version, err := env.Kube.Typed.Discovery().ServerVersion()
	if err != nil {
		return 2, fmt.Errorf("API %s: %w", env.Kube.Host, err)
	}
	fmt.Fprintf(out, "site:     %s\n", env.Site.Path)
	fmt.Fprintf(out, "cluster:  %s (kubernetes %s), %d nodes\n", env.Kube.Host, version.GitVersion, len(env.Nodes))
	if err := ansible.New(env.Site.Ansible, io.Discard).Available(); err != nil {
		fmt.Fprintf(out, "ansible:  not available (%v); ansible.play scenarios will refuse to start\n", err)
	} else {
		fmt.Fprintf(out, "ansible:  %s, project dir %q, inventory %q\n", env.Site.Ansible.Playbook, env.Site.Ansible.ProjectDir, env.Site.Ansible.Inventory)
	}
	if sdk := sdkPath(); sdk == "" {
		fmt.Fprintf(out, "sdk:      NOT FOUND (set KTEST_HOME to the ktest checkout)\n")
	} else if py, err := exec.LookPath(python()); err != nil {
		fmt.Fprintf(out, "sdk:      %s, but %s not found\n", sdk, python())
	} else {
		fmt.Fprintf(out, "sdk:      %s (%s)\n", sdk, py)
	}
	fmt.Fprintf(out, "reboot:   %s\n\n", env.Site.Backends["node.reboot"].Name)

	reports := make([]nodeReport, len(env.Nodes))
	var wg sync.WaitGroup
	for i, n := range env.Nodes {
		wg.Add(1)
		go func() {
			defer wg.Done()
			reports[i] = checkNode(ctx, env, n)
		}()
	}
	wg.Wait()

	code := 0
	table := tabwriter.NewWriter(out, 0, 4, 2, ' ', 0)
	defer table.Flush()
	fmt.Fprintln(table, "NODE\tADDRESS\tSSH\tSUDO\tSKEW\tDISRUPTABLE\tKERNEL / MISSING TOOLS")
	for _, rep := range reports {
		addr := rep.node.Address
		if rep.node.User != "" {
			addr = rep.node.User + "@" + addr
		}
		disrupt := "no"
		if rep.node.Disruptable {
			disrupt = "yes"
		}
		if rep.err != nil {
			code = 1
			fmt.Fprintf(table, "%s\t%s\tFAIL\t%s\n", rep.node.Name, addr, firstLine(rep.err.Error()))
			continue
		}
		missing := ""
		if len(rep.missing) > 0 {
			missing = " / missing: " + strings.Join(rep.missing, " ")
		}
		fmt.Fprintf(table, "%s\t%s\tok\t%s\t%.1fs\t%s\t%s%s\n", rep.node.Name, addr, rep.sudo, rep.skew, disrupt, rep.kernel, missing)
		if rep.sudo == "FAIL" {
			code = 1
		}
	}
	return code, nil
}

func checkNode(ctx context.Context, env *Env, n site.Node) nodeReport {
	rep := nodeReport{node: n}
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	script := `cat /proc/sys/kernel/random/boot_id
uname -r
date +%s.%N
PATH=$PATH:/usr/sbin:/sbin
for t in ` + strings.Join(nodeTools, " ") + `; do
  if ! command -v "$t" >/dev/null 2>&1; then
    echo "missing:$t"
  fi
done`
	before := time.Now()
	res, err := env.SSH.Run(cctx, n, script, false, "")
	after := time.Now()
	if err != nil {
		rep.err = err
		return rep
	}
	lines := strings.Split(strings.TrimSpace(res.Stdout), "\n")
	if len(lines) < 3 {
		rep.err = fmt.Errorf("unexpected output: %q %q", res.Stdout, res.Stderr)
		return rep
	}
	rep.bootID = lines[0]
	rep.kernel = lines[1]
	if remote, err := strconv.ParseFloat(lines[2], 64); err == nil {
		mid := float64(before.UnixNano()+after.UnixNano()) / 2e9
		rep.skew = math.Round((remote-mid)*10) / 10
	}
	for _, l := range lines[3:] {
		if tool, ok := strings.CutPrefix(l, "missing:"); ok {
			rep.missing = append(rep.missing, tool)
		}
	}
	rep.sudo = "not used"
	if env.Site.SSH.Become == "sudo" {
		sres, err := env.SSH.Run(cctx, n, "true", true, "")
		if err != nil || sres.RC != 0 {
			rep.sudo = "FAIL"
		} else {
			rep.sudo = "ok"
		}
	}
	return rep
}
