package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/asdf57/ktest/internal/agent"
	"github.com/asdf57/ktest/internal/backend/ssh"
	"github.com/asdf57/ktest/internal/observe"
	"github.com/asdf57/ktest/internal/site"
)

// An observation runs ktest-agent samplers on some nodes for a window of the
// scenario. Each node's data comes in segments: one per boot. When the engine
// reboots a node, the running segment is stopped and pulled first, and a
// one-boot sampler is armed so the next segment starts early in the new boot,
// before containerd and kubelet.
type observation struct {
	id       int
	nodes    []string
	samplers []string
	flags    []string
	maxAge   time.Duration
	active   map[string]*segment
	results  map[string][]SegmentResult
}

type segment struct {
	seq    int
	unit   string
	dir    string // on the node
	undoID int
	boot   bool // started by the armed boot unit
}

// SegmentResult is one node's data for one boot.
type SegmentResult struct {
	Seq       int                       `json:"seq"`
	BootID    string                    `json:"boot_id"`
	FromBoot  bool                      `json:"from_boot"` // started by the armed one-boot sampler
	Started   float64                   `json:"started"`   // seconds since boot
	Stopped   float64                   `json:"stopped"`
	Path      string                    `json:"path"` // raw series, relative to the run dir
	Summaries map[string]map[string]any `json:"summaries"`
	Errors    map[string]string         `json:"errors,omitempty"`
}

type observeOptions struct {
	LockFile   string   `json:"lock_file"`
	LockEvery  any      `json:"lock_every"`
	ExecEvery  any      `json:"exec_every"`
	CNIBinDir  string   `json:"cni_bin_dir"`
	Watch      []string `json:"watch"`
	MetricsURL string   `json:"metrics_url"`
}

func (o observeOptions) flags() ([]string, error) {
	var flags []string
	add := func(name, value string) {
		if value != "" {
			flags = append(flags, "--"+name+"="+value)
		}
	}
	add("lock-file", o.LockFile)
	add("cni-bin-dir", o.CNIBinDir)
	add("metrics-url", o.MetricsURL)
	add("watch", strings.Join(o.Watch, ","))
	for name, v := range map[string]any{"lock-every": o.LockEvery, "exec-every": o.ExecEvery} {
		if v == nil {
			continue
		}
		d, err := ParseDuration(v)
		if err != nil {
			return nil, err
		}
		add(name, d.String())
	}
	return flags, nil
}

func (r *run) rpcObserveStart(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		Nodes       []string       `json:"nodes"`
		Samplers    []string       `json:"samplers"`
		Options     observeOptions `json:"options"`
		MaxDuration any            `json:"max_duration"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	for _, s := range p.Samplers {
		if !slices.Contains(agent.Samplers(), s) {
			return nil, &RPCError{Code: codeParams, Message: fmt.Sprintf("unknown sampler %q (known: %s)", s, strings.Join(agent.Samplers(), ", "))}
		}
	}
	if len(p.Samplers) == 0 || len(p.Nodes) == 0 {
		return nil, &RPCError{Code: codeParams, Message: "observe needs nodes and samplers"}
	}
	maxAge, err := durationOr(p.MaxDuration, 6*time.Hour)
	if err != nil {
		return nil, err
	}
	flags, err := p.Options.flags()
	if err != nil {
		return nil, &RPCError{Code: codeParams, Message: err.Error()}
	}
	r.mu.Lock()
	o := &observation{
		id:       len(r.observations) + 1,
		nodes:    p.Nodes,
		samplers: p.Samplers,
		flags:    flags,
		maxAge:   maxAge,
		active:   map[string]*segment{},
		results:  map[string][]SegmentResult{},
	}
	r.observations = append(r.observations, o)
	r.mu.Unlock()
	if r.dryRun {
		r.log.printf("DRY RUN observe %s on %s", strings.Join(p.Samplers, ","), strings.Join(p.Nodes, ","))
		return map[string]any{"id": o.id}, nil
	}
	for _, name := range p.Nodes {
		n, err := r.node(name)
		if err != nil {
			return nil, err
		}
		if err := r.startSegment(ctx, o, n); err != nil {
			return nil, fmt.Errorf("observe on %s: %w", name, err)
		}
	}
	r.results.Event("engine", "observe.start", "", map[string]any{"id": o.id, "samplers": p.Samplers, "nodes": p.Nodes})
	return map[string]any{"id": o.id}, nil
}

func (r *run) rpcObserveStop(ctx context.Context, raw json.RawMessage) (any, error) {
	var p struct {
		ID int `json:"id"`
	}
	if err := decode(raw, &p); err != nil {
		return nil, err
	}
	r.mu.Lock()
	var o *observation
	if p.ID >= 1 && p.ID <= len(r.observations) {
		o = r.observations[p.ID-1]
	}
	r.mu.Unlock()
	if o == nil {
		return nil, &RPCError{Code: codeParams, Message: fmt.Sprintf("no observation %d", p.ID)}
	}
	r.stopObservation(ctx, o)
	r.results.Event("engine", "observe.stop", "", map[string]any{"id": o.id})
	return map[string]any{"nodes": o.results}, nil
}

func (r *run) stopObservation(ctx context.Context, o *observation) {
	for _, name := range o.nodes {
		if o.active[name] == nil {
			continue
		}
		n, err := r.node(name)
		if err == nil {
			r.stopSegment(ctx, o, n)
		}
	}
}

func (r *run) unitName(o *observation, seq int) string {
	return fmt.Sprintf("ktest-agent-%s-o%d-s%d", r.id, o.id, seq)
}

func (r *run) nextSeq(o *observation, node string) int {
	return len(o.results[node]) + 1
}

// startSegment starts the samplers as a transient unit, capped by RuntimeMaxSec
// so a runner that dies never leaves them running.
func (r *run) startSegment(ctx context.Context, o *observation, n site.Node) error {
	path, err := r.ensureAgent(ctx, n)
	if err != nil {
		return err
	}
	seq := r.nextSeq(o, n.Name)
	unit := r.unitName(o, seq)
	dir := fmt.Sprintf("%s/o%d-s%d", r.nodeDir(), o.id, seq)
	undoID, err := r.journal.Push("stop "+unit+" on "+n.Name, UndoAction{Exec: &UndoExec{Node: n.Name, Cmd: "systemctl stop " + unit + " 2>/dev/null; true", Sudo: true}})
	if err != nil {
		return err
	}
	cmd := fmt.Sprintf("systemd-run --quiet --collect --unit=%s --property=RuntimeMaxSec=%d %s sample --out=%s --samplers=%s %s",
		unit, int(o.maxAge.Seconds()), path, dir, strings.Join(o.samplers, ","), quoteAll(o.flags))
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	res, err := r.ssh.Run(cctx, n, cmd, true, "")
	if err != nil {
		return err
	}
	if res.RC != 0 {
		return fmt.Errorf("starting %s: rc=%d %s", unit, res.RC, strings.TrimSpace(res.Stderr))
	}
	o.active[n.Name] = &segment{seq: seq, unit: unit, dir: dir, undoID: undoID}
	return nil
}

// stopSegment stops a node's samplers, pulls and summarizes their data.
func (r *run) stopSegment(ctx context.Context, o *observation, n site.Node) {
	s := o.active[n.Name]
	delete(o.active, n.Name)
	local := filepath.Join("series", n.Name, fmt.Sprintf("o%d-s%d", o.id, s.seq))
	result := SegmentResult{Seq: s.seq, FromBoot: s.boot, Path: local, Summaries: map[string]map[string]any{}, Errors: map[string]string{}}
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	res, err := r.ssh.Run(cctx, n, "systemctl stop "+s.unit+" 2>/dev/null; test -d "+s.dir, true, "")
	cancel()
	if err == nil && res.RC == 0 {
		r.journal.Release(s.undoID)
		err = r.pullDir(ctx, n, s.dir, filepath.Join(r.dir, local))
	} else if err == nil {
		err = fmt.Errorf("no data on the node (it rebooted without the engine knowing?)")
	}
	if err != nil {
		result.Errors["segment"] = err.Error()
		r.log.printf("observe %d on %s: segment %d lost: %v", o.id, n.Name, s.seq, err)
	} else {
		r.summarize(&result, filepath.Join(r.dir, local), o.samplers)
	}
	o.results[n.Name] = append(o.results[n.Name], result)
}

func (r *run) summarize(result *SegmentResult, dir string, samplers []string) {
	var meta struct {
		BootID  string  `json:"boot_id"`
		Started float64 `json:"started"`
		Stopped float64 `json:"stopped"`
	}
	if data, err := os.ReadFile(filepath.Join(dir, "meta.json")); err == nil {
		json.Unmarshal(data, &meta)
	}
	result.BootID, result.Started, result.Stopped = meta.BootID, meta.Started, meta.Stopped
	for _, s := range samplers {
		if msg, err := os.ReadFile(filepath.Join(dir, s+".error")); err == nil {
			result.Errors[s] = strings.TrimSpace(string(msg))
		}
		data, err := os.ReadFile(filepath.Join(dir, s+".jsonl"))
		if err != nil {
			continue
		}
		result.Summaries[s] = observe.Summarize(s, data)
	}
}

// beforeReboot stops and pulls the node's running segments and arms a
// one-boot sampler for each, so observing continues from early in the next boot.
func (r *run) beforeReboot(ctx context.Context, n site.Node) []*observation {
	r.mu.Lock()
	var paused []*observation
	for _, o := range r.observations {
		if o.active[n.Name] != nil {
			paused = append(paused, o)
		}
	}
	r.mu.Unlock()
	for _, o := range paused {
		r.stopSegment(ctx, o, n)
		if err := r.armBootSampler(ctx, o, n); err != nil {
			r.log.printf("observe %d: arming the boot sampler on %s failed (%v); observing resumes once SSH is back", o.id, n.Name, err)
		}
	}
	return paused
}

// afterReboot adopts the armed boot sampler of each paused observation, or
// starts a new segment when it did not run.
func (r *run) afterReboot(ctx context.Context, n site.Node, paused []*observation) {
	for _, o := range paused {
		seq := r.nextSeq(o, n.Name)
		unit := r.bootUnit(o)
		cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		res, err := r.ssh.Run(cctx, n, "systemctl is-active "+unit, true, "")
		cancel()
		if err == nil && strings.TrimSpace(res.Stdout) == "active" {
			o.active[n.Name] = &segment{seq: seq, unit: unit, dir: fmt.Sprintf("%s/boot-o%d", r.nodeDir(), o.id), boot: true, undoID: 0}
			r.log.printf("observe %d on %s: boot sampler running since early boot", o.id, n.Name)
			continue
		}
		r.log.printf("observe %d on %s: boot sampler did not run; starting samplers now", o.id, n.Name)
		if err := r.startSegment(ctx, o, n); err != nil {
			r.log.printf("observe %d on %s: %v", o.id, n.Name, err)
		}
	}
}

func (r *run) bootUnit(o *observation) string {
	return fmt.Sprintf("ktest-boot-%s-o%d.service", r.id, o.id)
}

// armBootSampler installs a unit that runs the samplers from early in the next
// boot, before containerd and kubelet. It runs for one boot only: it needs an
// arm file that its first start deletes, it stops after RuntimeMaxSec, and
// undo removes it. It only reads.
func (r *run) armBootSampler(ctx context.Context, o *observation, n site.Node) error {
	if _, err := r.ensureAgent(ctx, n); err != nil {
		return err
	}
	unit := r.bootUnit(o)
	dir := r.bootDir()
	unitFile := "/etc/systemd/system/" + unit
	cleanup := fmt.Sprintf("systemctl disable --now %s 2>/dev/null; rm -f %s; rm -rf %s; systemctl daemon-reload; true", unit, unitFile, dir)
	if _, err := r.journal.Push("remove boot sampler "+unit+" from "+n.Name, UndoAction{Exec: &UndoExec{Node: n.Name, Cmd: cleanup, Sudo: true}}); err != nil {
		return err
	}
	body := fmt.Sprintf(`[Unit]
Description=ktest boot sampler for run %[1]s (one boot only)
DefaultDependencies=no
After=local-fs.target
Before=containerd.service kubelet.service
ConditionPathExists=%[2]s/arm

[Service]
ExecStartPre=/bin/rm -f %[2]s/arm
ExecStart=%[2]s/ktest-agent sample --out=%[3]s/boot-o%[4]d --samplers=%[5]s %[6]s
RuntimeMaxSec=%[7]d

[Install]
WantedBy=sysinit.target
`, r.id, dir, r.nodeDir(), o.id, strings.Join(o.samplers, ","), quoteAll(o.flags), int(o.maxAge.Seconds()))
	script := fmt.Sprintf(`set -e
mkdir -p %[1]s
chmod 700 %[1]s
cp %[2]s/ktest-agent %[1]s/ktest-agent
cat > %[3]s
touch %[1]s/arm
systemctl daemon-reload
systemctl enable --quiet %[4]s`, dir, r.nodeDir(), unitFile, unit)
	cctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	res, err := r.ssh.Run(cctx, n, script, true, body)
	if err != nil {
		return err
	}
	if res.RC != 0 {
		return fmt.Errorf("rc=%d %s", res.RC, strings.TrimSpace(res.Stderr))
	}
	return nil
}

// stopAllObservations pulls every still-running segment (end of run).
func (r *run) stopAllObservations(ctx context.Context) {
	r.mu.Lock()
	observations := append([]*observation{}, r.observations...)
	r.mu.Unlock()
	for _, o := range observations {
		r.stopObservation(ctx, o)
	}
}

func quoteAll(args []string) string {
	quoted := make([]string, 0, len(args))
	for _, a := range args {
		quoted = append(quoted, ssh.Quote(a))
	}
	return strings.Join(quoted, " ")
}
