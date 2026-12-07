VERSION := $(shell cat VERSION)
LDFLAGS := -s -w -X github.com/asdf57/ktest/internal/engine.Version=$(VERSION)

TY := uvx ty@0.0.104

.PHONY: build test typecheck dist clean kind kind-down

build:
	CGO_ENABLED=0 go build -ldflags "$(LDFLAGS)-dev" -o .cache/ktest-dev ./cmd/ktest

test: typecheck
	go vet ./...
	go test ./...
	PYTHONPATH=sdk/python python3 -m unittest discover -s sdk/python/tests

typecheck:
	$(TY) check

# Static release binaries plus the lines to put in release.sha256. The CLI is
# also built for macOS on Apple silicon; the agent runs on nodes, so it is Linux only.
dist:
	mkdir -p dist
	for arch in amd64 arm64; do \
		CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -ldflags "$(LDFLAGS)" -o dist/ktest-$(VERSION)-linux-$$arch ./cmd/ktest; \
		CGO_ENABLED=0 GOOS=linux GOARCH=$$arch go build -trimpath -ldflags "$(LDFLAGS)" -o dist/ktest-agent-$(VERSION)-linux-$$arch ./cmd/ktest-agent; \
	done
	CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/ktest-$(VERSION)-darwin-arm64 ./cmd/ktest
	cd dist && sha256sum ktest-*$(VERSION)-*

clean:
	rm -rf .cache dist

# Throwaway local cluster with SSH-able nodes; writes .cache/kind/site.yaml.
kind:
	hack/kind.sh up

kind-down:
	hack/kind.sh down
