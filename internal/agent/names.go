package agent

import "slices"

// samplerNames are the samplers' names, sorted. This file has no build
// constraint so the engine, which validates sampler names, still compiles on a
// development Mac; the samplers themselves are Linux only, like ktest.
var samplerNames = []string{"cni_exec", "kube_proxy", "pressure", "xtables_lock"}

// Samplers lists the sampler names.
func Samplers() []string {
	return slices.Clone(samplerNames)
}
