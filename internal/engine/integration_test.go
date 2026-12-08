package engine

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/asdf57/ktest/internal/backend/ssh"
	"github.com/asdf57/ktest/internal/site"
)

// fakeSSH stands in for the ssh client: it runs the remote command locally,
// with the node's boot_id read from a state file. A reboot marks the node down
// (ssh exits 255) and brings it back 4 s later with a new boot ID.
const fakeSSH = `#!/bin/sh
for arg; do
  remote=$arg
done
state=$KTEST_FAKE_NODE
case $remote in
  *"systemctl reboot"*)
    touch "$state/down"
    (
      sleep 4
      cat /proc/sys/kernel/random/uuid > "$state/boot_id"
      rm -f "$state/down"
    ) > /dev/null 2>&1 &
    exit 0
    ;;
esac
if [ -e "$state/down" ]; then
  echo "ssh: connect to host: Connection refused" >&2
  exit 255
fi
remote=$(printf '%s' "$remote" | sed "s|/proc/sys/kernel/random/boot_id|$state/boot_id|g")
exec sh -c "$remote"
`

const rebootScenario = `
from ktest import GuardRefused, scenario

@scenario(requires=["node.exec", "node.reboot"])
def fake_reboot(t):
    a, b = t.node("a"), t.node("b")
    before = a.boot_id()
    a.exec("touch $KTEST_FAKE_NODE/marker", undo="rm -f $KTEST_FAKE_NODE/marker")
    boot = a.reboot(timeout="60s")
    t.check("boot ID changed", boot.old_boot_id == before and boot.new_boot_id != before, evidence=boot.raw)
    t.check("node answers after the reboot", a.read("cat /proc/sys/kernel/random/boot_id").stdout.strip() == boot.new_boot_id)
    try:
        b.reboot(timeout="60s")
        t.check("max_disrupted refuses a second node", False)
    except GuardRefused as e:
        t.check("max_disrupted refuses a second node", "max_disrupted" in str(e))
    cold = a.reboot(via="power_cycle")
    t.check("a reboot action waits for the new boot", cold.old_boot_id == boot.new_boot_id and cold.new_boot_id == "boot-cold", evidence=cold.raw)
    t.check("an action returns its value", a.action("name_with", "-x") == "a-x")
    try:
        a.reboot(via="unreachable_bmc")
        t.check("a failed reboot action raises", False)
    except RuntimeError:
        t.check("a failed reboot action raises", True)
    a.collect("hello.txt", "echo hello")
`

// siteActions are what a site writes in its actions: files. power_cycle does from the runner
// what a BMC would: the node goes away and comes back with a new boot ID.
const siteActions = `
from ktest import Node, Test, action

@action(reboots=True, timeout="60s")
def power_cycle(t: Test, node: Node) -> None:
    t.shell("touch $KTEST_FAKE_NODE/down; (sleep 2; echo boot-cold > $KTEST_FAKE_NODE/boot_id; rm -f $KTEST_FAKE_NODE/down) > /dev/null 2>&1 &", check=True)

@action
def name_with(t: Test, node: Node, suffix: str) -> str:
    return node.name + suffix

@action(reboots=True)
def unreachable_bmc(t: Test, node: Node) -> None:
    raise RuntimeError("BMC unreachable")
`

func TestRunRebootEndToEnd(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, "bin")
	state := filepath.Join(dir, "node")
	for _, d := range []string{bin, state} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(bin, "ssh"), []byte(fakeSSH), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(state, "boot_id"), []byte("boot-1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
	t.Setenv("KTEST_FAKE_NODE", state)
	repo, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("KTEST_HOME", repo)

	sitePath := filepath.Join(dir, "site.yaml")
	os.WriteFile(sitePath, []byte("kubeconfig: unused\nactions: [actions.py]\nnodes: [{name: a, address: a}, {name: b, address: b}]\n"), 0o644)
	os.WriteFile(filepath.Join(dir, "actions.py"), []byte(siteActions), 0o644)
	s, err := site.Load(sitePath)
	if err != nil {
		t.Fatal(err)
	}
	nodes, _, err := s.Resolve(nil)
	if err != nil {
		t.Fatal(err)
	}
	scenario := filepath.Join(dir, "fake_reboot.py")
	os.WriteFile(scenario, []byte(rebootScenario), 0o644)
	meta, err := Describe(context.Background(), scenario)
	if err != nil {
		t.Fatal(err)
	}

	var out bytes.Buffer
	env := &Env{Site: s, SSH: ssh.New(s.SSH), Nodes: nodes}
	code, _, err := runScenario(context.Background(), env, scenario, meta, map[string]any{}, Options{Yes: true, Out: &out})
	if err != nil {
		t.Fatal(err)
	}
	if code != 0 {
		t.Fatalf("exit %d, output:\n%s", code, out.String())
	}

	runDir, err := filepath.EvalSymlinks(filepath.Join(dir, "runs", "latest"))
	if err != nil {
		t.Fatal(err)
	}
	var v Verdicts
	data, _ := os.ReadFile(filepath.Join(runDir, "verdicts.json"))
	if err := json.Unmarshal(data, &v); err != nil {
		t.Fatal(err)
	}
	if v.Status != statusPassed || len(v.Checks) != 6 || v.UndoLeft != 0 {
		t.Fatalf("verdicts %+v\n%s", v, out.String())
	}
	if _, err := os.Stat(filepath.Join(state, "marker")); !os.IsNotExist(err) {
		t.Errorf("exec undo did not remove the marker (stat err: %v)", err)
	}
	if got, _ := os.ReadFile(filepath.Join(runDir, "collect", "a", "hello.txt")); string(got) != "hello\n" {
		t.Errorf("collector output %q", got)
	}
	timeline, _ := os.ReadFile(filepath.Join(runDir, "timeline.jsonl"))
	for _, event := range []string{"reboot.issued", "node.unreachable", "node.booted", "reboot.failed"} {
		if !strings.Contains(string(timeline), `"name":"`+event+`"`) {
			t.Errorf("timeline has no %s event", event)
		}
	}
}
