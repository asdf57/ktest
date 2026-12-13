# Python tools through uv: ty (types), pylint (lint), yapf (format), and the tests with coverage on
# the oldest Python that ktest supports.
TY := uv run --python 3.12 ty
PYTHON := uv run --python 3.12 python
PY_SRC := sdk/python scenarios hack cmd
PY_PATH := sdk/python:sdk/python/tests:scenarios/flannel/lib:scenarios/portmap/lib

.PHONY: agent wheel test typecheck lint fmt clean kind kind-down kind-api

# The node agent for both architectures. If Go is installed, the engine also builds an agent when a
# node needs it.
agent:
	for arch in amd64 arm64; do \
		(cd agent && CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -buildvcs=false \
			-ldflags "-s -w" -o ../.cache/ktest-agent-linux-$$arch .) || exit 1; \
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
	cd agent && go vet ./... && go test ./...
	$(PYTHON) -m coverage erase
	$(PYTHON) -m coverage run -m unittest discover -s sdk/python/tests
	$(PYTHON) -m coverage combine -q
	$(PYTHON) -m coverage report

typecheck:
	$(TY) check

# pylint, and yapf in check mode. `make fmt` formats the code.
lint:
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m pylint $(PY_SRC)
	$(PYTHON) -m yapf --diff --recursive $(PY_SRC)

fmt:
	$(PYTHON) -m yapf --in-place --recursive $(PY_SRC)

clean:
	rm -rf .cache

# A temporary local cluster with SSH access to the nodes. It writes .cache/kind/site.yaml.
kind:
	hack/kind.sh up

kind-down:
	hack/kind.sh down

# The ktest-api server with its Swagger page for the kind cluster: http://127.0.0.1:8765/docs.
KIND := .cache/kind
kind-api:
	uv run --with fastapi --with uvicorn ktest-api serve --kubeconfig $(KIND)/kubeconfig \
		--inventory $(KIND)/inventory.yaml --ssh-key $(KIND)/id_ed25519
