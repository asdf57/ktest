// Package kube is ktest's Kubernetes backend: generic apply/get/list/patch/
// delete of any kind, plus the node and pod reads the engine's waits need.
package kube

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"k8s.io/client-go/discovery"
	"k8s.io/client-go/discovery/cached/memory"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/restmapper"
	"k8s.io/client-go/tools/clientcmd"
)

// RunLabel marks every object ktest creates with the run that created it.
const RunLabel = "ktest.io/run"

// Ref identifies one object.
type Ref struct {
	APIVersion string `json:"api_version"`
	Kind       string `json:"kind"`
	Namespace  string `json:"namespace,omitempty"`
	Name       string `json:"name"`
}

func (r Ref) String() string {
	if r.Namespace == "" {
		return r.Kind + "/" + r.Name
	}
	return r.Kind + "/" + r.Namespace + "/" + r.Name
}

// Client wraps typed and dynamic clients for one cluster.
type Client struct {
	Typed   kubernetes.Interface
	dynamic dynamic.Interface
	mapper  *restmapper.DeferredDiscoveryRESTMapper
	Host    string
}

// New builds a client from a kubeconfig file.
func New(kubeconfig string) (*Client, error) {
	rules := &clientcmd.ClientConfigLoadingRules{ExplicitPath: kubeconfig}
	cfg, err := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(rules, &clientcmd.ConfigOverrides{}).ClientConfig()
	if err != nil {
		return nil, fmt.Errorf("kubeconfig %s: %w", kubeconfig, err)
	}
	cfg.QPS = 50
	cfg.Burst = 100
	cfg.UserAgent = "ktest"
	typed, err := kubernetes.NewForConfig(cfg)
	if err != nil {
		return nil, err
	}
	dyn, err := dynamic.NewForConfig(cfg)
	if err != nil {
		return nil, err
	}
	disc, err := discovery.NewDiscoveryClientForConfig(cfg)
	if err != nil {
		return nil, err
	}
	mapper := restmapper.NewDeferredDiscoveryRESTMapper(memory.NewMemCacheClient(disc))
	return &Client{Typed: typed, dynamic: dyn, mapper: mapper, Host: cfg.Host}, nil
}

// resource maps apiVersion/kind to a dynamic resource interface.
func (c *Client) resource(apiVersion, kind, namespace string) (dynamic.ResourceInterface, bool, error) {
	gv, err := schema.ParseGroupVersion(apiVersion)
	if err != nil {
		return nil, false, err
	}
	mapping, err := c.mapper.RESTMapping(gv.WithKind(kind).GroupKind(), gv.Version)
	if meta.IsNoMatchError(err) {
		// The kind may be new since discovery was cached (e.g. a CRD applied earlier in the run).
		c.mapper.Reset()
		mapping, err = c.mapper.RESTMapping(gv.WithKind(kind).GroupKind(), gv.Version)
	}
	if err != nil {
		return nil, false, err
	}
	if mapping.Scope.Name() == meta.RESTScopeNameNamespace {
		if namespace == "" {
			namespace = "default"
		}
		return c.dynamic.Resource(mapping.Resource).Namespace(namespace), true, nil
	}
	return c.dynamic.Resource(mapping.Resource), false, nil
}

// Decode splits a multi-document YAML or JSON manifest into objects.
func Decode(manifest string) ([]*unstructured.Unstructured, error) {
	decoder := utilyaml.NewYAMLOrJSONDecoder(bytes.NewBufferString(manifest), 4096)
	var objs []*unstructured.Unstructured
	for {
		var raw map[string]any
		err := decoder.Decode(&raw)
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, err
		}
		if len(raw) == 0 {
			continue
		}
		obj := &unstructured.Unstructured{Object: raw}
		if obj.GetAPIVersion() == "" || obj.GetKind() == "" || obj.GetName() == "" {
			return nil, fmt.Errorf("every object needs apiVersion, kind and metadata.name")
		}
		objs = append(objs, obj)
	}
	return objs, nil
}

// RefOf returns the reference of a decoded object, with the namespace it will land in.
func (c *Client) RefOf(obj *unstructured.Unstructured) (Ref, error) {
	_, namespaced, err := c.resource(obj.GetAPIVersion(), obj.GetKind(), obj.GetNamespace())
	if err != nil {
		return Ref{}, err
	}
	ref := Ref{APIVersion: obj.GetAPIVersion(), Kind: obj.GetKind(), Name: obj.GetName()}
	if namespaced {
		ref.Namespace = obj.GetNamespace()
		if ref.Namespace == "" {
			ref.Namespace = "default"
		}
	}
	return ref, nil
}

// Owner returns the run label of an existing object, whether it exists, or an error.
func (c *Client) Owner(ctx context.Context, ref Ref) (string, bool, error) {
	obj, err := c.Get(ctx, ref)
	if err != nil {
		return "", false, err
	}
	if obj == nil {
		return "", false, nil
	}
	return obj.GetLabels()[RunLabel], true, nil
}

// Apply server-side applies one object; with a run label value it is labelled
// as created by that run.
func (c *Client) Apply(ctx context.Context, obj *unstructured.Unstructured, runLabel string) (Ref, error) {
	ref, err := c.RefOf(obj)
	if err != nil {
		return Ref{}, err
	}
	if runLabel != "" {
		labels := obj.GetLabels()
		if labels == nil {
			labels = map[string]string{}
		}
		labels[RunLabel] = runLabel
		obj.SetLabels(labels)
	}
	obj.SetNamespace(ref.Namespace)
	data, err := json.Marshal(obj.Object)
	if err != nil {
		return Ref{}, err
	}
	res, _, err := c.resource(ref.APIVersion, ref.Kind, ref.Namespace)
	if err != nil {
		return Ref{}, err
	}
	force := true
	_, err = res.Patch(ctx, ref.Name, types.ApplyPatchType, data, metav1.PatchOptions{FieldManager: "ktest", Force: &force})
	if err != nil {
		return Ref{}, fmt.Errorf("apply %s: %w", ref, err)
	}
	return ref, nil
}

// Get returns an object, or nil when it does not exist.
func (c *Client) Get(ctx context.Context, ref Ref) (*unstructured.Unstructured, error) {
	res, _, err := c.resource(ref.APIVersion, ref.Kind, ref.Namespace)
	if err != nil {
		return nil, err
	}
	obj, err := res.Get(ctx, ref.Name, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("get %s: %w", ref, err)
	}
	return obj, nil
}

// ListOptions select objects of one kind.
type ListOptions struct {
	APIVersion    string `json:"api_version"`
	Kind          string `json:"kind"`
	Namespace     string `json:"namespace,omitempty"`
	AllNamespaces bool   `json:"all_namespaces,omitempty"`
	LabelSelector string `json:"label_selector,omitempty"`
	FieldSelector string `json:"field_selector,omitempty"`
}

// List returns all matching objects (unpaged in one request).
func (c *Client) List(ctx context.Context, o ListOptions) ([]map[string]any, error) {
	gv, err := schema.ParseGroupVersion(o.APIVersion)
	if err != nil {
		return nil, err
	}
	mapping, err := c.mapper.RESTMapping(gv.WithKind(o.Kind).GroupKind(), gv.Version)
	if err != nil {
		return nil, err
	}
	var res dynamic.ResourceInterface = c.dynamic.Resource(mapping.Resource)
	if mapping.Scope.Name() == meta.RESTScopeNameNamespace && !o.AllNamespaces {
		ns := o.Namespace
		if ns == "" {
			ns = "default"
		}
		res = c.dynamic.Resource(mapping.Resource).Namespace(ns)
	}
	list, err := res.List(ctx, metav1.ListOptions{LabelSelector: o.LabelSelector, FieldSelector: o.FieldSelector})
	if err != nil {
		return nil, fmt.Errorf("list %s: %w", o.Kind, err)
	}
	items := make([]map[string]any, 0, len(list.Items))
	for _, item := range list.Items {
		items = append(items, item.Object)
	}
	return items, nil
}

// Patch applies a merge, strategic or JSON patch.
func (c *Client) Patch(ctx context.Context, ref Ref, patchType string, patch any) error {
	pt := map[string]types.PatchType{
		"merge":     types.MergePatchType,
		"strategic": types.StrategicMergePatchType,
		"json":      types.JSONPatchType,
	}[patchType]
	if pt == "" {
		return fmt.Errorf("patch type must be merge, strategic or json, not %q", patchType)
	}
	data, err := json.Marshal(patch)
	if err != nil {
		return err
	}
	res, _, err := c.resource(ref.APIVersion, ref.Kind, ref.Namespace)
	if err != nil {
		return err
	}
	if _, err := res.Patch(ctx, ref.Name, pt, data, metav1.PatchOptions{FieldManager: "ktest"}); err != nil {
		return fmt.Errorf("patch %s: %w", ref, err)
	}
	return nil
}

// Delete removes an object (absent is fine) and, when wait > 0, waits until it is gone.
func (c *Client) Delete(ctx context.Context, ref Ref, wait time.Duration) error {
	res, _, err := c.resource(ref.APIVersion, ref.Kind, ref.Namespace)
	if err != nil {
		return err
	}
	policy := metav1.DeletePropagationForeground
	err = res.Delete(ctx, ref.Name, metav1.DeleteOptions{PropagationPolicy: &policy})
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("delete %s: %w", ref, err)
	}
	if wait <= 0 {
		return nil
	}
	deadline := time.Now().Add(wait)
	for {
		obj, err := c.Get(ctx, ref)
		if err == nil && obj == nil {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("delete %s: still present after %s", ref, wait)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(time.Second):
		}
	}
}

// Logs returns a container's log (previous = the last terminated instance).
func (c *Client) Logs(ctx context.Context, namespace, pod, container string, previous bool, since time.Duration, tail *int64) (string, error) {
	opts := &corev1.PodLogOptions{Container: container, Previous: previous, TailLines: tail, Timestamps: true}
	if since > 0 {
		seconds := int64(since.Seconds())
		opts.SinceSeconds = &seconds
	}
	data, err := c.Typed.CoreV1().Pods(namespace).GetLogs(pod, opts).DoRaw(ctx)
	if err != nil {
		return "", fmt.Errorf("logs of %s/%s: %w", namespace, pod, err)
	}
	return string(data), nil
}
