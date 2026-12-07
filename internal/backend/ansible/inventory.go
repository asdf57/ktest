package ansible

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"

	"github.com/asdf57/ktest/internal/site"
)

// Inventory is what tests see of the site's Ansible inventory: each host's
// groups and variables, and each group's own variables.
type Inventory struct {
	Hosts  map[string]InventoryHost  `json:"hosts"`
	Groups map[string]map[string]any `json:"groups"` // group -> its own vars (group_vars, inventory vars)
}

// InventoryHost is one inventory host.
type InventoryHost struct {
	Groups   []string       `json:"groups"`   // every group it is in, through children too; not "all"
	Hostvars map[string]any `json:"hostvars"` // as a play sees hostvars[host]: group vars merged in
}

// Inventory reads the site's inventory with ansible-inventory: once as Ansible
// resolves it (merged hostvars), once with --export (each group's own vars).
func (r *Runner) Inventory(ctx context.Context) (*Inventory, error) {
	if r.cfg.Inventory == "" {
		return nil, errors.New("the site file has no ansible.inventory; node groups and vars come from it")
	}
	list, err := r.inventoryJSON(ctx)
	if err != nil {
		return nil, err
	}
	export, err := r.inventoryJSON(ctx, "--export")
	if err != nil {
		return nil, err
	}
	return ParseInventory(list, export)
}

func (r *Runner) inventoryJSON(ctx context.Context, extra ...string) ([]byte, error) {
	// ansible-inventory sits next to ansible-playbook.
	bin := "ansible-inventory"
	if strings.Contains(r.cfg.Playbook, "/") {
		bin = filepath.Join(filepath.Dir(r.cfg.Playbook), bin)
	}
	cmd := exec.CommandContext(ctx, bin, append([]string{"-i", r.cfg.Inventory, "--list"}, extra...)...)
	cmd.Dir = r.cfg.ProjectDir
	out, err := cmd.Output()
	if err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			return nil, fmt.Errorf("ansible-inventory: %s", strings.TrimSpace(string(exitErr.Stderr)))
		}
		return nil, fmt.Errorf("ansible-inventory: %w", err)
	}
	return out, nil
}

// ParseInventory combines `ansible-inventory --list` and `--list --export` output.
func ParseInventory(list, export []byte) (*Inventory, error) {
	var groups map[string]json.RawMessage
	if err := json.Unmarshal(export, &groups); err != nil {
		return nil, fmt.Errorf("ansible-inventory --export: %w", err)
	}
	var merged struct {
		Meta struct {
			Hostvars map[string]map[string]any `json:"hostvars"`
		} `json:"_meta"`
	}
	if err := json.Unmarshal(list, &merged); err != nil {
		return nil, fmt.Errorf("ansible-inventory --list: %w", err)
	}
	inv := &Inventory{Hosts: map[string]InventoryHost{}, Groups: map[string]map[string]any{}}
	host := func(name string) InventoryHost {
		h, ok := inv.Hosts[name]
		if !ok {
			h = InventoryHost{Groups: []string{}, Hostvars: map[string]any{}}
			if vars := merged.Meta.Hostvars[name]; vars != nil {
				h.Hostvars = vars
			}
		}
		return h
	}
	for name := range merged.Meta.Hostvars {
		inv.Hosts[name] = host(name)
	}
	for group, raw := range groups {
		if group == "_meta" {
			continue
		}
		var g struct {
			Vars map[string]any `json:"vars"`
		}
		if err := json.Unmarshal(raw, &g); err != nil {
			return nil, fmt.Errorf("group %s: %w", group, err)
		}
		if g.Vars == nil {
			g.Vars = map[string]any{}
		}
		inv.Groups[group] = g.Vars
		members, err := site.GroupHosts(groups, group, map[string]bool{})
		if err != nil {
			return nil, err
		}
		for _, name := range members {
			h := host(name)
			if group != "all" && !slices.Contains(h.Groups, group) {
				h.Groups = append(h.Groups, group)
			}
			inv.Hosts[name] = h
		}
	}
	for name, h := range inv.Hosts {
		slices.Sort(h.Groups)
		inv.Hosts[name] = h
	}
	return inv, nil
}
