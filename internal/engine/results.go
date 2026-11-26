package engine

import (
	"encoding/json"
	"encoding/xml"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// Run statuses and their exit codes. A cleanup failure outranks everything:
// the cluster may be left changed.
const (
	statusPassed     = "passed"
	statusFailed     = "failed"
	statusError      = "error"
	statusIncomplete = "cleanup-incomplete"
)

var exitCodes = map[string]int{statusPassed: 0, statusFailed: 1, statusError: 2, statusIncomplete: 3}

// Check is one named assertion with its verdict.
type Check struct {
	Name     string    `json:"name"`
	Verdict  string    `json:"verdict"` // pass, fail, warn
	Severity string    `json:"severity"`
	Node     string    `json:"node,omitempty"`
	Evidence any       `json:"evidence,omitempty"`
	TS       time.Time `json:"ts"`
}

// Event is one line of timeline.jsonl.
type Event struct {
	TS     time.Time      `json:"ts"`
	Source string         `json:"source"`
	Name   string         `json:"name"`
	Node   string         `json:"node,omitempty"`
	Attrs  map[string]any `json:"attrs,omitempty"`
}

// Metric is one number a scenario reports for comparing runs (metrics.json).
type Metric struct {
	Name  string    `json:"name"`
	Value float64   `json:"value"`
	Unit  string    `json:"unit,omitempty"`
	Node  string    `json:"node,omitempty"`
	TS    time.Time `json:"ts"`
}

// HealthFinding is one problem a health recipe found, and what its fix did.
type HealthFinding struct {
	Phase   string    `json:"phase"` // before (the run) or after (a failed run)
	Recipe  string    `json:"recipe"`
	Problem string    `json:"problem"`
	Fixed   bool      `json:"fixed"`
	After   string    `json:"after,omitempty"` // what the check still reported after the fix
	Error   string    `json:"error,omitempty"`
	TS      time.Time `json:"ts"`
}

// Results collects the checks, metrics and timeline of one run.
type Results struct {
	mu       sync.Mutex
	dir      string
	checks   []Check
	metrics  []Metric
	errors   []string
	health   []HealthFinding
	timeline *os.File
}

// Health records health findings (a recipe's problem and whether its fix resolved it).
func (r *Results) Health(findings []HealthFinding) {
	r.mu.Lock()
	for i := range findings {
		findings[i].TS = time.Now().UTC()
		r.health = append(r.health, findings[i])
	}
	r.mu.Unlock()
	for _, f := range findings {
		r.Event("health", f.Recipe, "", map[string]any{"phase": f.Phase, "problem": f.Problem, "fixed": f.Fixed})
	}
}

// Counts returns the failed checks and errors so far.
func (r *Results) Counts() (failed, errors int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, c := range r.checks {
		if c.Verdict == "fail" {
			failed++
		}
	}
	return failed, len(r.errors)
}

// Metric records a number.
func (r *Results) Metric(m Metric) {
	m.TS = time.Now().UTC()
	r.mu.Lock()
	r.metrics = append(r.metrics, m)
	r.mu.Unlock()
	r.Event("metric", m.Name, m.Node, map[string]any{"value": m.Value, "unit": m.Unit})
}

func NewResults(dir string) (*Results, error) {
	f, err := os.OpenFile(filepath.Join(dir, "timeline.jsonl"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return nil, err
	}
	return &Results{dir: dir, timeline: f}, nil
}

// Event appends to the timeline.
func (r *Results) Event(source, name, node string, attrs map[string]any) {
	r.mu.Lock()
	defer r.mu.Unlock()
	data, err := json.Marshal(Event{TS: time.Now().UTC(), Source: source, Name: name, Node: node, Attrs: attrs})
	if err != nil {
		return
	}
	r.timeline.Write(append(data, '\n'))
}

// Check records an assertion and returns its verdict.
func (r *Results) Check(name string, ok bool, severity, node string, evidence any) string {
	verdict := "pass"
	if !ok {
		verdict = "fail"
		if severity == "warn" {
			verdict = "warn"
		}
	}
	r.mu.Lock()
	r.checks = append(r.checks, Check{Name: name, Verdict: verdict, Severity: severity, Node: node, Evidence: evidence, TS: time.Now().UTC()})
	r.mu.Unlock()
	r.Event("check", name, node, map[string]any{"verdict": verdict})
	return verdict
}

// Error records a scenario or engine error (the run status becomes error).
func (r *Results) Error(msg string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.errors = append(r.errors, msg)
}

// Verdicts is verdicts.json.
type Verdicts struct {
	Status string   `json:"status"`
	Checks []Check  `json:"checks"`
	Errors []string `json:"errors,omitempty"`
	// Health: problems the site's recipes found before or after the run and whether they were fixed.
	// HealthBroken: one is still there, so the system must not run another test (a sweep stops).
	Health       []HealthFinding `json:"health,omitempty"`
	HealthBroken bool            `json:"health_broken,omitempty"`
	UndoLeft     int             `json:"undo_left"`
	StartedAt    string          `json:"started_at"`
	FinishedAt   string          `json:"finished_at"`
}

// Finish computes the status, writes verdicts.json and junit.xml and returns the verdicts.
func (r *Results) Finish(scenario string, started time.Time, undoLeft int) (Verdicts, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	v := Verdicts{
		Checks:     append([]Check{}, r.checks...),
		Errors:     append([]string{}, r.errors...),
		UndoLeft:   undoLeft,
		StartedAt:  started.UTC().Format(time.RFC3339),
		FinishedAt: time.Now().UTC().Format(time.RFC3339),
	}
	v.Status = computeStatus(v.Checks, v.Errors, undoLeft)
	v.Health = append([]HealthFinding{}, r.health...)
	for _, f := range r.health {
		if !f.Fixed {
			v.HealthBroken = true
		}
	}
	r.timeline.Close()
	metrics := append([]Metric{}, r.metrics...)
	if err := writeJSON(filepath.Join(r.dir, "metrics.json"), metrics); err != nil {
		return v, err
	}
	if err := writeJSON(filepath.Join(r.dir, "verdicts.json"), v); err != nil {
		return v, err
	}
	return v, writeJUnit(filepath.Join(r.dir, "junit.xml"), scenario, v)
}

// computeStatus ranks: cleanup incomplete > error > failed > passed.
func computeStatus(checks []Check, errors []string, undoLeft int) string {
	if undoLeft > 0 {
		return statusIncomplete
	}
	if len(errors) > 0 {
		return statusError
	}
	for _, c := range checks {
		if c.Verdict == "fail" {
			return statusFailed
		}
	}
	return statusPassed
}

// Print writes a short human summary.
func (v Verdicts) Print(w io.Writer, runDir string) {
	fmt.Fprintln(w)
	for _, c := range v.Checks {
		node := ""
		if c.Node != "" {
			node = " [" + c.Node + "]"
		}
		fmt.Fprintf(w, "  %-4s %s%s\n", map[string]string{"pass": "ok", "fail": "FAIL", "warn": "warn"}[c.Verdict], c.Name, node)
	}
	for _, e := range v.Errors {
		fmt.Fprintf(w, "  ERROR %s\n", firstLine(e))
	}
	for _, f := range v.Health {
		state := "fixed"
		if !f.Fixed {
			state = "NOT FIXED"
		}
		fmt.Fprintf(w, "  health %-6s %s: %s (%s)\n", f.Phase, f.Recipe, firstLine(f.Problem), state)
	}
	if v.UndoLeft > 0 {
		fmt.Fprintf(w, "  CLEANUP INCOMPLETE: %d undo entries left; run: ktest recover %s\n", v.UndoLeft, runDir)
	}
	if v.HealthBroken {
		fmt.Fprintf(w, "  SYSTEM UNHEALTHY: a health problem was not fixed; check before running more tests (ktest health)\n")
	}
	fmt.Fprintf(w, "\n%s  (%s)\n", v.Status, runDir)
}

func firstLine(s string) string {
	for i, ch := range s {
		if ch == '\n' {
			return s[:i] + " ..."
		}
	}
	return s
}

func writeJSON(path string, v any) error {
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(data, '\n'), 0o644)
}

type junitSuite struct {
	XMLName  xml.Name    `xml:"testsuite"`
	Name     string      `xml:"name,attr"`
	Tests    int         `xml:"tests,attr"`
	Failures int         `xml:"failures,attr"`
	Errors   int         `xml:"errors,attr"`
	Cases    []junitCase `xml:"testcase"`
}

type junitCase struct {
	Name    string     `xml:"name,attr"`
	Failure *junitText `xml:"failure,omitempty"`
	Error   *junitText `xml:"error,omitempty"`
}

type junitText struct {
	Message string `xml:"message,attr"`
	Body    string `xml:",chardata"`
}

func writeJUnit(path, scenario string, v Verdicts) error {
	suite := junitSuite{Name: scenario}
	for _, c := range v.Checks {
		tc := junitCase{Name: c.Name}
		if c.Verdict == "fail" {
			evidence, _ := json.Marshal(c.Evidence)
			tc.Failure = &junitText{Message: "check failed", Body: string(evidence)}
			suite.Failures++
		}
		suite.Cases = append(suite.Cases, tc)
	}
	for _, e := range v.Errors {
		suite.Cases = append(suite.Cases, junitCase{Name: "scenario error", Error: &junitText{Message: firstLine(e), Body: e}})
		suite.Errors++
	}
	if v.UndoLeft > 0 {
		suite.Cases = append(suite.Cases, junitCase{Name: "cleanup", Error: &junitText{Message: fmt.Sprintf("%d undo entries left", v.UndoLeft)}})
		suite.Errors++
	}
	suite.Tests = len(suite.Cases)
	data, err := xml.MarshalIndent(suite, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append([]byte(xml.Header), data...), 0o644)
}
