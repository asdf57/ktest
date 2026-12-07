package ansible

import (
	"os"
	"slices"
	"testing"
)

// testdata/*.json: ansible-inventory -i hosts.yaml --list [--export] (ansible-core 2.22), run in testdata.
func TestParseInventory(t *testing.T) {
	list, err := os.ReadFile("testdata/list.json")
	if err != nil {
		t.Fatal(err)
	}
	export, err := os.ReadFile("testdata/export.json")
	if err != nil {
		t.Fatal(err)
	}
	inv, err := ParseInventory(list, export)
	if err != nil {
		t.Fatal(err)
	}
	cp2 := inv.Hosts["cp2"]
	if want := []string{"k8s", "k8s_coordinators"}; !slices.Equal(cp2.Groups, want) {
		t.Errorf("cp2 groups %v, want %v", cp2.Groups, want)
	}
	// hostvars are merged: host, group_vars file, parent group, all.
	for k, want := range map[string]any{"ansible_host": "10.0.0.2", "etcd_member": true, "api_port": 6443.0, "k8s_version": "1.31", "site_name": "lab"} {
		if got := cp2.Hostvars[k]; got != want {
			t.Errorf("cp2 hostvars[%s] = %v, want %v", k, got, want)
		}
	}
	// group vars are each group's own.
	if got := inv.Groups["k8s_coordinators"]; len(got) != 1 || got["api_port"] != 6443.0 {
		t.Errorf("k8s_coordinators vars %v", got)
	}
	if got := inv.Groups["k8s"]["k8s_version"]; got != "1.31" {
		t.Errorf("k8s vars k8s_version = %v", got)
	}
	if got := inv.Groups["all"]["site_name"]; got != "lab" {
		t.Errorf("all vars site_name = %v", got)
	}
	if got := inv.Groups["k8s_workers"]; got == nil || len(got) != 0 {
		t.Errorf("k8s_workers vars %v, want empty", got)
	}
	if w1 := inv.Hosts["w1"]; !slices.Equal(w1.Groups, []string{"k8s", "k8s_workers"}) {
		t.Errorf("w1 groups %v", w1.Groups)
	}
}
