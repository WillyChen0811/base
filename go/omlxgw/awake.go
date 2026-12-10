package omlxgw

import (
	"context"
	"fmt"
	"log"
	"os/exec"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

// OmlxService 是网关自己登记的服务名：经网关的模型请求（非 GET）算它在用 Studio。
const OmlxService = "omlx"

var holdIDRe = regexp.MustCompile(`^[A-Za-z0-9._:@-]{1,100}$`)

type holdKey struct{ service, id string }

type hold struct {
	expires time.Time
	since   time.Time
	note    string
}

// awakeMgr 统一管 Studio 的「不睡眠」开关：任一登记服务在用就开（command + on），都不用了过一段时间关（command + off）。
type awakeMgr struct {
	logger *log.Logger
	cfgf   func() *AwakeConfig
	unit   time.Duration // 配置里「秒」对应的时长，测试里改小
	tick   time.Duration
	run    func(ctx context.Context, argv []string) (string, error)

	mu         sync.Mutex
	holds      map[holdKey]hold
	inflight   int // 在途的 omlx 请求
	lastAct    time.Time
	lastActive time.Time // 最近一次判定「有服务在用」
	state      string    // unknown / on / off：最近一次成功执行的开关
	lastOK     time.Time // 最近一次开关成功
	lastTry    time.Time
	lastErr    string
	lastOut    string
	closed     bool
	stop, kick chan struct{}
	wg         sync.WaitGroup
}

func newAwakeMgr(cfgf func() *AwakeConfig, logger *log.Logger) *awakeMgr {
	return &awakeMgr{logger: logger, cfgf: cfgf, unit: time.Second, tick: time.Second, run: runCommand,
		holds: map[holdKey]hold{}, state: "unknown", stop: make(chan struct{}), kick: make(chan struct{}, 1)}
}

func runCommand(ctx context.Context, argv []string) (string, error) {
	out, err := exec.CommandContext(ctx, argv[0], argv[1:]...).CombinedOutput()
	s := strings.TrimSpace(string(out))
	if len(s) > 300 {
		s = s[:300]
	}
	if err != nil && ctx.Err() != nil {
		err = fmt.Errorf("超时")
	}
	return s, err
}

func (m *awakeMgr) now() time.Time { return time.Now() }

// begin/end：经网关的 omlx 请求开始、结束。
func (m *awakeMgr) begin() {
	m.mu.Lock()
	m.inflight++
	m.lastAct = m.now()
	m.mu.Unlock()
	m.poke()
}

func (m *awakeMgr) end() {
	m.mu.Lock()
	if m.inflight > 0 {
		m.inflight--
	}
	m.lastAct = m.now()
	m.mu.Unlock()
}

func (m *awakeMgr) poke() {
	select {
	case m.kick <- struct{}{}:
	default:
	}
}

// holdErr 是调用方的错（400）。
type holdErr struct{ msg string }

func (e holdErr) Error() string { return e.msg }

// setHold 登记或续期：service 在 seconds 秒内要用 Studio。返回实际给的秒数。
func (m *awakeMgr) setHold(service, id string, seconds int, note string) (int, error) {
	cfg := m.cfgf()
	if cfg == nil {
		return 0, holdErr{"网关没开不睡眠管理（配置里没有 awake）"}
	}
	if service == OmlxService {
		return 0, holdErr{"omlx 由网关按模型请求自己管，不用登记"}
	}
	if _, ok := cfg.Services[service]; !ok {
		return 0, holdErr{fmt.Sprintf("服务 %q 没在网关登记（配置 awake.services）", service)}
	}
	if !holdIDRe.MatchString(id) {
		return 0, holdErr{"id 只许 [A-Za-z0-9._:@-]，1–100 个字符"}
	}
	if seconds < 1 {
		return 0, holdErr{"seconds 须 >= 1"}
	}
	if seconds > cfg.MaxHoldSeconds {
		seconds = cfg.MaxHoldSeconds
	}
	if len(note) > 200 {
		note = note[:200]
	}
	now := m.now()
	k := holdKey{service, id}
	m.mu.Lock()
	h, ok := m.holds[k]
	if !ok || !h.expires.After(now) {
		h.since = now
		m.logger.Printf("%s 不睡眠登记 %s/%s %ds %s", now.Format("2006-01-02 15:04:05"), service, id, seconds, note)
	}
	h.expires = now.Add(time.Duration(seconds) * m.unit)
	if note != "" {
		h.note = note
	}
	m.holds[k] = h
	m.mu.Unlock()
	m.poke()
	return seconds, nil
}

func (m *awakeMgr) dropHold(service, id string) bool {
	m.mu.Lock()
	k := holdKey{service, id}
	_, ok := m.holds[k]
	delete(m.holds, k)
	m.mu.Unlock()
	if ok {
		m.logger.Printf("%s 不睡眠释放 %s/%s", m.now().Format("2006-01-02 15:04:05"), service, id)
	}
	return ok
}

// usersLocked 清掉过期的登记，返回此刻在用 Studio 的服务（去重、排序）。
func (m *awakeMgr) usersLocked(now time.Time, cfg *AwakeConfig) []string {
	set := map[string]bool{}
	for k, h := range m.holds {
		if !h.expires.After(now) {
			delete(m.holds, k)
			continue
		}
		set[k.service] = true
	}
	if m.inflight > 0 || (!m.lastAct.IsZero() && now.Sub(m.lastAct) < time.Duration(cfg.OmlxIdleSeconds)*m.unit) {
		set[OmlxService] = true
	}
	out := make([]string, 0, len(set))
	for s := range set {
		out = append(out, s)
	}
	sort.Strings(out)
	return out
}

// start 起后台循环。起来时当作刚有人用过：重启后先等 off_delay，给还在用的服务时间重新登记，免得先关再开。
func (m *awakeMgr) start() {
	m.mu.Lock()
	m.lastActive = m.now()
	m.mu.Unlock()
	m.wg.Add(1)
	go func() {
		defer m.wg.Done()
		t := time.NewTicker(m.tick)
		defer t.Stop()
		for {
			select {
			case <-m.stop:
				return
			case <-t.C:
			case <-m.kick:
			}
			m.step()
		}
	}()
}

// step 决定要不要执行开/关，执行（同步，带超时）并记结果。
func (m *awakeMgr) step() {
	cfg := m.cfgf()
	if cfg == nil {
		return
	}
	now := m.now()
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return
	}
	users := m.usersLocked(now, cfg)
	if len(users) > 0 {
		m.lastActive = now
	}
	want := ""
	switch {
	case len(users) > 0 && (m.state != "on" || now.Sub(m.lastOK) >= time.Duration(cfg.RefreshSeconds)*m.unit):
		want = "on" // 开着也定期重发：防 Studio 重启或有人手动关掉
	case len(users) == 0 && m.state != "off" &&
		(m.lastActive.IsZero() || now.Sub(m.lastActive) >= time.Duration(cfg.OffDelaySeconds)*m.unit):
		want = "off"
	}
	if want == "" || (m.lastErr != "" && now.Sub(m.lastTry) < time.Duration(cfg.RetrySeconds)*m.unit) {
		m.mu.Unlock()
		return
	}
	m.lastTry = now
	m.mu.Unlock()

	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(cfg.CommandTimeoutSeconds)*m.unit)
	argv := append(append([]string{}, cfg.Command...), want)
	out, err := m.run(ctx, argv)
	cancel()

	m.mu.Lock()
	defer m.mu.Unlock()
	ts := m.now().Format("2006-01-02 15:04:05")
	m.lastOut = out
	if err != nil {
		m.lastErr = fmt.Sprintf("%s 失败: %v", want, err)
		m.logger.Printf("%s 不睡眠 %s 失败 err=%v 输出=%q", ts, want, err, out)
		return
	}
	if m.state != want {
		m.logger.Printf("%s 不睡眠 %s（在用：%s）输出=%q", ts, want, strings.Join(users, ","), out)
	}
	m.lastErr = ""
	m.state = want
	m.lastOK = m.now()
}

func (m *awakeMgr) close() {
	m.mu.Lock()
	if !m.closed {
		m.closed = true
		close(m.stop)
	}
	m.mu.Unlock()
	m.wg.Wait()
}

func (m *awakeMgr) status() map[string]any {
	cfg := m.cfgf()
	if cfg == nil {
		return nil
	}
	now := m.now()
	m.mu.Lock()
	defer m.mu.Unlock()
	users := m.usersLocked(now, cfg)
	holds := []map[string]any{}
	for k, h := range m.holds {
		holds = append(holds, map[string]any{"service": k.service, "id": k.id, "note": h.note,
			"expires_in_seconds": h.expires.Sub(now).Seconds() / m.unit.Seconds(),
			"held_seconds":       now.Sub(h.since).Seconds() / m.unit.Seconds()})
	}
	sort.Slice(holds, func(i, j int) bool {
		a, b := holds[i], holds[j]
		if a["service"] != b["service"] {
			return a["service"].(string) < b["service"].(string)
		}
		return a["id"].(string) < b["id"].(string)
	})
	var okAgo any
	if !m.lastOK.IsZero() {
		okAgo = now.Sub(m.lastOK).Seconds() / m.unit.Seconds()
	}
	var lastErr any
	if m.lastErr != "" {
		lastErr = m.lastErr
	}
	services := map[string]string{OmlxService: "经网关的模型请求（网关自己登记）"}
	for k, v := range cfg.Services {
		services[k] = v
	}
	return map[string]any{"state": m.state, "in_use": users, "holds": holds, "omlx_inflight": m.inflight,
		"last_ok_ago_seconds": okAgo, "last_error": lastErr, "last_output": m.lastOut, "services": services}
}
