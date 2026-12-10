package omlxgw

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"strconv"
	"sync"
	"time"
)

// waker 负责探测上游是否醒着、敲门唤醒，同一时刻只有一次唤醒在进行。
type waker struct {
	logger   *log.Logger
	upstream string
	unit     time.Duration // 配置里「秒」对应的时长，测试里改小

	probeTimeout time.Duration
	knockTimeout time.Duration
	poll         time.Duration
	fresh        time.Duration

	mu       sync.Mutex
	lastOK   time.Time
	cur      *wakeCall
	lastWake *time.Duration
}

type wakeCall struct {
	done chan struct{}
	err  error
}

func newWaker(upstream string, logger *log.Logger) *waker {
	return &waker{logger: logger, upstream: upstream, unit: time.Second,
		probeTimeout: 3 * time.Second, knockTimeout: 5 * time.Second, poll: 3 * time.Second, fresh: 30 * time.Second}
}

func (w *waker) markOK() {
	w.mu.Lock()
	w.lastOK = time.Now()
	w.mu.Unlock()
}

// probe 探上游：任何 HTTP 响应都算醒。
func (w *waker) probe(ctx context.Context) bool {
	pc, cancel := context.WithTimeout(ctx, w.probeTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(pc, http.MethodGet, w.upstream+"/v1/models", nil)
	if err != nil {
		return false
	}
	resp, err := (&http.Client{Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}).Do(req)
	if err != nil {
		return false
	}
	resp.Body.Close()
	w.markOK()
	return true
}

func (w *waker) knock(cfg *WakeConfig) {
	for _, p := range cfg.KnockPorts {
		c, err := net.DialTimeout("tcp", net.JoinHostPort(cfg.Host, strconv.Itoa(p)), w.knockTimeout)
		if err == nil {
			c.Close()
		}
	}
}

// ensure 保证上游醒着。force 为真时忽略「最近成功」的缓存。
func (w *waker) ensure(ctx context.Context, cfg *WakeConfig, force bool) error {
	w.mu.Lock()
	if !force && w.cur == nil && time.Since(w.lastOK) < w.fresh && !w.lastOK.IsZero() {
		w.mu.Unlock()
		return nil
	}
	c := w.cur
	if c == nil {
		c = &wakeCall{done: make(chan struct{})}
		w.cur = c
		go w.run(c, cfg)
	}
	w.mu.Unlock()
	select {
	case <-c.done:
		return c.err
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (w *waker) run(c *wakeCall, cfg *WakeConfig) {
	maxWait := time.Duration(cfg.MaxWaitSeconds) * w.unit
	ctx, cancel := context.WithTimeout(context.Background(), maxWait)
	defer cancel()
	t0 := time.Now()
	defer func() {
		w.mu.Lock()
		w.cur = nil
		w.mu.Unlock()
		close(c.done)
	}()
	if w.probe(ctx) {
		return
	}
	w.logger.Printf("%s 唤醒开始 host=%s ports=%v", time.Now().Format("2006-01-02 15:04:05"), cfg.Host, cfg.KnockPorts)
	w.knock(cfg)
	for {
		select {
		case <-ctx.Done():
			c.err = fmt.Errorf("Studio 没叫醒（等了 %d 秒）", cfg.MaxWaitSeconds)
			w.logger.Printf("%s 唤醒超时 等了 %.1fs", time.Now().Format("2006-01-02 15:04:05"), time.Since(t0).Seconds())
			return
		case <-time.After(w.poll):
		}
		if w.probe(ctx) {
			d := time.Since(t0)
			w.mu.Lock()
			w.lastWake = &d
			w.mu.Unlock()
			w.logger.Printf("%s 唤醒成功 耗时 %.1fs", time.Now().Format("2006-01-02 15:04:05"), d.Seconds())
			return
		}
	}
}

func (w *waker) status() map[string]any {
	w.mu.Lock()
	defer w.mu.Unlock()
	var checked, last any
	if !w.lastOK.IsZero() {
		checked = time.Since(w.lastOK).Seconds()
	}
	if w.lastWake != nil {
		last = w.lastWake.Seconds()
	}
	return map[string]any{"awake_checked_ago_seconds": checked, "waking": w.cur != nil, "last_wake_seconds": last}
}

type wakeCtxKey struct{}

// wakeTransport 记录上游成功响应；对要唤醒的请求，dial 失败时唤醒后重试一次。
type wakeTransport struct {
	base http.RoundTripper
	g    *Gateway
}

func (t *wakeTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	resp, err := t.base.RoundTrip(req)
	if err == nil {
		t.g.waker.markOK()
		return resp, nil
	}
	var oe *net.OpError
	cfg := t.g.sched.config().Wake
	if cfg == nil || req.Context().Value(wakeCtxKey{}) == nil || !errors.As(err, &oe) || oe.Op != "dial" {
		return nil, err
	}
	if werr := t.g.waker.ensure(req.Context(), cfg, true); werr != nil {
		return nil, werr
	}
	if req.GetBody != nil {
		b, gerr := req.GetBody()
		if gerr != nil {
			return nil, err
		}
		req = req.Clone(req.Context())
		req.Body = b
	}
	resp, err = t.base.RoundTrip(req)
	if err == nil {
		t.g.waker.markOK()
	}
	return resp, err
}
