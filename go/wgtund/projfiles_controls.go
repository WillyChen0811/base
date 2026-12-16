package wgtund

import (
	"fmt"
	"maps"
	"net/http"
	"slices"
	"strings"
	"time"

	"github.com/WillyChen0811/base/go/projsync"
)

// 重试请求只在本进程、本项目、本次同步配置内生效；换目录或主机清空。
// 自动重连只保留原来点名的路径和字节数，暂停、停止、新的手动操作均结束旧授权。
type pfRetry struct {
	due      time.Time
	attempts int
	uploads  map[string]int64
}

func (s *projfilesSvc) enqueueLocked(code string, r pfRetry) {
	if s.retries == nil {
		s.retries = make(map[string]pfRetry)
	}
	s.retries[code] = r
	if delay := r.due.Sub(s.now()); delay > 0 {
		time.AfterFunc(delay, func() {
			s.mu.Lock()
			defer s.mu.Unlock()
			s.wakeRetryLocked()
		})
	} else {
		s.wakeRetryLocked()
	}
}

func (s *projfilesSvc) wakeRetryLocked() {
	if s.running || len(s.retries) == 0 || s.effNetLocked() == projsync.PFRemoteNetOffline {
		return
	}
	for _, r := range s.retries {
		if !s.now().Before(r.due) {
			s.kick()
			return
		}
	}
}

// 占住轮次、完成设置切换后再取出。指定单元强制核对，即便本地指纹未变。
func (s *projfilesSvc) takeRetry(opt *projsync.PFSchedRoundOptions) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	if opt.UploadUnit != "" {
		delete(s.retries, opt.UploadUnit)
		return 0
	}
	for code, r := range s.retries {
		if s.now().Before(r.due) {
			continue
		}
		delete(s.retries, code)
		if code == "" {
			return r.attempts
		}
		opt.Only = []string{code}
		opt.Full = false
		opt.UploadUnit, opt.Uploads = code, r.uploads
		if len(r.uploads) > 0 {
			s.activeUploadUnit, s.activeUploads = code, r.uploads
		}
		return r.attempts
	}
	return 0
}

func (s *projfilesSvc) handleDisconnect(rep *projsync.PFSchedReport, opt projsync.PFSchedRoundOptions, attempts int) {
	failed := map[string]bool{}
	unreachable := rep.Outcome == projsync.PFSchedUnreachable || rep.Outcome == projsync.PFSchedOffline
	if unreachable { // 无单元时用空键重试整轮 Poll。
		failed[opt.UploadUnit] = true
	}
	for _, u := range rep.Units {
		if u.Result != nil && (u.Result.Uncertain || u.Result.Outcome == projsync.PFRoundUncertain) {
			failed[u.Code] = true
		}
	}
	if !unreachable && len(failed) == 0 {
		if rep.Outcome == projsync.PFSchedDone {
			s.mu.Lock()
			delete(s.retries, "")
			for _, u := range rep.Units {
				if r, ok := s.retries[u.Code]; ok && r.attempts > 0 && u.Result.Aligned() {
					delete(s.retries, u.Code)
				}
			}
			s.mu.Unlock()
		}
		return
	}
	// SFTP 子通道可先于 SSH 连接失效，不能只靠 Alive()。
	s.detachSFTP()
	sched := s.getSched()
	s.mu.Lock()
	defer s.mu.Unlock()
	if !unreachable {
		delete(s.retries, "")
	}
	for code := range failed {
		if _, ok := s.retries[code]; ok || sched == nil || (code != "" && sched.IsPaused(code)) {
			continue
		}
		r := pfRetry{}
		if code == opt.UploadUnit {
			r.attempts = attempts
			r.uploads = maps.Clone(opt.Uploads)
		}
		delays := [...]time.Duration{5 * time.Second, 20 * time.Second, time.Minute}
		if r.attempts >= len(delays) {
			continue
		}
		r.due = s.now().Add(delays[r.attempts])
		r.attempts++
		s.enqueueLocked(code, r)
	}
}

func (h *projfilesAPI) control(w http.ResponseWriter, r *http.Request, op string) {
	if !needMethod(w, r, http.MethodPost) {
		return
	}
	var b struct {
		Code string `json:"code"`
	}
	if !decodeBody(w, r, &b) {
		return
	}
	if !projfilesCodeRe.MatchString(b.Code) {
		errJSON(w, 400, "项目编号不合法")
		return
	}
	if why := h.dirSwitchWhy(); why != "" {
		busyJSON(w, why)
		return
	}
	if err := h.ensureBuilt(); err != nil {
		errJSON(w, 503, err.Error())
		return
	}
	s := h.svc
	s.buildMu.Lock()
	defer s.buildMu.Unlock()
	sched := s.getSched()
	if sched == nil {
		errJSON(w, 503, "同步服务尚未启动")
		return
	}
	units, err := projsync.PFUnitMoveLoadUnits(s.prep.metaDir)
	if err != nil {
		errJSON(w, 500, err.Error())
		return
	}
	if u, ok := projsync.PFFindUnit(units, b.Code); !ok || u.State != projsync.PFUnitSyncing {
		errJSON(w, 409, fmt.Sprintf("项目 %s 未在同步中，请先开始同步", b.Code))
		return
	}
	if op == "retry" {
		if sched.IsPaused(b.Code) {
			errJSON(w, 409, "请先继续同步")
			return
		}
	} else if err := sched.SetPaused(b.Code, op == "pause"); err != nil {
		errJSON(w, 500, err.Error())
		return
	}
	s.mu.Lock()
	if op == "pause" {
		delete(s.retries, b.Code)
	} else {
		next := s.retries[b.Code]
		next.due = s.now()
		s.enqueueLocked(b.Code, next)
	}
	s.mu.Unlock()
	writeJSON(w, map[string]bool{"ok": true})
}

// 已经重新连上时不再把旧故障显示成当前错误。
func (s *projfilesSvc) setSFTPNotice(err error) {
	const prefix = "开 SFTP 会话失败（要传文件时会失败）："
	s.mu.Lock()
	defer s.mu.Unlock()
	s.notices = slices.DeleteFunc(slices.Clone(s.notices), func(v string) bool { return strings.HasPrefix(v, prefix) })
	if err != nil {
		s.notices = append(s.notices, prefix+err.Error())
	}
}

// 单项重试不能让其他项目上一轮的暂缓文件、冲突等操作入口消失。
// 保持本轮的时间和汇总，不改原报告（可能正由另一个请求读取）。
func pfStatusRound(prev, cur *projsync.PFSchedReport, opt projsync.PFSchedRoundOptions) *projsync.PFSchedReport {
	if prev == nil || (len(opt.Only) == 0 && cur.Outcome == projsync.PFSchedDone) {
		return cur
	}
	seen := map[string]bool{}
	for _, u := range cur.Units {
		seen[u.Rel] = true
	}
	out := *cur
	out.Units = slices.Clone(cur.Units)
	for _, u := range prev.Units {
		if !seen[u.Rel] && (u.Action == projsync.PFSchedActRan || u.Action == projsync.PFSchedActSkipped || u.Action == projsync.PFSchedActCreated) {
			out.Units = append(out.Units, u)
		}
	}
	return &out
}
