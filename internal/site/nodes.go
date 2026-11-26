package site

import (
	"fmt"
	"sort"
)

// Node is a resolved node: discovered from the kube API and/or listed in the site.
type Node struct {
	Name        string `json:"name"`
	Address     string `json:"address"`
	User        string `json:"user,omitempty"`
	Port        int    `json:"port,omitempty"`
	Disruptable bool   `json:"disruptable"`
	InCluster   bool   `json:"in_cluster"`
}

// Discovered is a node as the kube API reports it.
type Discovered struct {
	Name       string
	InternalIP string
}

// Resolve merges discovered nodes with the site's node entries. Site entries
// win field by field; entries unknown to the API are kept but marked as not in
// the cluster. Without discovery only site entries are used.
func (s *Site) Resolve(discovered []Discovered) ([]Node, []string, error) {
	var warnings []string
	byName := map[string]Node{}
	if *s.Discover {
		for _, d := range discovered {
			byName[d.Name] = Node{Name: d.Name, Address: d.InternalIP, InCluster: true}
		}
	} else {
		known := map[string]bool{}
		for _, d := range discovered {
			known[d.Name] = true
		}
		for _, spec := range s.Nodes {
			byName[spec.Name] = Node{Name: spec.Name, InCluster: known[spec.Name]}
		}
	}
	for _, spec := range s.Nodes {
		n, ok := byName[spec.Name]
		if !ok {
			n = Node{Name: spec.Name}
			warnings = append(warnings, fmt.Sprintf("node %s is in the site file but not in the cluster", spec.Name))
		}
		if spec.Address != "" {
			n.Address = spec.Address
		}
		n.User = spec.User
		n.Port = spec.Port
		n.Disruptable = spec.Disruptable
		byName[spec.Name] = n
	}
	nodes := make([]Node, 0, len(byName))
	for _, n := range byName {
		if n.Address == "" {
			return nil, warnings, fmt.Errorf("node %s has no address: set nodes[].address in the site file", n.Name)
		}
		if n.User == "" {
			n.User = s.SSH.User
		}
		if n.Port == 0 {
			n.Port = s.SSH.Port
		}
		nodes = append(nodes, n)
	}
	sort.Slice(nodes, func(i, j int) bool { return nodes[i].Name < nodes[j].Name })
	return nodes, warnings, nil
}
