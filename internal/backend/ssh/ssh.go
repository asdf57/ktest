// Package ssh runs commands on nodes with the system OpenSSH client, so the
// user's ssh config, agent, certificates and jump hosts all apply.
package ssh

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/asdf57/ktest/internal/site"
)

// Result is the outcome of one remote command.
type Result struct {
	RC       int     `json:"rc"`
	Stdout   string  `json:"stdout"`
	Stderr   string  `json:"stderr"`
	Duration float64 `json:"duration"`
}

// ConnectError means ssh itself failed (exit 255): the node was not reached.
type ConnectError struct {
	Node   string
	Stderr string
}

func (e *ConnectError) Error() string {
	return fmt.Sprintf("ssh to %s failed: %s", e.Node, strings.TrimSpace(e.Stderr))
}

// Client runs commands with the site's SSH settings. With a control dir, all
// commands to a node share one OpenSSH master connection (ControlMaster), so
// bursts of reads do not hit sshd's MaxStartups limit; a reboot just makes the
// next command open a new master.
type Client struct {
	cfg        site.SSH
	controlDir string
	mu         sync.Mutex
}

func New(cfg site.SSH) *Client {
	return &Client{cfg: cfg}
}

// Multiplex shares one connection per node through sockets in dir.
func (c *Client) Multiplex(dir string) {
	c.controlDir = dir
}

// Run executes cmd on the node with sh -c, under sudo when become is set and
// sudo is true. stdin, when not empty, is fed to the command.
func (c *Client) Run(ctx context.Context, n site.Node, cmd string, sudo bool, stdin string) (Result, error) {
	remote := "sh -c " + Quote(cmd)
	if sudo && c.cfg.Become == "sudo" {
		remote = "sudo -n " + remote
	}
	c.ensureMaster(ctx, n)
	args := append(c.args(n), "--", remote)
	start := time.Now()
	command := exec.CommandContext(ctx, "ssh", args...)
	var stdout, stderr bytes.Buffer
	command.Stdout = &stdout
	command.Stderr = &stderr
	if stdin != "" {
		command.Stdin = strings.NewReader(stdin)
	}
	err := command.Run()
	res := Result{Stdout: stdout.String(), Stderr: stderr.String(), Duration: time.Since(start).Seconds()}
	if ctx.Err() != nil {
		return res, fmt.Errorf("ssh %s: %w", n.Name, ctx.Err())
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		res.RC = exitErr.ExitCode()
		// 255 is ssh's own failure; a remote command exiting 255 is reported the same way.
		if res.RC == 255 {
			return res, &ConnectError{Node: n.Name, Stderr: res.Stderr}
		}
		return res, nil
	}
	if err != nil {
		return res, fmt.Errorf("ssh %s: %w", n.Name, err)
	}
	return res, nil
}

// BootID reads the node's current boot ID.
func (c *Client) BootID(ctx context.Context, n site.Node) (string, error) {
	res, err := c.Run(ctx, n, "cat /proc/sys/kernel/random/boot_id", false, "")
	if err != nil {
		return "", err
	}
	if res.RC != 0 {
		return "", fmt.Errorf("reading boot_id on %s: rc=%d %s", n.Name, res.RC, strings.TrimSpace(res.Stderr))
	}
	id := strings.TrimSpace(res.Stdout)
	if id == "" {
		return "", fmt.Errorf("empty boot_id on %s", n.Name)
	}
	return id, nil
}

// IssueReboot asks systemd for a reboot two seconds from now, so the SSH
// session returns cleanly before the node goes down.
func (c *Client) IssueReboot(ctx context.Context, n site.Node) error {
	res, err := c.Run(ctx, n, "systemd-run --quiet --on-active=2 --timer-property=AccuracySec=1s systemctl reboot", true, "")
	if err != nil {
		return err
	}
	if res.RC != 0 {
		return fmt.Errorf("issuing reboot on %s: rc=%d %s", n.Name, res.RC, strings.TrimSpace(res.Stderr))
	}
	return nil
}

func (c *Client) args(n site.Node) []string {
	strict := "yes"
	if c.cfg.StrictHostKeys != nil && !*c.cfg.StrictHostKeys {
		strict = "accept-new"
	}
	args := []string{
		"-o", "BatchMode=yes",
		"-o", "ConnectTimeout=" + strconv.Itoa(c.cfg.ConnectTimeout),
		"-o", "ServerAliveInterval=5",
		"-o", "ServerAliveCountMax=3",
		"-o", "StrictHostKeyChecking=" + strict,
	}
	if c.cfg.Identity != "" {
		args = append(args, "-i", c.cfg.Identity, "-o", "IdentitiesOnly=yes")
	}
	if c.cfg.Certificate != "" {
		args = append(args, "-o", "CertificateFile="+c.cfg.Certificate)
	}
	if c.cfg.KnownHosts != "" {
		args = append(args, "-o", "UserKnownHostsFile="+c.cfg.KnownHosts)
	}
	if c.cfg.ProxyJump != "" {
		args = append(args, "-J", c.cfg.ProxyJump)
	}
	if c.controlDir != "" {
		// Use the node's master if it is up; otherwise ssh connects directly.
		args = append(args, "-o", "ControlMaster=no", "-o", "ControlPath="+c.socket(n))
	}
	for _, o := range c.cfg.Options {
		args = append(args, "-o", o)
	}
	for _, o := range n.Options {
		args = append(args, "-o", o)
	}
	if n.Port != 0 {
		args = append(args, "-p", strconv.Itoa(n.Port))
	}
	target := n.Address
	if n.User != "" {
		target = n.User + "@" + n.Address
	}
	return append(args, target)
}

// Quote returns s as one single-quoted POSIX shell word.
func Quote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}

func (c *Client) socket(n site.Node) string {
	return filepath.Join(c.controlDir, n.Name+".sock")
}

// ensureMaster starts the node's shared connection when there is none. It is
// started with no stdio and backgrounds itself (-f), so no command ever waits
// on it; it exits after 60 s without use or when the node goes away.
func (c *Client) ensureMaster(ctx context.Context, n site.Node) {
	if c.controlDir == "" {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if _, err := os.Stat(c.socket(n)); err == nil {
		return
	}
	base := c.args(n)
	target := base[len(base)-1]
	args := append([]string{}, base[:len(base)-1]...)
	for i := 0; i < len(args); i++ {
		if args[i] == "-o" && i+1 < len(args) && strings.HasPrefix(args[i+1], "ControlMaster=") {
			args[i+1] = "ControlMaster=yes"
		}
	}
	args = append(args, "-o", "ControlPersist=60s", "-N", "-f", target)
	mctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	exec.CommandContext(mctx, "ssh", args...).Run()
}

// CloseMasters stops the shared connections (best effort).
func (c *Client) CloseMasters(nodes []site.Node) {
	if c.controlDir == "" {
		return
	}
	for _, n := range nodes {
		base := c.args(n)
		args := append(append([]string{}, base[:len(base)-1]...), "-O", "exit", base[len(base)-1])
		exec.Command("ssh", args...).Run()
	}
}
