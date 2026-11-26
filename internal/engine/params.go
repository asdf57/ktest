package engine

import (
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Meta is what a scenario declares, as printed by `python -m ktest.runner describe`.
type Meta struct {
	Name     string               `json:"name"`
	Doc      string               `json:"doc,omitempty"`
	Requires []string             `json:"requires,omitempty"`
	Params   map[string]ParamSpec `json:"params,omitempty"`
}

// ParamSpec declares one typed scenario parameter.
type ParamSpec struct {
	Type    string `json:"type"`
	Default any    `json:"default,omitempty"`
	HasDef  bool   `json:"has_default"`
	Choices []any  `json:"choices,omitempty"`
	Doc     string `json:"doc,omitempty"`
}

var paramTypes = []string{"str", "int", "float", "bool", "duration"}

// Capabilities a scenario may require.
var knownCapabilities = []string{"node.exec", "node.reboot", "cluster.apply", "ansible.play"}

// ResolveParams fills declared defaults and converts --set key=value strings to the declared types.
func ResolveParams(meta Meta, sets []string) (map[string]any, error) {
	given := map[string]string{}
	for _, s := range sets {
		key, value, ok := strings.Cut(s, "=")
		if !ok {
			return nil, fmt.Errorf("--set %q: want key=value", s)
		}
		if _, declared := meta.Params[key]; !declared {
			return nil, fmt.Errorf("--set %s: scenario %s has no such param (has: %s)", key, meta.Name, strings.Join(paramNames(meta), ", "))
		}
		given[key] = value
	}
	out := map[string]any{}
	for name, spec := range meta.Params {
		if !slices.Contains(paramTypes, spec.Type) {
			return nil, fmt.Errorf("param %s: unknown type %q", name, spec.Type)
		}
		raw, set := given[name]
		var value any
		if set {
			v, err := convert(spec.Type, raw)
			if err != nil {
				return nil, fmt.Errorf("param %s: %w", name, err)
			}
			value = v
		} else if spec.HasDef {
			value = spec.Default
		} else {
			return nil, fmt.Errorf("param %s is required (--set %s=...)", name, name)
		}
		if len(spec.Choices) > 0 && !containsJSON(spec.Choices, value) {
			return nil, fmt.Errorf("param %s: %v is not one of %v", name, value, spec.Choices)
		}
		out[name] = value
	}
	return out, nil
}

func convert(typ, raw string) (any, error) {
	switch typ {
	case "int":
		return strconv.Atoi(raw)
	case "float":
		return strconv.ParseFloat(raw, 64)
	case "bool":
		return strconv.ParseBool(raw)
	case "duration":
		if _, err := ParseDuration(raw); err != nil {
			return nil, err
		}
		return raw, nil
	}
	return raw, nil
}

// ParseDuration accepts a Go duration string ("90s", "10m") or a number of seconds.
func ParseDuration(v any) (time.Duration, error) {
	switch d := v.(type) {
	case float64:
		return time.Duration(d * float64(time.Second)), nil
	case int:
		return time.Duration(d) * time.Second, nil
	case json.Number:
		f, err := d.Float64()
		return time.Duration(f * float64(time.Second)), err
	case string:
		if f, err := strconv.ParseFloat(d, 64); err == nil {
			return time.Duration(f * float64(time.Second)), nil
		}
		return time.ParseDuration(d)
	case nil:
		return 0, nil
	}
	return 0, fmt.Errorf("not a duration: %v", v)
}

func containsJSON(choices []any, v any) bool {
	want, _ := json.Marshal(v)
	for _, c := range choices {
		got, _ := json.Marshal(c)
		if string(got) == string(want) {
			return true
		}
	}
	return false
}

func paramNames(meta Meta) []string {
	names := make([]string, 0, len(meta.Params))
	for name := range meta.Params {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}
