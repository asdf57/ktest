package site

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func write(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "site.yaml")
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadDefaultsAndResolve(t *testing.T) {
	path := write(t, `
kubeconfig: kube.yaml
ssh: {user: keiichi, identity: ~/.ssh/id_ed25519, become: sudo}
nodes:
  - name: beelink
  - name: zima
    address: 10.0.0.9
    user: root
  - name: outside
    address: 10.0.0.50
backends:
  node.reboot: {ansible: {play: plays/reboot.yml, vars: {reason: ktest}}}
`)
	s, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if s.Kubeconfig != filepath.Join(filepath.Dir(path), "kube.yaml") {
		t.Errorf("kubeconfig not relative to the site file: %s", s.Kubeconfig)
	}
	if strings.HasPrefix(s.SSH.Identity, "~") {
		t.Errorf("identity not expanded: %s", s.SSH.Identity)
	}
	if s.Guards.MaxDisrupted != 1 || s.Backends["node.exec"].Name != "ssh" || s.Backends["node.reboot"].Ansible.Play != "plays/reboot.yml" {
		t.Errorf("defaults/backends wrong: %+v %+v", s.Guards, s.Backends)
	}
	nodes, warnings, err := s.Resolve([]Discovered{{Name: "beelink", InternalIP: "10.0.0.8"}, {Name: "zima", InternalIP: "10.0.0.99"}, {Name: "other", InternalIP: "10.0.0.7"}})
	if err != nil {
		t.Fatal(err)
	}
	if len(nodes) != 4 || len(warnings) != 1 {
		t.Fatalf("nodes=%+v warnings=%v", nodes, warnings)
	}
	byName := map[string]Node{}
	for _, n := range nodes {
		byName[n.Name] = n
	}
	if b := byName["beelink"]; b.Address != "10.0.0.8" || b.User != "keiichi" || !b.InCluster {
		t.Errorf("beelink: %+v", b)
	}
	if z := byName["zima"]; z.Address != "10.0.0.9" || z.User != "root" {
		t.Errorf("zima: %+v", z)
	}
	if o := byName["outside"]; o.InCluster {
		t.Errorf("outside should not be in the cluster: %+v", o)
	}
}

func TestResolveWithoutDiscovery(t *testing.T) {
	s, err := Load(write(t, "kubeconfig: k\ndiscover: false\nnodes: [{name: a, address: 1.2.3.4}]\n"))
	if err != nil {
		t.Fatal(err)
	}
	nodes, _, err := s.Resolve([]Discovered{{Name: "a", InternalIP: "9.9.9.9"}, {Name: "b", InternalIP: "9.9.9.8"}})
	if err != nil {
		t.Fatal(err)
	}
	if len(nodes) != 1 || nodes[0].Address != "1.2.3.4" || !nodes[0].InCluster {
		t.Fatalf("got %+v", nodes)
	}
}

func TestLoadRejects(t *testing.T) {
	for _, body := range []string{
		"ssh: {user: x}\n",                                             // no kubeconfig
		"kubeconfig: k\nbogus: 1\n",                                    // unknown field
		"kubeconfig: k\nbackends: {node.teleport: ssh}\n",              // unknown capability
		"kubeconfig: k\nnodes: [{name: a}, {name: a}]\n",               // duplicate node
		"kubeconfig: k\nssh: {become: doas}\n",                         // unsupported become
		"kubeconfig: k\nbackends: {node.exec: {ansible: {play: x}}}\n", // exec must be ssh
	} {
		t.Setenv("KUBECONFIG", "")
		if _, err := Load(write(t, body)); err == nil {
			t.Errorf("want error for %q", body)
		}
	}
}

func TestRenderRoundTrips(t *testing.T) {
	data, err := Render(InitOptions{Kubeconfig: "/k", User: "u", Identity: "/id"})
	if err != nil {
		t.Fatal(err)
	}
	s, err := Load(write(t, string(data)))
	if err != nil {
		t.Fatalf("rendered site does not load: %v\n%s", err, data)
	}
	if s.SSH.User != "u" || s.SSH.Become != "sudo" {
		t.Fatalf("round trip lost data: %+v\n%s", s, data)
	}
}

func TestSSHOptionsFromAnsibleArgs(t *testing.T) {
	got := sshOptions(`-o HostKeyAlias=server-1 -oUser=x -C -o "ProxyCommand=none"`)
	want := []string{"HostKeyAlias=server-1", "User=x", "ProxyCommand=none"}
	if !slices.Equal(got, want) {
		t.Fatalf("sshOptions = %q, want %q", got, want)
	}
}
