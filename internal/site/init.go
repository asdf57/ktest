package site

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"slices"
	"sort"
	"strings"
	"text/template"
)

// InitOptions are the inputs of `ktest init`.
type InitOptions struct {
	Kubeconfig  string
	User        string
	Identity    string
	Certificate string
	ProxyJump   string
	Become      string
	Disruptable []string
	Inventory   string // optional Ansible inventory to take node addresses/users from
	Group       string // inventory group to import (default: all)
	ProjectDir  string // optional Ansible project dir for ansible.play
}

// InventoryNodes reads hosts from an Ansible inventory with `ansible-inventory --list`.
func InventoryNodes(inventory, group string) ([]NodeSpec, error) {
	out, err := exec.Command("ansible-inventory", "-i", inventory, "--list").Output()
	if err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			return nil, fmt.Errorf("ansible-inventory: %s", strings.TrimSpace(string(exitErr.Stderr)))
		}
		return nil, fmt.Errorf("ansible-inventory: %w", err)
	}
	var inv map[string]json.RawMessage
	if err := json.Unmarshal(out, &inv); err != nil {
		return nil, err
	}
	var meta struct {
		Hostvars map[string]map[string]any `json:"hostvars"`
	}
	if raw, ok := inv["_meta"]; ok {
		json.Unmarshal(raw, &meta)
	}
	if group == "" {
		group = "all"
	}
	hosts, err := GroupHosts(inv, group, map[string]bool{})
	if err != nil {
		return nil, err
	}
	sort.Strings(hosts)
	var nodes []NodeSpec
	for _, h := range slices.Compact(hosts) {
		vars := meta.Hostvars[h]
		n := NodeSpec{Name: h}
		if v, ok := vars["ansible_host"].(string); ok {
			n.Address = v
		}
		if v, ok := vars["ansible_user"].(string); ok {
			n.User = v
		}
		if v, ok := vars["ansible_port"].(float64); ok {
			n.Port = int(v)
		}
		nodes = append(nodes, n)
	}
	return nodes, nil
}

// GroupHosts returns the hosts of a group and its children, from `ansible-inventory --list` output.
func GroupHosts(inv map[string]json.RawMessage, group string, seen map[string]bool) ([]string, error) {
	if seen[group] {
		return nil, nil
	}
	seen[group] = true
	raw, ok := inv[group]
	if !ok {
		return nil, fmt.Errorf("inventory has no group %q", group)
	}
	var g struct {
		Hosts    []string `json:"hosts"`
		Children []string `json:"children"`
	}
	if err := json.Unmarshal(raw, &g); err != nil {
		return nil, err
	}
	hosts := append([]string{}, g.Hosts...)
	for _, child := range g.Children {
		if _, ok := inv[child]; !ok {
			continue // listed but empty: ansible-inventory leaves e.g. "ungrouped" out
		}
		more, err := GroupHosts(inv, child, seen)
		if err != nil {
			return nil, err
		}
		hosts = append(hosts, more...)
	}
	return hosts, nil
}

var siteTemplate = template.Must(template.New("site").Parse(`# ktest site file: how to reach this cluster's nodes. See DESIGN.md section 4.
kubeconfig: {{.Kubeconfig}}

ssh:
{{- if .User}}
  user: {{.User}}
{{- end}}
{{- if .Identity}}
  identity: {{.Identity}}
{{- end}}
{{- if .Certificate}}
  certificate: {{.Certificate}}
{{- end}}
{{- if .ProxyJump}}
  proxy_jump: {{.ProxyJump}}
{{- end}}
  become: {{.Become}}
  # known_hosts: ~/.ssh/known_hosts   # host keys are checked strictly

# Nodes come from the kube API (name + InternalIP). Entries below override by name.
discover: true
nodes:
{{- range .Nodes}}
  - name: {{.Name}}
{{- if .Address}}
    address: {{.Address}}
{{- end}}
{{- if .User}}
    user: {{.User}}
{{- end}}
{{- if .Port}}
    port: {{.Port}}
{{- end}}
    disruptable: {{.Disruptable}}
{{- else}} []
{{- end}}

guards:
  max_disrupted: 1                 # nodes disrupted at the same time
  require_confirm: [node.reboot]   # asked on the terminal unless --yes

backends:
  node.reboot: ssh                 # or: { ansible: { play: plays/reboot.yml, vars: {} } }
{{- if or .ProjectDir .Inventory}}

ansible:
{{- if .ProjectDir}}
  project_dir: {{.ProjectDir}}
{{- end}}
{{- if .Inventory}}
  inventory: {{.Inventory}}
{{- end}}
{{- end}}

results:
  dir: runs
`))

// Render writes a site file for the options; inventory nodes and disruptable
// names become node entries.
func Render(opts InitOptions) ([]byte, error) {
	var nodes []NodeSpec
	if opts.Inventory != "" {
		inv, err := InventoryNodes(opts.Inventory, opts.Group)
		if err != nil {
			return nil, err
		}
		nodes = inv
	}
	for _, name := range opts.Disruptable {
		i := slices.IndexFunc(nodes, func(n NodeSpec) bool { return n.Name == name })
		if i < 0 {
			nodes = append(nodes, NodeSpec{Name: name})
			i = len(nodes) - 1
		}
		nodes[i].Disruptable = true
	}
	if opts.Become == "" {
		opts.Become = "sudo"
	}
	if opts.Become == "none" {
		opts.Become = `""`
	}
	data := struct {
		InitOptions
		Nodes []NodeSpec
	}{opts, nodes}
	var buf bytes.Buffer
	if err := siteTemplate.Execute(&buf, data); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}
