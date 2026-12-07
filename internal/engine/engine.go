// Package engine runs a scenario: it starts the Python test as a child
// process, serves its SDK calls, and on every exit path runs collectors and the
// undo journal, then writes the verdicts.
package engine

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/asdf57/ktest/internal/backend/ansible"
	"github.com/asdf57/ktest/internal/backend/kube"
	"github.com/asdf57/ktest/internal/backend/ssh"
	"github.com/asdf57/ktest/internal/site"
)

// Options for one `ktest run`.
type Options struct {
	SitePath string
	Scenario string
	Sets     []string
	DryRun   bool
	Yes      bool
	Out      io.Writer
}

// interrupted is set when a run was stopped by a signal, so a sweep stops instead of going on.
var interrupted atomic.Bool

// run is the state of one scenario run.
type run struct {
	id       string
	label    string // ktest.io/run value: short enough for a label (63 chars)
	dir      string
	scenario string
	site     *site.Site
	nodes    []site.Node
	kube     *kube.Client
	ssh      *ssh.Client
	ansible  *ansible.Runner
	journal  *Journal
	results  *Results
	meta     Meta
	params   map[string]any
	dryRun   bool
	yes      bool
	log      *logger

	mu           sync.Mutex
	disrupted    map[string]bool
	reboots      map[string]*pendingReboot // begun by a site action, not yet ended
	confirmed    map[string]bool
	collectors   []collector
	observations []*observation
	agentUndo    map[string]bool // nodes whose agent cleanup is journalled
	collected    bool            // collectors already ran (collect.run before recovery)

	inventoryOnce sync.Once // inventory.get reads the Ansible inventory at most once per run
	inventory     *ansible.Inventory
	inventoryErr  error
}

type collector struct {
	Name string `json:"name"`
	Node string `json:"node"`
	Cmd  string `json:"cmd"`
	Sudo bool   `json:"sudo"`
}

// Env holds what every command needs: the site, its clients and resolved nodes.
type Env struct {
	Site  *site.Site
	Kube  *kube.Client
	SSH   *ssh.Client
	Nodes []site.Node
}

// LoadEnv loads the site, connects to the cluster and resolves the nodes.
func LoadEnv(ctx context.Context, sitePath string, warn io.Writer) (*Env, error) {
	s, err := site.Load(sitePath)
	if err != nil {
		return nil, err
	}
	k, err := kube.New(s.Kubeconfig)
	if err != nil {
		return nil, err
	}
	discovered, err := k.DiscoverNodes(ctx)
	if err != nil {
		return nil, err
	}
	nodes, warnings, err := s.Resolve(discovered)
	for _, w := range warnings {
		fmt.Fprintln(warn, "warning:", w)
	}
	if err != nil {
		return nil, err
	}
	return &Env{Site: s, Kube: k, SSH: ssh.New(s.SSH), Nodes: nodes}, nil
}

// Run executes one scenario and returns the process exit code.
func Run(ctx context.Context, opts Options) (int, error) {
	scenario, err := filepath.Abs(opts.Scenario)
	if err != nil {
		return 2, err
	}
	meta, err := Describe(ctx, scenario)
	if err != nil {
		return 2, err
	}
	params, err := ResolveParams(meta, opts.Sets)
	if err != nil {
		return 2, err
	}
	env, err := LoadEnv(ctx, opts.SitePath, opts.Out)
	if err != nil {
		return 2, err
	}
	code, _, err := runScenario(ctx, env, scenario, meta, params, opts)
	return code, err
}

// runScenario runs a described scenario against a loaded environment; it returns the exit code and run dir.
func runScenario(ctx context.Context, env *Env, scenario string, meta Meta, params map[string]any, opts Options) (int, string, error) {
	r := &run{
		scenario:  scenario,
		site:      env.Site,
		nodes:     env.Nodes,
		kube:      env.Kube,
		ssh:       env.SSH,
		meta:      meta,
		params:    params,
		dryRun:    opts.DryRun,
		yes:       opts.Yes,
		disrupted: map[string]bool{},
		reboots:   map[string]*pendingReboot{},
		confirmed: map[string]bool{},
		agentUndo: map[string]bool{},
	}
	if err := r.checkRequires(); err != nil {
		return 2, r.dir, err
	}
	if err := r.createDir(); err != nil {
		return 2, r.dir, err
	}
	logFile, err := os.OpenFile(filepath.Join(r.dir, "log.txt"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return 2, r.dir, err
	}
	defer logFile.Close()
	r.log = newLogger(io.MultiWriter(opts.Out, logFile))
	r.ansible = ansible.New(env.Site.Ansible, r.log.prefixed(""))
	if r.journal, err = OpenJournal(filepath.Join(r.dir, "undo.jsonl")); err != nil {
		return 2, r.dir, err
	}
	if r.results, err = NewResults(r.dir); err != nil {
		return 2, r.dir, err
	}
	code, err := r.execute(ctx)
	return code, r.dir, err
}

func (r *run) checkRequires() error {
	for _, capability := range r.meta.Requires {
		if !slices.Contains(knownCapabilities, capability) {
			return fmt.Errorf("scenario requires unknown capability %q (known: %s)", capability, strings.Join(knownCapabilities, ", "))
		}
		if capability == "ansible.play" {
			if err := ansible.New(r.site.Ansible, io.Discard).Available(); err != nil {
				return fmt.Errorf("scenario requires ansible.play: %w", err)
			}
		}
	}
	return nil
}

func (r *run) createDir() error {
	suffix := make([]byte, 2)
	rand.Read(suffix)
	stamp := time.Now().UTC().Format("20060102T150405Z")
	r.label = stamp + "-" + hex.EncodeToString(suffix)
	r.id = fmt.Sprintf("%s-%s-%s", stamp, r.meta.Name, hex.EncodeToString(suffix))
	r.dir = filepath.Join(r.site.Results.Dir, r.id)
	if err := os.MkdirAll(r.dir, 0o755); err != nil {
		return err
	}
	latest := filepath.Join(r.site.Results.Dir, "latest")
	os.Remove(latest)
	os.Symlink(r.id, latest)
	siteCopy, err := os.ReadFile(r.site.Path)
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(r.dir, "site.yaml"), siteCopy, 0o644); err != nil {
		return err
	}
	if err := writeJSON(filepath.Join(r.dir, "params.json"), r.params); err != nil {
		return err
	}
	cluster := ""
	if r.kube != nil {
		cluster = r.kube.Host
	}
	return writeJSON(filepath.Join(r.dir, "run.json"), map[string]any{
		"id":       r.id,
		"label":    r.label,
		"scenario": r.scenario,
		"meta":     r.meta,
		"site":     r.site.Path,
		"cluster":  cluster,
		"nodes":    r.nodes,
		"dry_run":  r.dryRun,
		"version":  Version,
		"started":  time.Now().UTC().Format(time.RFC3339),
	})
}

// execute runs the scenario child, then collectors and undo, and writes verdicts.
func (r *run) execute(parent context.Context) (int, error) {
	started := time.Now()
	r.log.printf("run %s: scenario %s params %s", r.id, r.meta.Name, compactJSON(r.params))
	if r.dryRun {
		r.log.printf("DRY RUN: changes are logged, not made")
	}

	// First signal stops the scenario; a second one also aborts cleanup.
	scenarioCtx, stopScenario := context.WithCancel(parent)
	cleanupCtx, stopCleanup := context.WithCancel(context.Background())
	defer stopScenario()
	defer stopCleanup()
	signals := make(chan os.Signal, 2)
	signal.Notify(signals, os.Interrupt, syscall.SIGTERM)
	defer signal.Stop(signals)
	go func() {
		<-signals
		interrupted.Store(true)
		r.log.printf("interrupted: stopping the scenario, then collecting and undoing (signal again to abort cleanup)")
		stopScenario()
		<-signals
		r.log.printf("second signal: aborting cleanup")
		stopCleanup()
	}()

	sockDir, err := os.MkdirTemp("", "ktest-")
	if err != nil {
		return 2, err
	}
	defer os.RemoveAll(sockDir)
	socket := filepath.Join(sockDir, "rpc.sock")
	r.ssh.Multiplex(sockDir)
	defer r.ssh.CloseMasters(r.nodes)
	server, err := newRPCServer(scenarioCtx, socket, r.methods())
	if err != nil {
		return 2, err
	}
	go server.serve()

	r.results.Event("engine", "scenario.start", "", map[string]any{"params": r.params})
	if err := r.runChild(scenarioCtx, socket); err != nil {
		r.results.Error(err.Error())
	}
	r.results.Event("engine", "scenario.end", "", nil)
	// No handler may still be acting while cleanup runs.
	stopScenario()
	server.close()
	server.wg.Wait()

	cleanup, cancel := context.WithTimeout(cleanupCtx, 30*time.Minute)
	defer cancel()
	r.stopAllObservations(cleanup)
	r.mu.Lock()
	collected := r.collected
	r.mu.Unlock()
	if !collected {
		r.collect(cleanup)
	}
	left := r.journal.RunAll(cleanup, r.undo, r.log.printf)
	verdicts, err := r.results.Finish(r.meta.Name, started, left)
	if err != nil {
		r.log.printf("writing verdicts: %v", err)
	}
	verdicts.Print(r.log, r.dir)
	return exitCodes[verdicts.Status], nil
}

// runChild runs `python3 -m ktest.runner run <scenario>` with the SDK on PYTHONPATH.
func (r *run) runChild(ctx context.Context, socket string) error {
	cmd := exec.Command(python(), "-m", "ktest.runner", "run", r.scenario)
	cmd.Env = append(os.Environ(),
		"PYTHONPATH="+sdkPath(),
		"PYTHONUNBUFFERED=1",
		"KTEST_SOCKET="+socket,
		"KTEST_RUN_DIR="+r.dir,
	)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	out := r.log.prefixed("scenario| ")
	cmd.Stdout = out
	cmd.Stderr = out
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("starting scenario: %w", err)
	}
	done := make(chan error, 1)
	go func() {
		done <- cmd.Wait()
	}()
	select {
	case err := <-done:
		return childError(err)
	case <-ctx.Done():
		syscall.Kill(-cmd.Process.Pid, syscall.SIGTERM)
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
			<-done
		}
		return errors.New("interrupted: the scenario was stopped before it finished")
	}
}

func childError(err error) error {
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		// The runner reports exceptions itself (run.error); exit code 3 means it already did.
		if exitErr.ExitCode() == 3 {
			return nil
		}
		return fmt.Errorf("scenario exited with code %d", exitErr.ExitCode())
	}
	return err
}

// Describe asks the Python runner for the scenario's declared metadata.
func Describe(ctx context.Context, scenario string) (Meta, error) {
	cmd := exec.CommandContext(ctx, python(), "-m", "ktest.runner", "describe", scenario)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+sdkPath())
	out, err := cmd.Output()
	if err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			return Meta{}, fmt.Errorf("describing %s: %s", scenario, strings.TrimSpace(string(exitErr.Stderr)))
		}
		return Meta{}, fmt.Errorf("describing %s: %w", scenario, err)
	}
	var meta Meta
	if err := json.Unmarshal(out, &meta); err != nil {
		return Meta{}, fmt.Errorf("describing %s: %w", scenario, err)
	}
	return meta, nil
}

func python() string {
	if p := os.Getenv("KTEST_PYTHON"); p != "" {
		return p
	}
	return "python3"
}

// Health runs the built-in health scenario: the runner checks the site's recipes before it and fixes what is
// broken, so its run directory records the findings like any run's.
func Health(ctx context.Context, sitePath string, dryRun bool, out io.Writer) (int, error) {
	sdk := sdkPath()
	if sdk == "" {
		return 2, fmt.Errorf("sdk/python not found (set KTEST_HOME)")
	}
	return Run(ctx, Options{SitePath: sitePath, Scenario: filepath.Join(sdk, "ktest", "builtin", "health_check.py"), DryRun: dryRun, Yes: true, Out: out})
}

// sdkPath finds sdk/python: $KTEST_HOME (set by the ./ktest wrapper), else next to the binary's checkout.
func sdkPath() string {
	paths := []string{}
	if home := os.Getenv("KTEST_HOME"); home != "" {
		paths = append(paths, filepath.Join(home, "sdk", "python"))
	}
	if exe, err := os.Executable(); err == nil {
		paths = append(paths, filepath.Join(filepath.Dir(exe), "..", "sdk", "python"))
	}
	paths = append(paths, filepath.Join(".", "sdk", "python"))
	for _, p := range paths {
		if _, err := os.Stat(filepath.Join(p, "ktest", "__init__.py")); err == nil {
			abs, _ := filepath.Abs(p)
			return abs
		}
	}
	return ""
}

// collect runs the registered and default collectors; failures are logged, never fatal.
func (r *run) collect(ctx context.Context) {
	r.log.printf("collecting")
	dir := filepath.Join(r.dir, "collect")
	cluster := filepath.Join(dir, "cluster")
	os.MkdirAll(cluster, 0o755)
	clusterCollectors := map[string]kube.ListOptions{
		"nodes.json":  {APIVersion: "v1", Kind: "Node"},
		"pods.json":   {APIVersion: "v1", Kind: "Pod", AllNamespaces: true},
		"events.json": {APIVersion: "v1", Kind: "Event", AllNamespaces: true},
	}
	if r.kube == nil {
		clusterCollectors = nil
	}
	for name, opts := range clusterCollectors {
		items, err := r.kube.List(ctx, opts)
		if err != nil {
			r.log.printf("collector %s failed: %v", name, err)
			continue
		}
		writeJSON(filepath.Join(cluster, name), items)
	}
	r.mu.Lock()
	collectors := append([]collector{}, r.collectors...)
	r.mu.Unlock()
	var wg sync.WaitGroup
	slots := map[string]chan struct{}{} // at most 4 collectors at a time per node
	for _, c := range collectors {
		if slots[c.Node] == nil {
			slots[c.Node] = make(chan struct{}, 4)
		}
		wg.Add(1)
		go func(slot chan struct{}) {
			defer wg.Done()
			slot <- struct{}{}
			defer func() { <-slot }()
			n, err := r.node(c.Node)
			if err != nil {
				r.log.printf("collector %s/%s: %v", c.Node, c.Name, err)
				return
			}
			cctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
			defer cancel()
			res, err := r.ssh.Run(cctx, n, c.Cmd, c.Sudo, "")
			path := filepath.Join(dir, c.Node, c.Name)
			os.MkdirAll(filepath.Dir(path), 0o755)
			if err != nil {
				r.log.printf("collector %s/%s failed: %v", c.Node, c.Name, err)
				os.WriteFile(path+".error", []byte(err.Error()+"\n"), 0o644)
				return
			}
			os.WriteFile(path, []byte(res.Stdout), 0o644)
			if res.RC != 0 || res.Stderr != "" {
				os.WriteFile(path+".stderr", []byte(fmt.Sprintf("rc=%d\n%s", res.RC, res.Stderr)), 0o644)
			}
		}(slots[c.Node])
	}
	wg.Wait()
}

// node looks up a resolved node by name.
func (r *run) node(name string) (site.Node, error) {
	for _, n := range r.nodes {
		if n.Name == name {
			return n, nil
		}
	}
	return site.Node{}, &RPCError{Code: codeParams, Message: fmt.Sprintf("unknown node %q", name)}
}

func compactJSON(v any) string {
	data, _ := json.Marshal(v)
	return string(data)
}

// logger writes timestamped lines to the terminal and log.txt.
type logger struct {
	mu  sync.Mutex
	out io.Writer
}

func newLogger(out io.Writer) *logger {
	return &logger{out: out}
}

func (l *logger) printf(format string, args ...any) {
	l.line(fmt.Sprintf(format, args...))
}

func (l *logger) line(s string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	fmt.Fprintf(l.out, "%s %s\n", time.Now().Format("15:04:05"), strings.TrimRight(s, "\n"))
}

// Write lets the logger be used as an io.Writer (for Verdicts.Print).
func (l *logger) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.out.Write(p)
}

// prefixed returns a writer that logs each complete line with a prefix.
func (l *logger) prefixed(prefix string) io.Writer {
	pr, pw := io.Pipe()
	go func() {
		scanner := bufio.NewScanner(pr)
		scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
		for scanner.Scan() {
			l.line(prefix + scanner.Text())
		}
	}()
	return pw
}
