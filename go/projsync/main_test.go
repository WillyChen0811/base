package projsync

import (
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

// TestMain 把整个测试进程的 HOME / XDG_CONFIG_HOME 指到空的临时目录，隔离用户自己的 git 配置
// （cleanEnv 会清 GIT_*，所以不用 GIT_CONFIG_GLOBAL）。放在这里一次设好，测试里不必 t.Setenv，才能 t.Parallel；
// 代价是各测试共用这个家目录，所以任何测试都不要往全局 git 配置里写东西。
func TestMain(m *testing.M) {
	os.Exit(runIsolated(m))
}

func runIsolated(m *testing.M) int {
	h, err := os.MkdirTemp("", "projsync-home-")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	defer os.RemoveAll(h)
	os.Setenv("HOME", h)
	os.Setenv("XDG_CONFIG_HOME", filepath.Join(h, "xdg"))
	return m.Run()
}
