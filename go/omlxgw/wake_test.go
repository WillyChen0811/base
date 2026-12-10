package omlxgw

import (
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// sleepyStudio 模拟睡着的 Studio：上游地址一开始连不上，门口监听被连一下后才起上游。
type sleepyStudio struct {
	upAddr  string
	knocks  atomic.Int32
	knockLn net.Listener
	srv     *http.Server
	delay   time.Duration
}

func newSleepyStudio(t *testing.T, delay time.Duration) *sleepyStudio {
	s := &sleepyStudio{delay: delay}
	l, _ := net.Listen("tcp", "127.0.0.1:0")
	s.upAddr = l.Addr().String()
	l.Close() // 先关：连不上
	s.knockLn, _ = net.Listen("tcp", "127.0.0.1:0")
	go func() {
		for {
			c, err := s.knockLn.Accept()
			if err != nil {
				return
			}
			c.Close()
			if s.knocks.Add(1) == 1 && delay >= 0 {
				go func() {
					time.Sleep(s.delay)
					ln, err := net.Listen("tcp", s.upAddr)
					if err != nil {
						return
					}
					s.srv = &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.URL.Path == "/v1/models" {
							w.WriteHeader(401)
							return
						}
						io.WriteString(w, "hello")
					})}
					go s.srv.Serve(ln)
				}()
			}
		}
	}()
	t.Cleanup(func() {
		s.knockLn.Close()
		if s.srv != nil {
			s.srv.Close()
		}
	})
	return s
}

func (s *sleepyStudio) knockPort() int { return s.knockLn.Addr().(*net.TCPAddr).Port }

func newWakeGW(t *testing.T, s *sleepyStudio, maxWait int) (*Gateway, *httptest.Server) {
	cfg := &Config{Listen: "127.0.0.1:1", Upstream: "http://" + s.upAddr, DefaultPriority: 5,
		DefaultModel: ModelRule{MaxConcurrent: 8}, MaxTotal: 16,
		Wake: &WakeConfig{Host: "127.0.0.1", KnockPorts: []int{s.knockPort()}, MaxWaitSeconds: maxWait}}
	var logs strings.Builder
	g, err := New(cfg, "", &logs)
	if err != nil {
		t.Fatal(err)
	}
	g.waker.unit = time.Millisecond
	g.waker.poll = 20 * time.Millisecond
	g.waker.probeTimeout = 200 * time.Millisecond
	ts := httptest.NewServer(g.Handler())
	t.Cleanup(ts.Close)
	t.Cleanup(g.Close)
	return g, ts
}

func post(ts *httptest.Server) (int, string) {
	resp, err := http.Post(ts.URL+"/v1/messages", "application/json", strings.NewReader(`{"model":"m"}`))
	if err != nil {
		return 0, err.Error()
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(b)
}

func TestWakeConcurrentSingleKnock(t *testing.T) {
	s := newSleepyStudio(t, 150*time.Millisecond)
	g, ts := newWakeGW(t, s, 5000)
	var wg sync.WaitGroup
	for i := 0; i < 5; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if code, body := post(ts); code != 200 || body != "hello" {
				t.Errorf("code=%d body=%s", code, body)
			}
		}()
	}
	wg.Wait()
	if n := s.knocks.Load(); n != 1 {
		t.Fatalf("敲门次数 %d，期望 1", n)
	}
	if g.waker.status()["last_wake_seconds"] == nil {
		t.Fatal("last_wake_seconds 应有值")
	}
	// 刚成功过，不再探测/敲门
	if code, _ := post(ts); code != 200 || s.knocks.Load() != 1 {
		t.Fatal("醒后不应再敲门")
	}
}

func TestWakeTimeout503(t *testing.T) {
	s := newSleepyStudio(t, -1) // 永远叫不醒
	_, ts := newWakeGW(t, s, 200)
	code, body := post(ts)
	var m map[string]string
	json.Unmarshal([]byte(body), &m)
	if code != 503 || !strings.HasPrefix(m["error"], "Studio 没叫醒") {
		t.Fatalf("code=%d body=%s", code, body)
	}
	if s.knocks.Load() != 1 {
		t.Fatalf("knocks=%d", s.knocks.Load())
	}
}

func TestWakeOnDialErrorRetry(t *testing.T) {
	s := newSleepyStudio(t, 50*time.Millisecond)
	g, ts := newWakeGW(t, s, 5000)
	g.waker.markOK() // 缓存显示「刚醒着」，转发时才发现连不上
	if code, body := post(ts); code != 200 || body != "hello" {
		t.Fatalf("code=%d body=%s", code, body)
	}
	if s.knocks.Load() != 1 {
		t.Fatalf("knocks=%d", s.knocks.Load())
	}
}

func TestConfigWakeValidate(t *testing.T) {
	for _, js := range []string{
		`{"listen":"127.0.0.1:1","upstream":"http://x:1","wake":{"host":""}}`,
		`{"listen":"127.0.0.1:1","upstream":"http://x:1","wake":{"host":"h","knock_ports":[0]}}`,
		`{"listen":"127.0.0.1:1","upstream":"http://x:1","awake":{"command":[]}}`,
		`{"listen":"127.0.0.1:1","upstream":"http://x:1","awake":{"command":["a"],"services":{"omlx":"x"}}}`,
		`{"listen":"127.0.0.1:1","upstream":"http://x:1","auth":{"listen":["0.0.0.0:2"],"keys_file":"rel"}}`,
		`{"listen":"127.0.0.1:1","upstream":"http://x:1","auth":{"listen":[],"keys_file":"/k"}}`,
		`{"listen":"127.0.0.1:1","upstream":"http://x:1","keepawake":{"command":["a"]}}`,
	} {
		if _, err := ParseConfig([]byte(js)); err == nil {
			t.Fatalf("应拒绝: %s", js)
		}
	}
	c, err := ParseConfig([]byte(`{"listen":"127.0.0.1:1","upstream":"http://x:1","wake":{"host":"h"},"awake":{"command":["a"]}}`))
	if err != nil || c.Wake.MaxWaitSeconds != 120 || c.Awake.RefreshSeconds != 300 || c.Awake.OffDelaySeconds != 120 ||
		c.Awake.OmlxIdleSeconds != 600 || c.Awake.MaxHoldSeconds != 3600 || c.Awake.RetrySeconds != 30 || c.Awake.CommandTimeoutSeconds != 30 {
		t.Fatalf("%v %+v", err, c)
	}
}
