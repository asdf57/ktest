# Python tools through uv: ty for types, and the tests on the oldest Python ktest supports.
TY := uv run --python 3.12 ty
PYTHON := uv run --python 3.12 python

.PHONY: agent test typecheck clean kind kind-down

# The node agent for both architectures (the engine also builds one on demand when Go is around).
agent:
	for arch in amd64 arm64; do \
		CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -ldflags "-s -w" -o .cache/ktest-agent-linux-$$arch ./cmd/ktest-agent; \
	done

test: typecheck
	go vet ./...
	go test ./...
	PYTHONPATH=sdk/python $(PYTHON) -m unittest discover -s sdk/python/tests

typecheck:
	$(TY) check

clean:
	rm -rf .cache

# Throwaway local cluster with SSH-able nodes; writes .cache/kind/site.yaml.
kind:
	hack/kind.sh up

kind-down:
	hack/kind.sh down
