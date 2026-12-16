package projsync

import (
	"path/filepath"
	"sort"
	"sync"
	"time"
)

// PFActiveTransfer 是活动文件的瞬时进度。Done 包含本次已写入但还没确认完整块的字节；
// 仅供显示，断点恢复仍以 meta 和校验结果为准。ETASeconds 为 -1 表示暂不能估计。
type PFActiveTransfer struct {
	Unit       string `json:"unit"`
	Path       string `json:"path"`
	Dir        string `json:"dir"`
	Done       int64  `json:"done"`
	Total      int64  `json:"total"`
	BPS        int64  `json:"bps"`
	ETASeconds int64  `json:"eta_seconds"`
}

type pfLiveBytes struct {
	mu   sync.Mutex
	done int64
	// 约每秒一份样本，取最近几秒的平均值；每次续传从已核验偏移重新计速。
	samples [5]pfLiveSample
}
type pfLiveSample struct {
	at   time.Time
	done int64
}

func (l *pfLiveBytes) begin(offset int64, now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.done = offset
	l.samples = [5]pfLiveSample{{now, offset}}
}
func (l *pfLiveBytes) advance(done int64, now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.done = done
	if now.Sub(l.samples[0].at) >= time.Second {
		copy(l.samples[1:], l.samples[:])
		l.samples[0] = pfLiveSample{now, done}
	}
}
func (l *pfLiveBytes) snapshot(total int64, now time.Time) PFActiveTransfer {
	l.mu.Lock()
	defer l.mu.Unlock()
	t := PFActiveTransfer{Done: l.done, Total: total, ETASeconds: -1}
	if t.Done == total {
		t.ETASeconds = 0
	}
	for _, s := range l.samples {
		elapsed := now.Sub(s.at)
		if elapsed > 5*time.Second || s.at.IsZero() {
			break
		}
		if elapsed >= 250*time.Millisecond {
			t.BPS = int64(float64(l.done-s.done) / elapsed.Seconds())
		}
	}
	if t.BPS > 0 && t.Done < total {
		t.ETASeconds = 1 + (total-t.Done-1)/t.BPS
	}
	return t
}

// ActiveTransfers 只读内存，不等待网络或磁盘。按提交顺序返回，避免并行传输时界面跳动。
func (m *PFTransfer) ActiveTransfers() []PFActiveTransfer {
	m.mu.Lock()
	defer m.mu.Unlock()
	jobs := make([]*pfTrJob, 0, len(m.running))
	for j := range m.running {
		jobs = append(jobs, j)
	}
	sort.Slice(jobs, func(a, b int) bool { return jobs[a].seq < jobs[b].seq })
	out := make([]PFActiveTransfer, 0, len(jobs))
	for _, j := range jobs {
		t := j.live.snapshot(j.spec.Size, time.Now())
		t.Unit, t.Path = j.spec.Unit, j.spec.Path
		if t.Path == "" {
			t.Path = filepath.Base(j.spec.Src)
		}
		t.Dir = PFRoundToUbuntu
		if j.spec.Dir == PFDownload {
			t.Dir = PFRoundToMac
		}
		out = append(out, t)
	}
	return out
}
