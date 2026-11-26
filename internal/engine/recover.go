package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"github.com/asdf57/ktest/internal/backend/ansible"
)

// Recover replays the pending undo entries of a run whose runner died or
// whose cleanup failed, and updates its verdicts. It returns the exit code.
func Recover(ctx context.Context, runDir, sitePath string, out io.Writer) (int, error) {
	if sitePath == "" {
		var info struct {
			Site string `json:"site"`
		}
		data, err := os.ReadFile(filepath.Join(runDir, "run.json"))
		if err != nil {
			return 2, err
		}
		if err := json.Unmarshal(data, &info); err != nil {
			return 2, err
		}
		sitePath = info.Site
	}
	env, err := LoadEnv(ctx, sitePath, out)
	if err != nil {
		return 2, err
	}
	journal, err := OpenJournal(filepath.Join(runDir, "undo.jsonl"))
	if err != nil {
		return 2, err
	}
	logFile, err := os.OpenFile(filepath.Join(runDir, "log.txt"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return 2, err
	}
	defer logFile.Close()
	log := newLogger(io.MultiWriter(out, logFile))
	r := &run{site: env.Site, kube: env.Kube, ssh: env.SSH, nodes: env.Nodes, log: log, journal: journal}
	r.ansible = ansible.New(env.Site.Ansible, log.prefixed(""))
	pending := journal.Pending()
	log.printf("recover %s: %d pending undo entries", runDir, len(pending))
	left := journal.RunAll(ctx, r.undo, log.printf)
	if err := updateVerdicts(filepath.Join(runDir, "verdicts.json"), left); err != nil {
		log.printf("updating verdicts: %v", err)
	}
	if left > 0 {
		log.printf("%d undo entries still left", left)
		return 3, nil
	}
	log.printf("cleanup complete")
	return 0, nil
}

// updateVerdicts records the new undo count and recomputes the status. A run
// without verdicts lost its runner before it finished, which is an error.
func updateVerdicts(path string, left int) error {
	data, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		errs := []string{"the runner died before the run finished; cleanup was done by ktest recover"}
		return writeJSON(path, Verdicts{Status: computeStatus(nil, errs, left), Checks: []Check{}, Errors: errs, UndoLeft: left})
	}
	if err != nil {
		return err
	}
	var v Verdicts
	if err := json.Unmarshal(data, &v); err != nil {
		return fmt.Errorf("%s: %w", path, err)
	}
	v.UndoLeft = left
	v.Status = computeStatus(v.Checks, v.Errors, left)
	return writeJSON(path, v)
}
