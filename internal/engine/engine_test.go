package engine

import (
	"context"
	"errors"
	"path/filepath"
	"testing"
	"time"

	"github.com/asdf57/ktest/internal/backend/kube"
)

func TestJournalSurvivesReopenAndRunsNewestFirst(t *testing.T) {
	path := filepath.Join(t.TempDir(), "undo.jsonl")
	j, err := OpenJournal(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"a", "b", "c"} {
		ref := kube.Ref{APIVersion: "v1", Kind: "ConfigMap", Namespace: "default", Name: name}
		if _, err := j.Push("delete "+name, UndoAction{K8sDelete: &ref}); err != nil {
			t.Fatal(err)
		}
	}
	if err := j.Release(2); err != nil {
		t.Fatal(err)
	}

	// A runner that died: a fresh process reopens the journal.
	j, err = OpenJournal(path)
	if err != nil {
		t.Fatal(err)
	}
	var order []string
	fail := true
	do := func(ctx context.Context, a UndoAction) error {
		order = append(order, a.K8sDelete.Name)
		if a.K8sDelete.Name == "c" && fail {
			return errors.New("api down")
		}
		return nil
	}
	left := j.RunAll(context.Background(), do, func(string, ...any) {})
	if left != 1 || len(order) != 2 || order[0] != "c" || order[1] != "a" {
		t.Fatalf("left=%d order=%v, want 1 [c a]", left, order)
	}

	// A failed undo stays pending for `ktest recover`.
	fail = false
	j, err = OpenJournal(path)
	if err != nil {
		t.Fatal(err)
	}
	if left := j.RunAll(context.Background(), do, func(string, ...any) {}); left != 0 {
		t.Fatalf("left=%d after recover, want 0", left)
	}
	j, _ = OpenJournal(path)
	if p := j.Pending(); len(p) != 0 {
		t.Fatalf("pending after recover: %+v", p)
	}
	if id, _ := j.Push("next", UndoAction{Exec: &UndoExec{Node: "n", Cmd: "true"}}); id != 4 {
		t.Fatalf("next id %d, want 4", id)
	}
}

func TestResolveParams(t *testing.T) {
	meta := Meta{Name: "s", Params: map[string]ParamSpec{
		"loops":  {Type: "int", Default: float64(0), HasDef: true},
		"wait":   {Type: "duration", Default: "30m", HasDef: true},
		"mode":   {Type: "str", Default: "a", HasDef: true, Choices: []any{"a", "b"}},
		"flag":   {Type: "bool", Default: true, HasDef: true},
		"needed": {Type: "str"},
	}}
	got, err := ResolveParams(meta, []string{"loops=64", "wait=90s", "mode=b", "flag=false", "needed=x"})
	if err != nil {
		t.Fatal(err)
	}
	if got["loops"] != 64 || got["wait"] != "90s" || got["mode"] != "b" || got["flag"] != false || got["needed"] != "x" {
		t.Fatalf("got %v", got)
	}
	for _, bad := range [][]string{
		{"needed=x", "loops=many"},
		{"needed=x", "mode=c"},
		{"needed=x", "nope=1"},
		{"needed=x", "wait=soon"},
		{},
	} {
		if _, err := ResolveParams(meta, bad); err == nil {
			t.Errorf("%v: want error", bad)
		}
	}
}

func TestParseDuration(t *testing.T) {
	for in, want := range map[any]time.Duration{"10m": 10 * time.Minute, "90": 90 * time.Second, float64(1.5): 1500 * time.Millisecond, nil: 0} {
		got, err := ParseDuration(in)
		if err != nil || got != want {
			t.Errorf("%v: got %v %v, want %v", in, got, err, want)
		}
	}
}

func TestComputeStatus(t *testing.T) {
	pass := []Check{{Verdict: "pass"}, {Verdict: "warn"}}
	fail := append(pass, Check{Verdict: "fail"})
	cases := []struct {
		checks []Check
		errs   []string
		left   int
		want   string
	}{
		{pass, nil, 0, statusPassed},
		{fail, nil, 0, statusFailed},
		{pass, []string{"boom"}, 0, statusError},
		{fail, []string{"boom"}, 2, statusIncomplete},
	}
	for _, c := range cases {
		if got := computeStatus(c.checks, c.errs, c.left); got != c.want {
			t.Errorf("got %s, want %s", got, c.want)
		}
	}
}
