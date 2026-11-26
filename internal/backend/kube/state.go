package kube

import (
	"context"
	"fmt"
	"sort"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/fields"

	"github.com/asdf57/ktest/internal/site"
)

// DiscoverNodes lists the cluster's nodes with their InternalIP.
func (c *Client) DiscoverNodes(ctx context.Context) ([]site.Discovered, error) {
	list, err := c.Typed.CoreV1().Nodes().List(ctx, metav1.ListOptions{})
	if err != nil {
		return nil, fmt.Errorf("listing nodes: %w", err)
	}
	var nodes []site.Discovered
	for _, n := range list.Items {
		d := site.Discovered{Name: n.Name}
		for _, a := range n.Status.Addresses {
			if a.Type == corev1.NodeInternalIP && d.InternalIP == "" {
				d.InternalIP = a.Address
			}
		}
		nodes = append(nodes, d)
	}
	return nodes, nil
}

// NodeStatus is what the waits need to know about a node.
type NodeStatus struct {
	Ready         bool   `json:"ready"`
	BootID        string `json:"boot_id"`
	Unschedulable bool   `json:"unschedulable"`
}

func (c *Client) NodeStatus(ctx context.Context, name string) (NodeStatus, error) {
	n, err := c.Typed.CoreV1().Nodes().Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return NodeStatus{}, err
	}
	st := NodeStatus{BootID: n.Status.NodeInfo.BootID, Unschedulable: n.Spec.Unschedulable}
	for _, cond := range n.Status.Conditions {
		if cond.Type == corev1.NodeReady {
			st.Ready = cond.Status == corev1.ConditionTrue
		}
	}
	return st, nil
}

// PodState summarizes one pod the way kubectl's STATUS column does.
type PodState struct {
	Namespace string `json:"namespace"`
	Name      string `json:"name"`
	State     string `json:"state"`
	Settled   bool   `json:"settled"`
}

// PodsOnNode returns the state of every pod bound to the node.
func (c *Client) PodsOnNode(ctx context.Context, node, namespace string) ([]PodState, error) {
	list, err := c.Typed.CoreV1().Pods(namespace).List(ctx, metav1.ListOptions{
		FieldSelector: fields.OneTermEqualSelector("spec.nodeName", node).String(),
	})
	if err != nil {
		return nil, fmt.Errorf("listing pods on %s: %w", node, err)
	}
	states := make([]PodState, 0, len(list.Items))
	for i := range list.Items {
		state, settled := podState(&list.Items[i])
		states = append(states, PodState{Namespace: list.Items[i].Namespace, Name: list.Items[i].Name, State: state, Settled: settled})
	}
	return states, nil
}

// podState returns a short state and whether the pod is settled: running and
// ready, or finished, and not being deleted.
func podState(p *corev1.Pod) (string, bool) {
	if p.DeletionTimestamp != nil {
		return "Terminating", false
	}
	for _, s := range append(append([]corev1.ContainerStatus{}, p.Status.InitContainerStatuses...), p.Status.ContainerStatuses...) {
		if s.State.Waiting != nil && s.State.Waiting.Reason != "" {
			return s.State.Waiting.Reason, false
		}
	}
	switch p.Status.Phase {
	case corev1.PodSucceeded, corev1.PodFailed:
		return string(p.Status.Phase), true
	case corev1.PodRunning:
		for _, cond := range p.Status.Conditions {
			if cond.Type == corev1.PodReady && cond.Status == corev1.ConditionTrue {
				return "Running", true
			}
		}
		return "NotReady", false
	}
	return string(p.Status.Phase), false
}

// CountStates returns state -> count, e.g. {"Running": 80, "ContainerCreating": 3}.
func CountStates(states []PodState) map[string]int {
	counts := map[string]int{}
	for _, s := range states {
		counts[s.State]++
	}
	return counts
}

// FormatCounts renders counts in a stable order: "ContainerCreating=3 Running=80".
func FormatCounts(counts map[string]int) string {
	keys := make([]string, 0, len(counts))
	for k := range counts {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := ""
	for _, k := range keys {
		if out != "" {
			out += " "
		}
		out += fmt.Sprintf("%s=%d", k, counts[k])
	}
	return out
}
