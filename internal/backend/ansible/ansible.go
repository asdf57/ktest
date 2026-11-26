// Package ansible runs Ansible plays as ktest callables, streaming their output.
package ansible

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os/exec"
	"path/filepath"
	"strings"

	"github.com/asdf57/ktest/internal/site"
)

// Runner runs plays with the site's Ansible settings.
type Runner struct {
	cfg site.Ansible
	out io.Writer
}

func New(cfg site.Ansible, out io.Writer) *Runner {
	return &Runner{cfg: cfg, out: out}
}

// Available reports whether ansible-playbook can be run.
func (r *Runner) Available() error {
	if _, err := exec.LookPath(r.cfg.Playbook); err != nil {
		return fmt.Errorf("%s not found: %w", r.cfg.Playbook, err)
	}
	return nil
}

// Resolve returns the play path: absolute, or relative to the project dir.
func (r *Runner) Resolve(play string) string {
	if filepath.IsAbs(play) || r.cfg.ProjectDir == "" {
		return play
	}
	return filepath.Join(r.cfg.ProjectDir, play)
}

// Play runs one play limited to limit (empty = the play's own hosts) with
// extra vars passed as JSON and extra environment variables. Every output
// line goes to the run log.
func (r *Runner) Play(ctx context.Context, play, limit string, vars map[string]any, env map[string]string) error {
	args := []string{r.Resolve(play)}
	if r.cfg.Inventory != "" {
		args = append(args, "-i", r.cfg.Inventory)
	}
	if limit != "" {
		args = append(args, "-l", limit)
	}
	if len(vars) > 0 {
		data, err := json.Marshal(vars)
		if err != nil {
			return err
		}
		args = append(args, "-e", string(data))
	}
	cmd := exec.CommandContext(ctx, r.cfg.Playbook, args...)
	cmd.Dir = r.cfg.ProjectDir
	cmd.Env = append(cmd.Environ(), "ANSIBLE_FORCE_COLOR=0", "PYTHONUNBUFFERED=1")
	for k, v := range env {
		cmd.Env = append(cmd.Env, k+"="+v)
	}
	pipe, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	cmd.Stderr = cmd.Stdout
	fmt.Fprintf(r.out, "ansible| %s %s\n", r.cfg.Playbook, strings.Join(args, " "))
	if err := cmd.Start(); err != nil {
		return err
	}
	tail := newTail(20)
	scanner := bufio.NewScanner(pipe)
	scanner.Buffer(make([]byte, 64*1024), 1024*1024)
	for scanner.Scan() {
		line := scanner.Text()
		if strings.TrimSpace(line) == "" {
			continue
		}
		fmt.Fprintf(r.out, "ansible| %s\n", line)
		tail.add(line)
	}
	if err := cmd.Wait(); err != nil {
		return fmt.Errorf("play %s failed (%v); last lines:\n%s", play, err, tail.String())
	}
	return nil
}

// tail keeps the last n lines of output for error messages.
type tail struct {
	n     int
	lines []string
}

func newTail(n int) *tail {
	return &tail{n: n}
}

func (t *tail) add(line string) {
	t.lines = append(t.lines, line)
	if len(t.lines) > t.n {
		t.lines = t.lines[1:]
	}
}

func (t *tail) String() string {
	return strings.Join(t.lines, "\n")
}
