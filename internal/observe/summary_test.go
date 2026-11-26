package observe

import (
	"testing"
)

func TestLockSummary(t *testing.T) {
	data := []byte(`{"t":10.0,"waiters":0}
{"t":11.0,"waiters":2,"holders":[{"pid":5,"comm":"portmap","cmd":"portmap"}],"waiting":{"iptables":2}}
{"t":14.0,"waiters":0,"holders":[{"pid":6,"comm":"kube-proxy","cmd":"iptables-restore"}]}
{"t":15.0,"waiters":0}
{"t":16.0,"waiters":0}
`)
	s := Summarize("xtables_lock", data)
	if s["held_seconds"] != 4.0 || s["waiting_seconds"] != 3.0 || s["max_waiters"] != 2.0 {
		t.Fatalf("got %v", s)
	}
	byComm := s["held_by_comm"].(map[string]float64)
	if byComm["portmap"] != 3 || byComm["kube-proxy"] != 1 {
		t.Fatalf("by comm %v", byComm)
	}
	if longest := s["longest_hold"].(map[string]any); longest["comm"] != "portmap" || longest["seconds"] != 3.0 {
		t.Fatalf("longest %v", longest)
	}
}

func TestExecSummary(t *testing.T) {
	data := []byte(`{"method":"proc_connector"}
{"program":"portmap","cni_command":"ADD","start":1.0,"end":3.0,"duration":2.0,"t":3.0}
{"program":"iptables","start":1.5,"end":2.0,"duration":0.5,"t":2.0}
{"program":"portmap","cni_command":"DEL","start":2.5,"end":2.6,"duration":0.1,"t":2.6}
`)
	s := Summarize("cni_exec", data)
	if s["method"] != "proc_connector" || s["processes"] != 3 || s["max_concurrent"] != 2 {
		t.Fatalf("got %v", s)
	}
	cni := s["by_cni_command"].(map[string]any)
	if cni["portmap ADD"].(map[string]any)["max"] != 2.0 {
		t.Fatalf("cni %v", cni)
	}
}
