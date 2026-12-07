VERSION := $(shell cat VERSION)
LDFLAGS := -s -w -X github.com/asdf57/ktest/internal/engine.Version=$(VERSION)

# Python tools through uv: ty for types, and the tests on the oldest Python the SDK supports.
TY := uvx ty@0.0.104
PYTHON := uv run --no-project --python 3.12 python

.PHONY: build test typecheck dist clean kind kind-down

build:
	CGO_ENABLED=0 go build -ldflags "$(LDFLAGS)-dev" -o .cache/ktest-dev ./cmd/ktest

test: typecheck
	go vet ./...
	go test ./...
	PYTHONPATH=sdk/python $(PYTHON) -m unittest discover -s sdk/python/tests

typecheck:
	$(TY) check

# sha256sum, or shasum on macOS (same output format).
SHA256 := $(shell command -v sha256sum || echo shasum -a 256)

# Static release binaries plus the lines to put in release.sha256. ktest runs
# on Linux only, but this also works from a Mac (Go cross-compiles).
dist:
	mkdir -p dist
	for arch in amd64 arm64; do \
		CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -ldflags "$(LDFLAGS)" -o dist/ktest-$(VERSION)-linux-$$arch ./cmd/ktest; \
		CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -ldflags "$(LDFLAGS)" -o dist/ktest-agent-$(VERSION)-linux-$$arch ./cmd/ktest-agent; \
	done
	cd dist && $(SHA256) ktest-*$(VERSION)-linux-*

clean:
	rm -rf .cache dist

# Throwaway local cluster with SSH-able nodes; writes .cache/kind/site.yaml.
kind:
	hack/kind.sh up

kind-down:
	hack/kind.sh down
