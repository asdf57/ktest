package engine

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sort"
	"sync"
	"time"

	"github.com/asdf57/ktest/internal/backend/kube"
)

// Undo states. An entry is journalled as pending before its action runs, so a
// runner that dies mid-action still leaves the undo to replay.
const (
	undoPending  = "pending"
	undoDone     = "done"
	undoFailed   = "failed"
	undoReleased = "released"
)

// UndoAction is one way of reverting a change. Exactly one field is set.
type UndoAction struct {
	K8sDelete *kube.Ref    `json:"k8s_delete,omitempty"`
	K8sPatch  *UndoPatch   `json:"k8s_patch,omitempty"`
	Ansible   *UndoAnsible `json:"ansible,omitempty"`
	Exec      *UndoExec    `json:"exec,omitempty"`
}

type UndoPatch struct {
	Ref   kube.Ref `json:"ref"`
	Type  string   `json:"type"`
	Patch any      `json:"patch"`
}

type UndoAnsible struct {
	Play  string            `json:"play"`
	Limit string            `json:"limit,omitempty"`
	Vars  map[string]any    `json:"vars,omitempty"`
	Env   map[string]string `json:"env,omitempty"`
}

type UndoExec struct {
	Node string `json:"node"`
	Cmd  string `json:"cmd"`
	Sudo bool   `json:"sudo"`
}

// UndoEntry is one line of undo.jsonl. Later lines for the same ID update its state.
type UndoEntry struct {
	ID     int         `json:"id"`
	Desc   string      `json:"desc,omitempty"`
	Action *UndoAction `json:"action,omitempty"`
	State  string      `json:"state"`
	Error  string      `json:"error,omitempty"`
	TS     time.Time   `json:"ts"`
}

// Journal is the append-only undo log of a run.
type Journal struct {
	mu      sync.Mutex
	path    string
	entries map[int]*UndoEntry
	next    int
}

// OpenJournal opens (or creates) a run's undo journal and loads its entries.
func OpenJournal(path string) (*Journal, error) {
	j := &Journal{path: path, entries: map[int]*UndoEntry{}, next: 1}
	f, err := os.Open(path)
	if errors.Is(err, os.ErrNotExist) {
		return j, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 64*1024), 16*1024*1024)
	for scanner.Scan() {
		var e UndoEntry
		if err := json.Unmarshal(scanner.Bytes(), &e); err != nil {
			return nil, fmt.Errorf("%s: %w", path, err)
		}
		cur, ok := j.entries[e.ID]
		if !ok {
			copied := e
			j.entries[e.ID] = &copied
		} else {
			cur.State = e.State
			cur.Error = e.Error
		}
		if e.ID >= j.next {
			j.next = e.ID + 1
		}
	}
	return j, scanner.Err()
}

func (j *Journal) write(e UndoEntry) error {
	f, err := os.OpenFile(j.path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	data, err := json.Marshal(e)
	if err != nil {
		f.Close()
		return err
	}
	if _, err := f.Write(append(data, '\n')); err != nil {
		f.Close()
		return err
	}
	if err := f.Sync(); err != nil {
		f.Close()
		return err
	}
	return f.Close()
}

// Push journals a pending undo and returns its ID. Call it before the change.
func (j *Journal) Push(desc string, action UndoAction) (int, error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	e := UndoEntry{ID: j.next, Desc: desc, Action: &action, State: undoPending, TS: time.Now().UTC()}
	if err := j.write(e); err != nil {
		return 0, fmt.Errorf("writing undo journal: %w", err)
	}
	j.next++
	j.entries[e.ID] = &e
	return e.ID, nil
}

func (j *Journal) mark(id int, state string, cause error) error {
	j.mu.Lock()
	defer j.mu.Unlock()
	e, ok := j.entries[id]
	if !ok {
		return fmt.Errorf("no undo entry %d", id)
	}
	update := UndoEntry{ID: id, State: state, TS: time.Now().UTC()}
	if cause != nil {
		update.Error = cause.Error()
	}
	if err := j.write(update); err != nil {
		return err
	}
	e.State = state
	e.Error = update.Error
	return nil
}

// Release drops an undo without running it (the change is meant to stay).
func (j *Journal) Release(id int) error {
	return j.mark(id, undoReleased, nil)
}

// Pending returns the entries still to undo, newest first.
func (j *Journal) Pending() []UndoEntry {
	j.mu.Lock()
	defer j.mu.Unlock()
	var out []UndoEntry
	for _, e := range j.entries {
		if e.State == undoPending || e.State == undoFailed {
			out = append(out, *e)
		}
	}
	sort.Slice(out, func(a, b int) bool { return out[a].ID > out[b].ID })
	return out
}

// RunOne runs a single pending undo now.
func (j *Journal) RunOne(ctx context.Context, id int, do func(context.Context, UndoAction) error) error {
	j.mu.Lock()
	e, ok := j.entries[id]
	j.mu.Unlock()
	if !ok {
		return fmt.Errorf("no undo entry %d", id)
	}
	if e.State != undoPending && e.State != undoFailed {
		return fmt.Errorf("undo %d is already %s", id, e.State)
	}
	err := do(ctx, *e.Action)
	if err != nil {
		if markErr := j.mark(id, undoFailed, err); markErr != nil {
			return errors.Join(err, markErr)
		}
		return err
	}
	return j.mark(id, undoDone, nil)
}

// RunAll runs every pending undo newest first and keeps going past failures.
// It returns the number of entries left undone.
func (j *Journal) RunAll(ctx context.Context, do func(context.Context, UndoAction) error, log func(string, ...any)) int {
	for _, e := range j.Pending() {
		if ctx.Err() != nil {
			log("undo aborted: %d entries left (run `ktest recover`)", len(j.Pending()))
			break
		}
		log("undo %d: %s", e.ID, e.Desc)
		if err := j.RunOne(ctx, e.ID, do); err != nil {
			log("undo %d FAILED: %v", e.ID, err)
		}
	}
	return len(j.Pending())
}
