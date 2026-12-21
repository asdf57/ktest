# Python tools through uv: ty (types), ruff check and pylint (lint), ruff format (format), and the tests
# with coverage on the oldest Python that ktest supports.
TY := uv run --python 3.12 ty
PYTHON := uv run --python 3.12 python
PY_SRC := sdk/python scenarios hack cmd
PY_PATH := sdk/python:sdk/python/tests:scenarios/flannel/lib:scenarios/lib

.PHONY: venv agent wheel test typecheck lint fmt clean kind kind-down

# The virtual environment in .venv: ktest, ktest-api (the locked commit) and the dev tools.
# Then: source .venv/bin/activate
venv:
	uv sync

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

# The Go checks of the agent (gofmt, go vet, go test) run only if Go is installed.
test: typecheck lint
	if command -v go >/dev/null; then \
		cd agent && test -z "$$(gofmt -l . | tee /dev/stderr)" && go vet ./... && go test ./...; \
	else \
		echo "go is not installed: the Go checks of the agent do not run"; \
	fi
	$(PYTHON) -m coverage erase
	$(PYTHON) -m coverage run -m pytest -q -n auto
	$(PYTHON) -m coverage combine -q
	$(PYTHON) -m coverage report

typecheck:
	$(TY) check

# ruff check, pylint, and ruff format in check mode. pylint does only the checks that ruff and ty do not have
# (pyproject.toml). `make fmt` formats the code.
lint:
	$(PYTHON) -m ruff check $(PY_SRC)
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m pylint $(PY_SRC)
	$(PYTHON) -m ruff format --check $(PY_SRC)

fmt:
	$(PYTHON) -m ruff format $(PY_SRC)

clean:
	rm -rf .cache

# A temporary local cluster with SSH access to the nodes. It writes .cache/kind/site.yaml.
kind:
	hack/kind.sh up

kind-down:
	hack/kind.sh down
