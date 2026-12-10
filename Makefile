# Python tools through uv: ty (types), pylint (lint), yapf (format), and the tests with coverage on
# the oldest Python that ktest supports.
TY := uv run --python 3.12 ty
PYTHON := uv run --python 3.12 python
PY_SRC := sdk/python scenarios demos hack cmd
PY_PATH := sdk/python:sdk/python/tests:scenarios/flannel/lib:scenarios/portmap/lib:demos

.PHONY: agent wheel test typecheck lint fmt clean kind kind-down kind-api

# The node agent for both architectures (the engine also builds one on demand when Go is around).
agent:
	for arch in amd64 arm64; do \
		CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -buildvcs=false -ldflags "-s -w" \
			-o .cache/ktest-agent-linux-$$arch ./agent || exit 1; \
	done

# The release wheel in dist/: the package, cmd/, scenarios/ and the agents. The build adds cmd/
# and scenarios/ itself (pyproject.toml). The agents go in sdk/python/ktest/_bundle (not in git).
BUNDLE := sdk/python/ktest/_bundle
wheel: agent
	rm -rf $(BUNDLE) dist
	mkdir -p $(BUNDLE)
	cp .cache/ktest-agent-linux-amd64 .cache/ktest-agent-linux-arm64 $(BUNDLE)/
	uv build --wheel
	rm -rf $(BUNDLE)

test: typecheck lint
	go vet ./...
	go test ./...
	$(PYTHON) -m coverage erase
	$(PYTHON) -m coverage run -m unittest discover -s sdk/python/tests
	$(PYTHON) -m coverage combine -q
	$(PYTHON) -m coverage report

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

# The ktest-api server with its Swagger page for the kind cluster: http://127.0.0.1:8765/docs.
KIND := .cache/kind
kind-api:
	uv run --with fastapi --with uvicorn ktest-api serve --kubeconfig $(KIND)/kubeconfig \
		--inventory $(KIND)/inventory.yaml --ssh-user root --ssh-key $(KIND)/id_ed25519 \
		--known-hosts $(KIND)/known_hosts
