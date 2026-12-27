package projsync

import (
	"context"
	"testing"
	"time"
)

func TestPFTransferLiveRate(t *testing.T) {
	t.Parallel()
	var l pfLiveBytes
	now := time.Now()
	l.begin(8192, now)
	if p := l.snapshot(9193, now); p.Done != 8192 || p.BPS != 0 || p.ETASeconds != -1 {
		t.Fatal(p)
	}
	l.advance(8392, now.Add(time.Second))
	l.advance(8592, now.Add(2*time.Second))
	if p := l.snapshot(9193, now.Add(2*time.Second)); p.BPS != 200 || p.ETASeconds != 4 {
		t.Fatal(p)
	}
	if p := l.snapshot(9193, now.Add(10*time.Second)); p.BPS != 0 || p.ETASeconds != -1 {
		t.Fatal(p)
	}
}

func TestPFTransferLiveResume(t *testing.T) {
	t.Parallel()
	e := newPFTrEnv(t, nil)
	data := pfTrData(13, 3<<20)
	src := e.file("src/sample.bin", data)
	for _, job := range []PFTransferJob{pfTrUp(src, data, 0), pfTrDown(src, data, 0)} {
		job.Unit, job.Path = "260403J1203", "录屏/sample.bin"
		dir := PFRoundToUbuntu
		if job.Dir == PFDownload {
			dir = PFRoundToMac
		}
		ctx, cancel := context.WithCancel(e.ctx)
		e.setProgress(func(p PFTransferProgress) { cancel() })
		_, err := e.m.Transfer(ctx, job)
		cancel()
		if pfTrKind(err) != PFErrCanceled {
			t.Fatal(err)
		}
		var observed int
		e.setProgress(func(p PFTransferProgress) {
			observed++
			live := e.m.ActiveTransfers()
			if len(live) != 1 || live[0].Unit != job.Unit || live[0].Path != job.Path || live[0].Dir != dir ||
				live[0].Done != int64(observed+1)<<20 || live[0].Total != job.Size {
				t.Errorf("活动传输进度与断点不一致 %+v", live)
			}
		})
		res, err := e.m.Transfer(e.ctx, job)
		if err != nil || res.ResumedFrom != 1<<20 || observed != 2 || len(e.m.ActiveTransfers()) != 0 {
			t.Fatalf("续传结果 %+v %v, 回调 %d", res, err, observed)
		}
	}
}
