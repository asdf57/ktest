# Python tools through uv: ty (types), pylint (lint), yapf (format), and the tests on the oldest
# Python that ktest supports.
TY := uv run --python 3.12 ty
PYTHON := uv run --python 3.12 python
PY_SRC := sdk/python scenarios demos hack
PY_PATH := sdk/python:sdk/python/tests:scenarios/flannel/lib:demos

.PHONY: install agent test typecheck lint fmt clean kind kind-down

# The ktest command in ~/.local/bin, from this checkout (changes to the code apply at once).
# uv tool update-shell adds ~/.local/bin to PATH in the shell's rc file, if it is not there.
install:
	uv tool install --force --editable .
	uv tool update-shell

# The node agent for both architectures (the engine also builds one on demand when Go is around).
agent:
	for arch in amd64 arm64; do \
		CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -ldflags "-s -w" -o .cache/ktest-agent-linux-$$arch ./cmd/ktest-agent; \
	done

test: typecheck lint
	go vet ./...
	go test ./...
	$(PYTHON) -m unittest discover -s sdk/python/tests

typecheck:
	$(TY) check

# pylint, and yapf in check mode: `make fmt` formats.
lint:
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m pylint $(PY_SRC)
	$(PYTHON) -m yapf --diff --recursive $(PY_SRC)

fmt:
	$(PYTHON) -m yapf --in-place --recursive $(PY_SRC)

clean:
	rm -rf .cache

# Throwaway local cluster with SSH-able nodes; writes .cache/kind/site.yaml.
kind:
	hack/kind.sh up

kind-down:
	hack/kind.sh down
