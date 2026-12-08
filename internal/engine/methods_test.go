package engine

import (
	"os"
	"path/filepath"
	"regexp"
	"testing"
)

// Every engine method the Python SDK calls must be registered.
func TestSDKMethodsRegistered(t *testing.T) {
	methods := (&run{}).methods()
	files, _ := filepath.Glob("../../sdk/python/ktest/*.py")
	call := regexp.MustCompile(`call(?:_obj)?\(\s*"([a-z_.]+)"`)
	seen := 0
	for _, f := range files {
		data, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		for _, m := range call.FindAllStringSubmatch(string(data), -1) {
			seen++
			if _, ok := methods[m[1]]; !ok {
				t.Errorf("%s calls %q, which the engine does not register", filepath.Base(f), m[1])
			}
		}
	}
	if seen < 20 {
		t.Fatalf("found only %d SDK calls; the pattern is broken", seen)
	}
}
