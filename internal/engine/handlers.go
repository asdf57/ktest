package engine

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"time"

	"github.com/asdf57/ktest/internal/backend/kube"
	"github.com/asdf57/ktest/internal/site"
)

func (r *run) methods() map[string]handler {
	return map[string]handler{
		"run.info":          r.rpcInfo,
		"run.error":         r.rpcError,
		"log":               r.rpcLog,
		"event":             r.rpcEvent,
		"check":             r.rpcCheck,
		"artifact.write":    r.rpcArtifact,
		"collect.register":  r.rpcCollect,
		"nodes.list":        r.rpcNodes,
		"inventory.get":     r.rpcInventory,
		"node.exec":         r.rpcExec,
		"node.boot_id":      r.rpcBootID,
		"node.reboot":       r.rpcReboot,
		"node.reboot.begin": r.rpcRebootBegin,
		"node.reboot.end":   r.rpcRebootEnd,
		"k8s.apply":         r.rpcApply,
		"k8s.get":           r.rpcGet,
		"k8s.list":          r.rpcList,
		"k8s.patch":         r.rpcPatch,
		"k8s.delete":        r.rpcDelete,
		"ansible.play":      r.rpcPlay,
		"undo.run":          r.rpcUndoRun,
		"undo.release":      r.rpcUndoRelease,
		"wait.node_ready":   r.rpcWaitNodeReady,
		"wait.pods_settled": r.rpcWaitPodsSettled,
		"observe.start":     r.rpcObserveStart,
		"observe.stop":      r.rpcObserveStop,
		"k8s.logs":          r.rpcLogs,
		"metric":            r.rpcMetric,
		"local.exec":        r.rpcLocalExec,
		"health.report":     r.rpcHealthReport,
		"collect.run":       r.rpcCollectRun,
		"run.status":        r.rpcRunStatus,
	}
}

func guardError(format string, args ...any) error {
	return &RPCError{Code: codeGuard, Message: fmt.Sprintf(format, args...)}
}

func (r *run) rpcInfo(ctx context.Context, _ json.RawMessage) (any, error) {
	return map[string]any{
		"run_id":    r.id,
		"run_label": r.label,
		"vars":      r.site.Vars,
		"health":    r.site.Health,
		"actions":   r.site.Actions,
		"run_dir":   r.dir,
		"scenario":  r.meta.Name,
		"params":    r.params,
		"dry_run":   r.dryRun,
	}, nil
}

func (r *run) rpcError(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Message string `json:"message"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	r.results.Error(p.Message)
	return nil, nil
}

func (r *run) rpcLog(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Message string `json:"message"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	r.log.printf("%s", p.Message)
	return nil, nil
}

func (r *run) rpcEvent(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Name  string         `json:"name"`
		Node  string         `json:"node"`
		Attrs map[string]any `json:"attrs"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	r.results.Event("scenario", p.Name, p.Node, p.Attrs)
	return nil, nil
}

func (r *run) rpcCheck(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Name     string `json:"name"`
		OK       bool   `json:"ok"`
		Severity string `json:"severity"`
		Node     string `json:"node"`
		Evidence any    `json:"evidence"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	if p.Severity == "" {
		p.Severity = "fail"
	}
	if p.Severity != "fail" && p.Severity != "warn" {
		return nil, &RPCError{Code: codeParams, Message: "severity must be fail or warn"}
	}
	verdict := r.results.Check(p.Name, p.OK, p.Severity, p.Node, p.Evidence)
	r.log.printf("check %s: %s", verdict, p.Name)
	return map[string]any{"verdict": verdict}, nil
}

func (r *run) rpcArtifact(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Name    string `json:"name"`
		Content string `json:"content"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	if !filepath.IsLocal(p.Name) {
		return nil, &RPCError{Code: codeParams, Message: "artifact name must be a relative path inside the run dir"}
	}
	path := filepath.Join(r.dir, "artifacts", p.Name)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return nil, err
	}
	return map[string]any{"path": path}, os.WriteFile(path, []byte(p.Content), 0o644)
}

func (r *run) rpcCollect(ctx context.Context, raw json.RawMessage) (any, error) {
	var c collector
	if err := decode(raw, &c); err != nil {
		return nil, err
	}
	if _, err := r.node(c.Node); err != nil {
		return nil, err
	}
	if !filepath.IsLocal(c.Name) {
		return nil, &RPCError{Code: codeParams, Message: "collector name must be a relative path"}
	}
	r.mu.Lock()
	r.collectors = append(r.collectors, c)
	r.mu.Unlock()
	return nil, nil
}

func (r *run) rpcNodes(ctx context.Context, _ json.RawMessage) (any, error) {
	return r.nodes, nil
}

// rpcInventory returns node groups and vars from the site's Ansible inventory,
// read on first use: runs that never ask don't pay for ansible-inventory.
func (r *run) rpcInventory(ctx context.Context, _ json.RawMessage) (any, error) {
	r.inventoryOnce.Do(func() {
		r.inventory, r.inventoryErr = r.ansible.Inventory(ctx)
	})
	return r.inventory, r.inventoryErr
}

type execParams struct {
	Node     string `json:"node"`
	Cmd      string `json:"cmd"`
	Sudo     *bool  `json:"sudo"`
	Timeout  any    `json:"timeout"`
	Stdin    string `json:"stdin"`
	Readonly bool   `json:"readonly"`
	Undo     string `json:"undo"`
}

func (r *run) rpcExec(ctx context.Context, raw json.RawMessage) (any, error) {
	var p execParams
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	n, err := r.node(p.Node)
	if err != nil {
		return nil, err
	}
	sudo := p.Sudo == nil || *p.Sudo
	timeout, err := durationOr(p.Timeout, time.Minute)
	if err != nil {
		return nil, err
	}
	if !p.Readonly {
		r.results.Event("engine", "node.exec", n.Name, map[string]any{"cmd": truncate(p.Cmd, 300)})
		if r.dryRun {
			r.log.printf("DRY RUN exec on %s: %s", n.Name, truncate(p.Cmd, 300))
			return map[string]any{"rc": 0, "stdout": "", "stderr": "", "dry_run": true}, nil
		}
	}
	undoID := 0
	if p.Undo != "" {
		undoID, err = r.journal.Push(fmt.Sprintf("exec on %s: %s", n.Name, truncate(p.Undo, 200)), UndoAction{Exec: &UndoExec{Node: n.Name, Cmd: p.Undo, Sudo: sudo}})
		if err != nil {
			return nil, err
		}
	}
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	res, err := r.ssh.Run(cctx, n, p.Cmd, sudo, p.Stdin)
	if err != nil {
		return nil, err
	}
	return map[string]any{"rc": res.RC, "stdout": res.Stdout, "stderr": res.Stderr, "duration": res.Duration, "undo_id": undoID}, nil
}

func (r *run) rpcBootID(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Node string `json:"node"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	n, err := r.node(p.Node)
	if err != nil {
		return nil, err
	}
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	id, err := r.ssh.BootID(cctx, n)
	if err != nil {
		return nil, err
	}
	return map[string]any{"boot_id": id}, nil
}

// confirm asks on the terminal before a capability guarded by require_confirm.
func (r *run) confirm(capability, node string) error {
	if r.yes || !slices.Contains(r.site.Guards.RequireConfirm, capability) {
		return nil
	}
	key := capability + "/" + node
	r.mu.Lock()
	done := r.confirmed[key]
	r.mu.Unlock()
	if done {
		return nil
	}
	tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
	if err != nil {
		return guardError("%s on %s needs confirmation and there is no terminal: pass --yes", capability, node)
	}
	defer tty.Close()
	fmt.Fprintf(tty, "\n>>> %s on node %s. Proceed? [y/N] ", capability, node)
	var answer string
	fmt.Fscanln(tty, &answer)
	if answer != "y" && answer != "Y" && answer != "yes" {
		return guardError("%s on %s was not confirmed", capability, node)
	}
	r.mu.Lock()
	r.confirmed[key] = true
	r.mu.Unlock()
	return nil
}

// disrupt marks a node as disrupted, enforcing max_disrupted.
// The node counts as disrupted until a wait.node_ready on it succeeds.
func (r *run) disrupt(n site.Node, capability string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.disrupted[n.Name] && len(r.disrupted) >= r.site.Guards.MaxDisrupted {
		return guardError("%s on %s refused: %d node(s) already disrupted (guards.max_disrupted=%d)", capability, n.Name, len(r.disrupted), r.site.Guards.MaxDisrupted)
	}
	r.disrupted[n.Name] = true
	return nil
}

// pendingReboot is a reboot between its start and the new boot ID: the boot ID
// before it and the observations paused for it.
type pendingReboot struct {
	via       string
	old       string
	requested time.Time
	deadline  time.Time
	paused    []*observation
}

type rebootParams struct {
	Node    string `json:"node"`
	Timeout any    `json:"timeout"`
	Via     string `json:"via"`   // node.reboot.begin: the site action that issues the reboot
	Error   string `json:"error"` // node.reboot.end: the action failed; give up on the reboot
}

// rpcReboot reboots through the site's node.reboot backend.
func (r *run) rpcReboot(ctx context.Context, raw json.RawMessage) (any, error) {
	backend := r.site.Backends["node.reboot"]
	n, pending, dry, err := r.startReboot(ctx, raw, backend.Name)
	if err != nil || dry != nil {
		return dry, err
	}
	switch backend.Name {
	case "ssh":
		cctx, cancel := context.WithTimeout(ctx, time.Minute)
		err = r.ssh.IssueReboot(cctx, n)
		cancel()
	case "ansible":
		cctx, cancel := context.WithDeadline(ctx, pending.deadline)
		err = r.ansible.Play(cctx, backend.Ansible.Play, n.Name, backend.Ansible.Vars, nil)
		cancel()
	case "exec":
		cctx, cancel := context.WithDeadline(ctx, pending.deadline)
		var res localResult
		res, err = r.localRun(cctx, backend.Exec.Command, map[string]string{"KTEST_NODE": n.Name, "KTEST_NODE_ADDRESS": n.Address, "KTEST_BOOT_ID": pending.old}, true)
		cancel()
		if err == nil && res.RC != 0 {
			err = fmt.Errorf("rc=%d", res.RC)
		}
	default:
		err = fmt.Errorf("unknown node.reboot backend %q", backend.Name)
	}
	if err != nil {
		r.abandonReboot(ctx, n, pending, err.Error())
		return nil, fmt.Errorf("reboot of %s via %s: %w", n.Name, backend.Name, err)
	}
	return r.awaitReboot(ctx, n, pending)
}

// rpcRebootBegin starts a reboot that a site action issues (ktest.action(reboots=True)):
// the guards pass, the boot ID is noted and observations are handed to the next boot.
// node.reboot.end then waits for the new boot ID.
func (r *run) rpcRebootBegin(ctx context.Context, raw json.RawMessage) (any, error) {
	n, pending, dry, err := r.startReboot(ctx, raw, "")
	if err != nil || dry != nil {
		return dry, err
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.reboots[n.Name] != nil {
		return nil, &RPCError{Code: codeParams, Message: fmt.Sprintf("a reboot of %s is already in progress", n.Name)}
	}
	r.reboots[n.Name] = pending
	return map[string]any{"boot_id": pending.old}, nil
}

func (r *run) rpcRebootEnd(ctx context.Context, raw json.RawMessage) (any, error) {
	var p rebootParams
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	if r.dryRun {
		return map[string]any{"dry_run": true}, nil
	}
	n, err := r.node(p.Node)
	if err != nil {
		return nil, err
	}
	r.mu.Lock()
	pending := r.reboots[n.Name]
	delete(r.reboots, n.Name)
	r.mu.Unlock()
	if pending == nil {
		return nil, &RPCError{Code: codeParams, Message: fmt.Sprintf("no reboot of %s was begun", n.Name)}
	}
	if p.Error != "" {
		r.abandonReboot(ctx, n, pending, p.Error)
		return nil, nil
	}
	return r.awaitReboot(ctx, n, pending)
}

// startReboot checks the guards, notes the boot ID and pauses observations of the node.
// In --dry-run it returns only the dry-run result.
func (r *run) startReboot(ctx context.Context, raw json.RawMessage, backend string) (site.Node, *pendingReboot, any, error) {
	var p rebootParams
	if err := decode(raw, &p); err != nil {
		return site.Node{}, nil, nil, err
	}
	n, err := r.node(p.Node)
	if err != nil {
		return n, nil, nil, err
	}
	timeout, err := durationOr(p.Timeout, 15*time.Minute)
	if err != nil {
		return n, nil, nil, err
	}
	via := backend
	if p.Via != "" {
		via = "action " + p.Via
	}
	if r.dryRun {
		r.log.printf("DRY RUN reboot %s via %s", n.Name, via)
		return n, nil, map[string]any{"dry_run": true}, nil
	}
	if err := r.confirm("node.reboot", n.Name); err != nil {
		return n, nil, nil, err
	}
	if err := r.disrupt(n, "node.reboot"); err != nil {
		return n, nil, nil, err
	}
	idCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	old, err := r.ssh.BootID(idCtx, n)
	cancel()
	if err != nil {
		return n, nil, nil, fmt.Errorf("reading boot ID before the reboot: %w", err)
	}
	pending := &pendingReboot{via: via, old: old, requested: time.Now(), deadline: time.Now().Add(timeout)}
	r.log.printf("rebooting %s via %s (boot_id %s)", n.Name, via, old)
	r.results.Event("engine", "reboot.requested", n.Name, map[string]any{"backend": via, "boot_id": old})
	pending.paused = r.beforeReboot(ctx, n)
	return n, pending, nil, nil
}

// abandonReboot is the end of a reboot that was never issued: observations continue in this boot.
func (r *run) abandonReboot(ctx context.Context, n site.Node, pending *pendingReboot, reason string) {
	r.results.Event("engine", "reboot.failed", n.Name, map[string]any{"backend": pending.via, "error": truncate(reason, 300)})
	r.afterReboot(ctx, n, pending.paused)
}

// awaitReboot succeeds only when the node answers with a different boot ID.
func (r *run) awaitReboot(ctx context.Context, n site.Node, pending *pendingReboot) (any, error) {
	issued := time.Now().UTC()
	r.results.Event("engine", "reboot.issued", n.Name, nil)
	var down time.Time
	first := true
	for {
		if time.Now().After(pending.deadline) {
			return nil, fmt.Errorf("reboot of %s: boot ID still %s after %s (down seen: %v)", n.Name, pending.old, pending.deadline.Sub(pending.requested).Round(time.Second), !down.IsZero())
		}
		// Check before sleeping: an exec, ansible or action backend returns once the node is back, and
		// the clock of "N s after the reboot" starts when the new boot ID is first seen.
		if !first {
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(3 * time.Second):
			}
		}
		first = false
		cctx, cancel := context.WithTimeout(ctx, 15*time.Second)
		id, err := r.ssh.BootID(cctx, n)
		cancel()
		if err != nil {
			if down.IsZero() {
				down = time.Now().UTC()
				r.results.Event("engine", "node.unreachable", n.Name, nil)
				r.log.printf("%s is down", n.Name)
			}
			continue
		}
		if id != pending.old {
			up := time.Now().UTC()
			r.results.Event("engine", "node.booted", n.Name, map[string]any{"boot_id": id})
			r.log.printf("%s is back with boot_id %s, %.0fs after the reboot was requested", n.Name, id, up.Sub(pending.requested).Seconds())
			r.afterReboot(ctx, n, pending.paused)
			return map[string]any{
				"node":        n.Name,
				"old_boot_id": pending.old,
				"new_boot_id": id,
				"issued_at":   issued,
				"down_at":     nullTime(down),
				"up_at":       up,
			}, nil
		}
	}
}

func (r *run) rpcApply(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Manifest string `json:"manifest"`
		Undo     *bool  `json:"undo"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	withUndo := p.Undo == nil || *p.Undo
	objs, err := kube.Decode(p.Manifest)
	if err != nil {
		return nil, &RPCError{Code: codeParams, Message: err.Error()}
	}
	refs := []kube.Ref{}
	undoIDs := []int{}
	for _, obj := range objs {
		ref, err := r.kube.RefOf(obj)
		if err != nil {
			return nil, err
		}
		if withUndo {
			owner, exists, err := r.kube.Owner(ctx, ref)
			if err != nil {
				return nil, err
			}
			if exists && owner != r.label {
				return nil, guardError("%s already exists and was not created by this run; undo would delete it. Pass undo=False to change it without undo", ref)
			}
		}
		r.results.Event("engine", "k8s.apply", "", map[string]any{"ref": ref.String()})
		if r.dryRun {
			r.log.printf("DRY RUN apply %s", ref)
			refs = append(refs, ref)
			continue
		}
		if withUndo {
			id, err := r.journal.Push("delete "+ref.String(), UndoAction{K8sDelete: &ref})
			if err != nil {
				return nil, err
			}
			undoIDs = append(undoIDs, id)
		}
		label := ""
		if withUndo {
			label = r.label
		}
		if _, err := r.kube.Apply(ctx, obj, label); err != nil {
			return nil, err
		}
		refs = append(refs, ref)
	}
	return map[string]any{"refs": refs, "undo_ids": undoIDs}, nil
}

func (r *run) rpcGet(ctx context.Context, raw json.RawMessage) (any, error) {
	var ref kube.Ref
	if err := decode(raw, &ref); err != nil {
		return nil, err
	}
	obj, err := r.kube.Get(ctx, ref)
	if err != nil {
		return nil, err
	}
	if obj == nil {
		return map[string]any{"object": nil}, nil
	}
	return map[string]any{"object": obj.Object}, nil
}

func (r *run) rpcList(ctx context.Context, raw json.RawMessage) (any, error) {
	var o kube.ListOptions
	if err := decode(raw, &o); err != nil {
		return nil, err
	}
	items, err := r.kube.List(ctx, o)
	if err != nil {
		return nil, err
	}
	return map[string]any{"items": items}, nil
}

func (r *run) rpcPatch(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Ref       kube.Ref `json:"ref"`
		Type      string   `json:"type"`
		Patch     any      `json:"patch"`
		UndoPatch any      `json:"undo_patch"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	if p.Type == "" {
		p.Type = "merge"
	}
	r.results.Event("engine", "k8s.patch", "", map[string]any{"ref": p.Ref.String(), "patch": p.Patch})
	if r.dryRun {
		r.log.printf("DRY RUN patch %s: %s", p.Ref, compactJSON(p.Patch))
		return map[string]any{"dry_run": true}, nil
	}
	undoID := 0
	if p.UndoPatch != nil {
		id, err := r.journal.Push("patch "+p.Ref.String()+" back", UndoAction{K8sPatch: &UndoPatch{Ref: p.Ref, Type: p.Type, Patch: p.UndoPatch}})
		if err != nil {
			return nil, err
		}
		undoID = id
	}
	return map[string]any{"undo_id": undoID}, r.kube.Patch(ctx, p.Ref, p.Type, p.Patch)
}

func (r *run) rpcDelete(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Ref  kube.Ref `json:"ref"`
		Wait any      `json:"wait"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	wait, err := durationOr(p.Wait, 0)
	if err != nil {
		return nil, err
	}
	r.results.Event("engine", "k8s.delete", "", map[string]any{"ref": p.Ref.String()})
	if r.dryRun {
		r.log.printf("DRY RUN delete %s", p.Ref)
		return map[string]any{"dry_run": true}, nil
	}
	return nil, r.kube.Delete(ctx, p.Ref, wait)
}

func (r *run) rpcPlay(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Play      string            `json:"play"`
		Limit     string            `json:"limit"`
		Vars      map[string]any    `json:"vars"`
		UndoPlay  string            `json:"undo_play"`
		UndoLimit string            `json:"undo_limit"`
		UndoVars  map[string]any    `json:"undo_vars"`
		Env       map[string]string `json:"env"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	if err := r.ansible.Available(); err != nil {
		return nil, err
	}
	if _, err := os.Stat(r.ansible.Resolve(p.Play)); err != nil {
		return nil, &RPCError{Code: codeParams, Message: fmt.Sprintf("play %s: %v", p.Play, err)}
	}
	r.results.Event("engine", "ansible.play", p.Limit, map[string]any{"play": p.Play, "vars": p.Vars})
	if r.dryRun {
		r.log.printf("DRY RUN play %s limit=%s vars=%s", p.Play, p.Limit, compactJSON(p.Vars))
		return map[string]any{"dry_run": true}, nil
	}
	undoID := 0
	if p.UndoPlay != "" || p.UndoVars != nil {
		action := UndoAnsible{Play: p.UndoPlay, Limit: p.UndoLimit, Vars: p.UndoVars, Env: p.Env}
		if action.Play == "" {
			action.Play = p.Play
		}
		if action.Limit == "" {
			action.Limit = p.Limit
		}
		id, err := r.journal.Push(fmt.Sprintf("play %s limit=%s vars=%s", action.Play, action.Limit, compactJSON(action.Vars)), UndoAction{Ansible: &action})
		if err != nil {
			return nil, err
		}
		undoID = id
	}
	return map[string]any{"undo_id": undoID}, r.ansible.Play(ctx, p.Play, p.Limit, p.Vars, p.Env)
}

func (r *run) rpcUndoRun(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		ID int `json:"id"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	return nil, r.journal.RunOne(ctx, p.ID, r.undo)
}

func (r *run) rpcUndoRelease(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		ID int `json:"id"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	return nil, r.journal.Release(p.ID)
}

// undo performs one journalled undo action.
func (r *run) undo(ctx context.Context, a UndoAction) error {
	switch {
	case a.K8sDelete != nil:
		return r.kube.Delete(ctx, *a.K8sDelete, 5*time.Minute)
	case a.K8sPatch != nil:
		return r.kube.Patch(ctx, a.K8sPatch.Ref, a.K8sPatch.Type, a.K8sPatch.Patch)
	case a.Ansible != nil:
		return r.ansible.Play(ctx, a.Ansible.Play, a.Ansible.Limit, a.Ansible.Vars, a.Ansible.Env)
	case a.Exec != nil:
		n, err := r.node(a.Exec.Node)
		if err != nil {
			return err
		}
		cctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
		defer cancel()
		res, err := r.ssh.Run(cctx, n, a.Exec.Cmd, a.Exec.Sudo, "")
		if err != nil {
			return err
		}
		if res.RC != 0 {
			return fmt.Errorf("rc=%d %s", res.RC, truncate(res.Stderr, 500))
		}
		return nil
	}
	return fmt.Errorf("empty undo action")
}

func (r *run) rpcWaitNodeReady(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Node    string `json:"node"`
		BootID  string `json:"boot_id"`
		Timeout any    `json:"timeout"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	n, err := r.node(p.Node)
	if err != nil {
		return nil, err
	}
	timeout, err := durationOr(p.Timeout, 10*time.Minute)
	if err != nil {
		return nil, err
	}
	start := time.Now()
	var last any
	for {
		st, err := r.kube.NodeStatus(ctx, n.Name)
		if err != nil {
			last = err.Error()
		} else {
			last = st
			if st.Ready && (p.BootID == "" || st.BootID == p.BootID) {
				r.mu.Lock()
				delete(r.disrupted, n.Name)
				r.mu.Unlock()
				r.results.Event("engine", "node.ready", n.Name, map[string]any{"boot_id": st.BootID})
				return map[string]any{"ok": true, "elapsed": time.Since(start).Seconds(), "state": st}, nil
			}
		}
		if time.Since(start) > timeout {
			return map[string]any{"ok": false, "elapsed": time.Since(start).Seconds(), "state": last}, nil
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(2 * time.Second):
		}
	}
}

func (r *run) rpcWaitPodsSettled(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Node      string `json:"node"`
		Namespace string `json:"namespace"`
		Timeout   any    `json:"timeout"`
		Interval  any    `json:"interval"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	n, err := r.node(p.Node)
	if err != nil {
		return nil, err
	}
	timeout, err := durationOr(p.Timeout, 10*time.Minute)
	if err != nil {
		return nil, err
	}
	interval, err := durationOr(p.Interval, 5*time.Second)
	if err != nil {
		return nil, err
	}
	start := time.Now()
	for {
		states, err := r.kube.PodsOnNode(ctx, n.Name, p.Namespace)
		state := map[string]any{}
		settled := false
		if err != nil {
			state["error"] = err.Error()
		} else {
			unsettled := []kube.PodState{}
			for _, s := range states {
				if !s.Settled {
					unsettled = append(unsettled, s)
				}
			}
			settled = len(unsettled) == 0
			if len(unsettled) > 20 {
				unsettled = unsettled[:20]
			}
			state["counts"] = kube.CountStates(states)
			state["summary"] = kube.FormatCounts(kube.CountStates(states))
			state["unsettled"] = unsettled
			state["pods"] = len(states)
		}
		if settled {
			r.results.Event("engine", "pods.settled", n.Name, map[string]any{"pods": state["pods"]})
			return map[string]any{"ok": true, "elapsed": time.Since(start).Seconds(), "state": state}, nil
		}
		if time.Since(start) > timeout {
			return map[string]any{"ok": false, "elapsed": time.Since(start).Seconds(), "state": state}, nil
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(interval):
		}
	}
}

func durationOr(v any, fallback time.Duration) (time.Duration, error) {
	if v == nil {
		return fallback, nil
	}
	d, err := ParseDuration(v)
	if err != nil {
		return 0, &RPCError{Code: codeParams, Message: err.Error()}
	}
	return d, nil
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n] + "..."
}

func nullTime(t time.Time) any {
	if t.IsZero() {
		return nil
	}
	return t
}

func (r *run) rpcLogs(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Namespace string `json:"namespace"`
		Pod       string `json:"pod"`
		Container string `json:"container"`
		Previous  bool   `json:"previous"`
		Since     any    `json:"since"`
		Tail      *int64 `json:"tail"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	since, err := durationOr(p.Since, 0)
	if err != nil {
		return nil, err
	}
	text, err := r.kube.Logs(ctx, p.Namespace, p.Pod, p.Container, p.Previous, since, p.Tail)
	if err != nil {
		return nil, err
	}
	return map[string]any{"text": text}, nil
}

func (r *run) rpcMetric(ctx context.Context, raw json.RawMessage) (any, error) {
	var m Metric
	if err := decode(raw, &m); err != nil {
		return nil, err
	}
	if m.Name == "" {
		return nil, &RPCError{Code: codeParams, Message: "metric needs a name"}
	}
	r.results.Metric(m)
	return nil, nil
}

type localResult struct {
	RC       int     `json:"rc"`
	Stdout   string  `json:"stdout"`
	Stderr   string  `json:"stderr"`
	Duration float64 `json:"duration"`
}

// localRun runs sh -c cmd on the runner, in the site file's directory. With
// stream, every output line also goes to the run log.
func (r *run) localRun(ctx context.Context, cmd string, env map[string]string, stream bool) (localResult, error) {
	c := exec.CommandContext(ctx, "sh", "-c", cmd)
	c.Dir = filepath.Dir(r.site.Path)
	c.Env = os.Environ()
	for k, v := range env {
		c.Env = append(c.Env, k+"="+v)
	}
	var stdout, stderr bytes.Buffer
	c.Stdout = &stdout
	c.Stderr = &stderr
	if stream {
		c.Stdout = io.MultiWriter(&stdout, r.log.prefixed("local| "))
		c.Stderr = io.MultiWriter(&stderr, r.log.prefixed("local| "))
	}
	start := time.Now()
	err := c.Run()
	res := localResult{Stdout: stdout.String(), Stderr: stderr.String(), Duration: time.Since(start).Seconds()}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		res.RC = exitErr.ExitCode()
		return res, nil
	}
	return res, err
}

func (r *run) rpcLocalExec(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Cmd      string            `json:"cmd"`
		Timeout  any               `json:"timeout"`
		Readonly bool              `json:"readonly"`
		Env      map[string]string `json:"env"`
		Stream   bool              `json:"stream"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	timeout, err := durationOr(p.Timeout, time.Minute)
	if err != nil {
		return nil, err
	}
	if !p.Readonly {
		r.results.Event("engine", "local.exec", "", map[string]any{"cmd": truncate(p.Cmd, 300)})
		if r.dryRun {
			r.log.printf("DRY RUN local: %s", truncate(p.Cmd, 300))
			return localResult{}, nil
		}
	}
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	return r.localRun(cctx, p.Cmd, p.Env, p.Stream)
}

func (r *run) rpcHealthReport(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Phase    string          `json:"phase"`
		Findings []HealthFinding `json:"findings"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	for i := range p.Findings {
		p.Findings[i].Phase = p.Phase
	}
	r.results.Health(p.Findings)
	return nil, nil
}

// rpcCollectRun runs the collectors now (before recovery changes the state they should capture).
func (r *run) rpcCollectRun(ctx context.Context, _ json.RawMessage) (any, error) {
	r.mu.Lock()
	already := r.collected
	r.collected = true
	r.mu.Unlock()
	if !already {
		r.collect(ctx)
	}
	return nil, nil
}

func (r *run) rpcRunStatus(ctx context.Context, _ json.RawMessage) (any, error) {
	failed, errs := r.results.Counts()
	return map[string]any{"failed_checks": failed, "errors": errs}, nil
}
