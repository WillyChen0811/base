package projsync

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"sort"
)

var errPFPaused = errors.New("已暂停同步")

func pfLoadPaused(dir string) (map[string]bool, error) {
	paused := map[string]bool{}
	b, err := os.ReadFile(filepath.Join(dir, "paused.json"))
	if errors.Is(err, os.ErrNotExist) {
		return paused, nil
	}
	if err != nil {
		return nil, err
	}
	if err = json.Unmarshal(b, &paused); err != nil || paused == nil {
		return nil, fmt.Errorf("无法读取暂停项目清单 %s", dir)
	}
	return paused, nil
}

// SetPaused 只改变该项目的调度，不搬目录、不清断点。先落盘再取消，
// 避免等待当前传输所持的单元锁。恢复后按新的网络条件重新估算。
func (s *PFSched) SetPaused(code string, paused bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if paused {
		us, err := PFUnitMoveLoadUnits(s.cfg.MetaDir)
		if err != nil {
			return err
		}
		if u, ok := PFFindUnit(us, code); !ok || u.State != PFUnitSyncing {
			return fmt.Errorf("项目 %s 未在同步中", code)
		}
	}
	if s.paused[code] == paused {
		return nil
	}
	next := maps.Clone(s.paused)
	if paused {
		next[code] = true
	} else {
		delete(next, code)
	}
	b, err := json.Marshal(next)
	if err != nil {
		return err
	}
	if err = writeFileAtomic(filepath.Join(s.cfg.MetaDir, "paused.json"), b, 0600); err != nil {
		return err
	}
	s.paused = next
	if paused {
		if cancel := s.unitCancel[code]; cancel != nil {
			cancel(errPFPaused)
		}
	} else {
		delete(s.units, code)
	}
	return nil
}

func (s *PFSched) IsPaused(code string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.paused[code]
}

func (s *PFSched) PausedUnits() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := []string{}
	for code, paused := range s.paused {
		if paused {
			out = append(out, code)
		}
	}
	sort.Strings(out)
	return out
}

// 定时与取最新在已持有单元锁时共用。暂停检查和登记取消函数不可分开，
// 否则暂停恰好落在两者之间时会漏掉当前轮次。
func (s *PFSched) runUnlessPaused(ctx context.Context, in PFRoundInput) (*PFRoundResult, error) {
	code := in.Unit.Code
	s.mu.Lock()
	if s.paused[code] {
		s.mu.Unlock()
		return nil, errPFPaused
	}
	// 两个入口都已在锁内重读登记表，确认恢复同步，允许下次停止再次写远端状态。
	delete(s.marked, code)
	run, cancel := context.WithCancelCause(ctx)
	s.unitCancel[code] = cancel
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		delete(s.unitCancel, code)
		s.mu.Unlock()
		cancel(nil)
	}()
	r, err := PFRoundRunUnit(run, in)
	if context.Cause(run) == errPFPaused {
		return r, errPFPaused
	}
	return r, err
}
