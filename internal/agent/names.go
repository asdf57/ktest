package agent

import "slices"

// samplerNames are the samplers' names, sorted. This file has no build
// constraint: the engine validates sampler names on any OS (the CLI also builds
// for macOS), while the samplers themselves only build on Linux.
var samplerNames = []string{"cni_exec", "kube_proxy", "pressure", "xtables_lock"}

// Samplers lists the sampler names.
func Samplers() []string {
	return slices.Clone(samplerNames)
}
