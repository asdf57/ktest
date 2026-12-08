// Package site loads the site file: what the nodes are, how to reach them over
// SSH, the kubeconfig, and which backend provides each capability.
package site

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"sigs.k8s.io/yaml"
)

// Site is the parsed site file. Paths are absolute after Load.
type Site struct {
	Kubeconfig string                 `json:"kubeconfig"`
	SSH        SSH                    `json:"ssh"`
	Discover   *bool                  `json:"discover,omitempty"`
	Nodes      []NodeSpec             `json:"nodes,omitempty"`
	Guards     Guards                 `json:"guards"`
	Backends   map[string]BackendSpec `json:"backends,omitempty"`
	Ansible    Ansible                `json:"ansible"`
	Results    Results                `json:"results"`
	// Vars are free-form site settings scenarios read (t.vars), e.g. lab paths.
	Vars map[string]any `json:"vars,omitempty"`
	// Health lists Python files of health recipes (ktest.health): checked before every
	// scenario and after a failed one, with their fixes, so a run never starts on a broken system.
	Health []string `json:"health,omitempty"`
	// Actions lists Python files of node actions (ktest.action): what only the site knows how
	// to do, such as a cold boot or a reprovision, called in a test as node.<name>().
	Actions []string `json:"actions,omitempty"`

	// Path is the file the site was loaded from.
	Path string `json:"-"`
}

// SSH holds the defaults for reaching every node; a node may override User and Port.
type SSH struct {
	User           string   `json:"user,omitempty"`
	Port           int      `json:"port,omitempty"`
	Identity       string   `json:"identity,omitempty"`
	Certificate    string   `json:"certificate,omitempty"`
	ProxyJump      string   `json:"proxy_jump,omitempty"`
	KnownHosts     string   `json:"known_hosts,omitempty"`
	StrictHostKeys *bool    `json:"strict_host_keys,omitempty"`
	Become         string   `json:"become,omitempty"`
	ConnectTimeout int      `json:"connect_timeout,omitempty"`
	Options        []string `json:"options,omitempty"`
}

// NodeSpec is one node entry in the site file. With discovery on, entries
// overlay the nodes reported by the kube API (matched by name).
type NodeSpec struct {
	Name    string `json:"name"`
	Address string `json:"address,omitempty"`
	User    string `json:"user,omitempty"`
	Port    int    `json:"port,omitempty"`
	// SSH options (-o) for this node only, e.g. HostKeyAlias=...; added after ssh.options.
	Options []string `json:"options,omitempty"`
}

// Guards limit what a run may disrupt.
type Guards struct {
	MaxDisrupted   int      `json:"max_disrupted,omitempty"`
	RequireConfirm []string `json:"require_confirm,omitempty"`
}

// Ansible configures the ansible.play callable.
type Ansible struct {
	ProjectDir string `json:"project_dir,omitempty"`
	Inventory  string `json:"inventory,omitempty"`
	Playbook   string `json:"playbook,omitempty"`
}

// Results configures where run directories go.
type Results struct {
	Dir string `json:"dir,omitempty"`
}

// BackendSpec selects how a capability is provided: a bare name ("ssh") or an
// object naming the backend with its settings.
type BackendSpec struct {
	Name    string
	Ansible *AnsiblePlay
	Exec    *ExecCommand
}

// ExecCommand is a command run on the runner (sh -c) with KTEST_NODE,
// KTEST_NODE_ADDRESS and KTEST_BOOT_ID set, e.g. a site's own reboot tool.
type ExecCommand struct {
	Command string `json:"command"`
}

// AnsiblePlay is an Ansible play used as a backend, limited to the target node.
type AnsiblePlay struct {
	Play string         `json:"play"`
	Vars map[string]any `json:"vars,omitempty"`
}

func (b *BackendSpec) UnmarshalJSON(data []byte) error {
	var name string
	if err := json.Unmarshal(data, &name); err == nil {
		b.Name = name
		return nil
	}
	var obj struct {
		Ansible *AnsiblePlay `json:"ansible"`
		Exec    *ExecCommand `json:"exec"`
	}
	if err := json.Unmarshal(data, &obj); err != nil {
		return fmt.Errorf("backend must be a name or an object: %w", err)
	}
	switch {
	case obj.Ansible != nil:
		b.Name = "ansible"
		b.Ansible = obj.Ansible
	case obj.Exec != nil && obj.Exec.Command != "":
		b.Name = "exec"
		b.Exec = obj.Exec
	default:
		return fmt.Errorf("backend object needs one of: ansible, exec (with a command)")
	}
	return nil
}

func (b BackendSpec) MarshalJSON() ([]byte, error) {
	if b.Ansible != nil {
		return json.Marshal(map[string]any{"ansible": b.Ansible})
	}
	if b.Exec != nil {
		return json.Marshal(map[string]any{"exec": b.Exec})
	}
	return json.Marshal(b.Name)
}

// Capabilities with a selectable backend and their defaults.
var defaultBackends = map[string]string{
	"node.exec":   "ssh",
	"node.reboot": "ssh",
}

// Load reads and validates a site file and fills in defaults.
func Load(path string) (*Site, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	data, err := os.ReadFile(abs)
	if err != nil {
		return nil, err
	}
	var s Site
	if err := yaml.UnmarshalStrict(data, &s); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	s.Path = abs
	if err := s.normalize(filepath.Dir(abs)); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	return &s, nil
}

func (s *Site) normalize(base string) error {
	if s.Kubeconfig == "" {
		s.Kubeconfig = os.Getenv("KUBECONFIG")
	}
	if s.Kubeconfig == "" {
		return fmt.Errorf("kubeconfig is required")
	}
	s.Kubeconfig = resolvePath(base, s.Kubeconfig)
	s.SSH.Identity = resolvePath(base, s.SSH.Identity)
	s.SSH.Certificate = resolvePath(base, s.SSH.Certificate)
	s.SSH.KnownHosts = resolvePath(base, s.SSH.KnownHosts)
	if s.SSH.ConnectTimeout == 0 {
		s.SSH.ConnectTimeout = 10
	}
	if s.SSH.Become != "" && s.SSH.Become != "sudo" {
		return fmt.Errorf("ssh.become: only \"sudo\" or empty is supported")
	}
	if s.Discover == nil {
		on := true
		s.Discover = &on
	}
	seen := map[string]bool{}
	for _, n := range s.Nodes {
		if n.Name == "" {
			return fmt.Errorf("nodes: every entry needs a name")
		}
		if seen[n.Name] {
			return fmt.Errorf("nodes: %s is listed twice", n.Name)
		}
		seen[n.Name] = true
	}
	if s.Guards.MaxDisrupted == 0 {
		s.Guards.MaxDisrupted = 1
	}
	if s.Guards.RequireConfirm == nil {
		s.Guards.RequireConfirm = []string{"node.reboot"}
	}
	if s.Backends == nil {
		s.Backends = map[string]BackendSpec{}
	}
	for capability := range s.Backends {
		if _, ok := defaultBackends[capability]; !ok {
			return fmt.Errorf("backends: unknown capability %q (known: %s)", capability, strings.Join(KnownBackendCapabilities(), ", "))
		}
	}
	for capability, name := range defaultBackends {
		if _, ok := s.Backends[capability]; !ok {
			s.Backends[capability] = BackendSpec{Name: name}
		}
	}
	if s.Backends["node.exec"].Name != "ssh" {
		return fmt.Errorf("backends: node.exec supports only ssh")
	}
	s.Ansible.ProjectDir = resolvePath(base, s.Ansible.ProjectDir)
	s.Ansible.Inventory = resolvePath(base, s.Ansible.Inventory)
	if s.Ansible.Playbook == "" {
		s.Ansible.Playbook = "ansible-playbook"
	}
	if s.Results.Dir == "" {
		s.Results.Dir = "runs"
	}
	s.Results.Dir = resolvePath(base, s.Results.Dir)
	for i, h := range s.Health {
		s.Health[i] = resolvePath(base, h)
	}
	for i, a := range s.Actions {
		s.Actions[i] = resolvePath(base, a)
	}
	return nil
}

// KnownBackendCapabilities lists the capabilities whose backend the site may choose.
func KnownBackendCapabilities() []string {
	names := make([]string, 0, len(defaultBackends))
	for name := range defaultBackends {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

// resolvePath expands ~ and makes relative paths relative to the site file.
func resolvePath(base, p string) string {
	if p == "" {
		return ""
	}
	if p == "~" || strings.HasPrefix(p, "~/") {
		home, err := os.UserHomeDir()
		if err == nil {
			p = filepath.Join(home, strings.TrimPrefix(p, "~"))
		}
	}
	if !filepath.IsAbs(p) {
		p = filepath.Join(base, p)
	}
	return filepath.Clean(p)
}

// Spec returns the site entry for a node name, if there is one.
func (s *Site) Spec(name string) (NodeSpec, bool) {
	for _, n := range s.Nodes {
		if n.Name == name {
			return n, true
		}
	}
	return NodeSpec{}, false
}
