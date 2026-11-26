package engine

import (
	"archive/tar"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/asdf57/ktest/internal/backend/ssh"
	"github.com/asdf57/ktest/internal/site"
)

// On the node, everything of a run lives in /run/ktest/<run>, a tmpfs ktest
// mounts (exec allowed, memory only: gone after a reboot). Only an armed boot sampler puts its unit and binary on disk,
// for exactly one boot (see armBootSampler).
func (r *run) nodeDir() string {
	return "/run/ktest/" + r.id
}

func (r *run) bootDir() string {
	return "/var/lib/ktest/" + r.id
}

// agentBinary returns the ktest-agent binary for a node architecture: next to
// the ktest binary, in $KTEST_HOME/.cache, or built there when Go is available.
func agentBinary(arch string) ([]byte, error) {
	name := "ktest-agent-linux-" + arch
	var dirs []string
	if exe, err := os.Executable(); err == nil {
		dirs = append(dirs, filepath.Dir(exe))
	}
	home := os.Getenv("KTEST_HOME")
	if home != "" {
		dirs = append(dirs, filepath.Join(home, ".cache"))
	}
	for _, d := range dirs {
		for _, candidate := range []string{name, "ktest-agent-" + Version + "-linux-" + arch} {
			if data, err := os.ReadFile(filepath.Join(d, candidate)); err == nil {
				return data, nil
			}
		}
	}
	if home == "" {
		return nil, fmt.Errorf("no %s next to the ktest binary (set KTEST_HOME to a checkout to build it)", name)
	}
	if _, err := exec.LookPath("go"); err != nil {
		return nil, fmt.Errorf("no %s in %s/.cache and no Go toolchain to build it", name, home)
	}
	out := filepath.Join(home, ".cache", name)
	cmd := exec.Command("go", "build", "-trimpath", "-ldflags", "-s -w", "-o", out, "./cmd/ktest-agent")
	cmd.Dir = home
	cmd.Env = append(os.Environ(), "CGO_ENABLED=0", "GOOS=linux", "GOARCH="+arch)
	if msg, err := cmd.CombinedOutput(); err != nil {
		return nil, fmt.Errorf("building %s: %v: %s", name, err, msg)
	}
	return os.ReadFile(out)
}

var archs = map[string]string{"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}

// ensureAgent makes sure this run's ktest-agent is on the node (it is copied
// again after every reboot) and returns its path.
func (r *run) ensureAgent(ctx context.Context, n site.Node) (string, error) {
	path := r.nodeDir() + "/ktest-agent"
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	res, err := r.ssh.Run(cctx, n, "uname -m; sha256sum "+path+" 2>/dev/null | cut -d' ' -f1", true, "")
	if err != nil {
		return "", err
	}
	lines := strings.Split(strings.TrimSpace(res.Stdout), "\n")
	arch, ok := archs[strings.TrimSpace(lines[0])]
	if !ok {
		return "", fmt.Errorf("%s: unsupported architecture %q", n.Name, lines[0])
	}
	binary, err := agentBinary(arch)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(binary)
	want := hex.EncodeToString(sum[:])
	if len(lines) > 1 && strings.TrimSpace(lines[1]) == want {
		return path, nil
	}
	r.mu.Lock()
	needUndo := !r.agentUndo[n.Name]
	r.agentUndo[n.Name] = true
	r.mu.Unlock()
	if needUndo {
		cleanup := fmt.Sprintf(`systemctl stop 'ktest-agent-%s-*' 2>/dev/null
rm -rf %s
if mountpoint -q /run/ktest && [ -z "$(ls -A /run/ktest)" ]; then
  umount /run/ktest
fi
true`, r.id, r.nodeDir())
		if _, err := r.journal.Push("remove ktest-agent from "+n.Name, UndoAction{Exec: &UndoExec{Node: n.Name, Cmd: cleanup, Sudo: true}}); err != nil {
			return "", err
		}
	}
	// /run is often mounted noexec: the agent runs from a private tmpfs (memory only, gone after a reboot).
	upload := fmt.Sprintf(`set -e
if ! mountpoint -q /run/ktest; then
  mkdir -p /run/ktest
  mount -t tmpfs -o mode=0700,size=256m tmpfs /run/ktest
fi
d=%s
mkdir -p "$d"
chmod 700 "$d"
cat > "$d/ktest-agent.tmp"
chmod 700 "$d/ktest-agent.tmp"
mv "$d/ktest-agent.tmp" "$d/ktest-agent"`, r.nodeDir())
	uctx, cancel2 := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel2()
	res, err = r.ssh.Run(uctx, n, upload, true, string(binary))
	if err != nil {
		return "", err
	}
	if res.RC != 0 {
		return "", fmt.Errorf("copying ktest-agent to %s: rc=%d %s", n.Name, res.RC, strings.TrimSpace(res.Stderr))
	}
	r.log.printf("ktest-agent (%s, %d KiB) copied to %s", arch, len(binary)/1024, n.Name)
	return path, nil
}

// pullDir copies a node directory into a local one (tar over SSH) and removes it on the node.
func (r *run) pullDir(ctx context.Context, n site.Node, remote, local string) error {
	cctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()
	res, err := r.ssh.Run(cctx, n, fmt.Sprintf("tar -C %s -cf - . && rm -rf %s", ssh.Quote(remote), ssh.Quote(remote)), true, "")
	if err != nil {
		return err
	}
	if res.RC != 0 {
		return fmt.Errorf("reading %s on %s: rc=%d %s", remote, n.Name, res.RC, strings.TrimSpace(res.Stderr))
	}
	if err := os.MkdirAll(local, 0o755); err != nil {
		return err
	}
	tr := tar.NewReader(strings.NewReader(res.Stdout))
	for {
		h, err := tr.Next()
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return err
		}
		name := filepath.Clean(h.Name)
		if h.Typeflag != tar.TypeReg || !filepath.IsLocal(name) {
			continue
		}
		data, err := io.ReadAll(tr)
		if err != nil {
			return err
		}
		if err := os.WriteFile(filepath.Join(local, name), data, 0o644); err != nil {
			return err
		}
	}
}
