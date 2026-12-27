package projsync

import (
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestPFPausedPersistence(t *testing.T) {
	t.Parallel()
	f := newPFSchedFix(t, pfscOpt{})
	f.addUnit(pfscA, PFUnitSyncing, map[string]string{"a": "new"})
	f.addUnit(pfscB, PFUnitSyncing, map[string]string{"b": "other"})
	if err := f.s.SetPaused(pfscC, true); err == nil {
		t.Fatal("unknown unit")
	}
	if err := f.s.SetPaused(pfscA, true); err != nil {
		t.Fatal(err)
	}
	s, err := NewPFSched(f.s.cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if p := s.PausedUnits(); len(p) != 1 || p[0] != pfscA {
		t.Fatal(p)
	}
	r := s.RunRound(context.Background(), PFSchedRoundOptions{Full: true, UploadUnit: pfscA, Uploads: map[string]int64{"a": 3}})
	if r.unit(pfscA).Why != "paused" {
		t.Fatal(pfscDump(r))
	}
	if _, ok := f.ubRead(pfscA, "a"); ok {
		t.Fatal("paused upload")
	}
	if v, _ := f.ubRead(pfscB, "b"); v != "other" {
		t.Fatal(pfscDump(r))
	}
	if err := s.SetPaused(pfscA, false); err != nil {
		t.Fatal(err)
	}
	s.RunRound(context.Background(), PFSchedRoundOptions{})
	if v, _ := f.ubRead(pfscA, "a"); v != "new" {
		t.Fatal("did not resume")
	}
}

// 不加 t.Parallel：整轮同步受 10 秒超时约束，机器被占满时会误报。
func TestPFPauseActive(t *testing.T) {
	f := newPFSchedFix(t, pfscOpt{})
	data := strings.Repeat("x", 14<<20)
	f.addUnit(pfscA, PFUnitSyncing, map[string]string{"a": data})
	f.addUnit(pfscB, PFUnitSyncing, map[string]string{"b": "other"})
	f.tr.SetLimit(PFUpload, 8<<20)
	part := f.tr.PartPath(PFUpload, fmt.Sprintf("%x", sha256.Sum256([]byte(data))))
	done := make(chan *PFSchedReport, 1)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	go func() { done <- f.s.RunRound(ctx, PFSchedRoundOptions{}) }()
	for {
		if info, err := os.Stat(part); err == nil && info.Size() > 8<<20 {
			break
		}
		select {
		case r := <-done:
			t.Fatal(pfscDump(r))
		case <-time.After(5 * time.Millisecond):
		}
	}
	if err := f.s.SetPaused(pfscA, true); err != nil {
		t.Fatal(err)
	}
	r := <-done
	if v, _ := f.ubRead(pfscB, "b"); v != "other" {
		t.Fatal(pfscDump(r))
	}
	if _, ok := f.ubRead(pfscA, "a"); ok {
		t.Fatal("uploaded despite pause")
	}
	if info, err := os.Stat(part); err != nil || info.Size() < 8<<20 {
		t.Fatal("lost part")
	}
	p := f.fr.Paths(ctx, []string{filepath.Join(f.macRoot(pfscA), "a")}, time.Second)
	if !strings.Contains(p.Note, "暂停") {
		t.Fatal(p.Note)
	}
	if err := f.s.SetPaused(pfscA, false); err != nil {
		t.Fatal(err)
	}
	f.tr.SetLimit(PFUpload, 0)
	r = f.round(PFSchedRoundOptions{})
	if v, _ := f.ubRead(pfscA, "a"); v != data {
		t.Fatal(pfscDump(r))
	}
	if r.Totals.BytesUp > 6<<20 {
		t.Fatalf("expected partial transfer, got %d", r.Totals.BytesUp)
	}
}

func TestPFStopResumeStopSameProcess(t *testing.T) {
	t.Parallel()
	f := newPFSchedFix(t, pfscOpt{})
	f.addUnit(pfscA, PFUnitSyncing, map[string]string{"a": "A"})
	f.round(PFSchedRoundOptions{})
	f.round(PFSchedRoundOptions{})
	for _, state := range []PFUnitState{PFUnitStopped, PFUnitSyncing, PFUnitStopped} {
		f.recs[0].State = state
		f.saveUnits()
		rep := f.round(PFSchedRoundOptions{})
		st, err := PFRemoteReadStatus(f.ub.meta, pfscA)
		if err != nil || st.Stopped != (state == PFUnitStopped) {
			t.Fatalf("expected %s, status=%+v err=%v %s", state, st, err, pfscDump(rep))
		}
	}
}
