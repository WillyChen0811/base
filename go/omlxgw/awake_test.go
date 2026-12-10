package omlxgw

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// switchRec 记录不睡眠开关命令（只记最后一个参数 on/off），可设成失败。
type switchRec struct {
	mu   sync.Mutex
	got  []string
	fail int // 接下来失败几次
}

func (s *switchRec) run(_ context.Context, argv []string) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.got = append(s.got, argv[len(argv)-1])
	if s.fail > 0 {
		s.fail--
		return "boom", errors.New("exit 1")
	}
	return "SleepDisabled " + map[string]string{"on": "1", "off": "0"}[argv[len(argv)-1]], nil
}

func (s *switchRec) calls() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string{}, s.got...)
}

func (s *switchRec) last() string {
	c := s.calls()
	if len(c) == 0 {
		return ""
	}
	return c[len(c)-1]
}

func waitFor(t *testing.T, what string, d time.Duration, f func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if f() {
			return
		}
		time.Sleep(3 * time.Millisecond)
	}
	t.Fatalf("等不到：%s", what)
}

// newAwakeGW：秒按毫秒算。omlx 空闲 100、关前等 100、重发 1000、失败重试 60、登记最长 500。
func newAwakeGW(t *testing.T, mod func(*AwakeConfig)) (*Gateway, *httptest.Server, *switchRec, *fakeUp) {
	up := newFakeUp(t)
	ac := &AwakeConfig{Command: []string{"studio-switch"}, Services: map[string]string{"testhost": "Studio 测试"},
		OmlxIdleSeconds: 100, OffDelaySeconds: 100, RefreshSeconds: 1000, RetrySeconds: 60, MaxHoldSeconds: 500,
		CommandTimeoutSeconds: 1000}
	if mod != nil {
		mod(ac)
	}
	cfg := &Config{Listen: "127.0.0.1:1", Upstream: up.srv.URL, DefaultPriority: 5,
		DefaultModel: ModelRule{MaxConcurrent: 8}, MaxTotal: 16, Awake: ac}
	g, err := New(cfg, "", io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	rec := &switchRec{}
	g.awake.run = rec.run
	g.awake.unit = time.Millisecond
	g.awake.tick = 2 * time.Millisecond
	g.awake.start()
	t.Cleanup(g.Close)
	ts := httptest.NewServer(g.Handler())
	t.Cleanup(ts.Close)
	return g, ts, rec, up
}

func doJSON(t *testing.T, method, url, body string, hdr map[string]string) (int, map[string]any) {
	t.Helper()
	req, _ := http.NewRequest(method, url, strings.NewReader(body))
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var m map[string]any
	json.NewDecoder(resp.Body).Decode(&m)
	return resp.StatusCode, m
}

// 起来后没人用：等满 off_delay 关一次（清掉上次可能留下的开），之后不再重复关。
func TestAwakeStartupOffOnce(t *testing.T) {
	_, _, rec, _ := newAwakeGW(t, nil)
	time.Sleep(50 * time.Millisecond)
	if len(rec.calls()) != 0 {
		t.Fatalf("没满 off_delay 就动了: %v", rec.calls())
	}
	waitFor(t, "起来后关一次", time.Second, func() bool { return rec.last() == "off" })
	time.Sleep(150 * time.Millisecond)
	if c := rec.calls(); len(c) != 1 {
		t.Fatalf("关了不止一次: %v", c)
	}
}

// 模型请求：开始就开；在途期间不关；结束空闲满 omlx_idle + off_delay 才关。GET 不算在用。
func TestAwakeOmlxRequest(t *testing.T) {
	g, ts, rec, up := newAwakeGW(t, nil)
	waitFor(t, "起来后关", time.Second, func() bool { return rec.last() == "off" })
	if code, _ := doJSON(t, "GET", ts.URL+"/v1/models", "", nil); code != 200 {
		t.Fatal(code)
	}
	time.Sleep(30 * time.Millisecond)
	if rec.last() != "off" {
		t.Fatal("GET /v1/models 不该算在用 Studio")
	}
	done := send(context.Background(), ts, "m", "", "a")
	expectStart(t, up, "a")
	waitFor(t, "请求开始就开", time.Second, func() bool { return rec.last() == "on" })
	time.Sleep(300 * time.Millisecond) // 远超 omlx_idle：在途就一直开着
	if rec.last() != "on" {
		t.Fatalf("在途期间被关了: %v", rec.calls())
	}
	st := g.awake.status()
	if st["state"] != "on" || st["omlx_inflight"] != 1 || len(st["in_use"].([]string)) != 1 {
		t.Fatalf("status=%v", st)
	}
	up.release("a")
	<-done
	t0 := time.Now()
	waitFor(t, "空闲后关", time.Second, func() bool { return rec.last() == "off" })
	if el := time.Since(t0); el < 180*time.Millisecond {
		t.Fatalf("关得太早：%v", el)
	}
}

// 不带模型的非 GET 请求（如 multipart 转写）也算在用。
func TestAwakeNoModelPost(t *testing.T) {
	_, ts, rec, up := newAwakeGW(t, nil)
	up.release("x")
	req, _ := http.NewRequest("POST", ts.URL+"/v1/audio/transcriptions", strings.NewReader("--b--"))
	req.Header.Set("Content-Type", "multipart/form-data; boundary=b")
	req.Header.Set("X-Test", "x")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	waitFor(t, "转写请求开", time.Second, func() bool { return rec.last() == "on" })
}

// 登记：没登记的服务、omlx、坏 id 回 400；登记后开；释放后满 off_delay 关；过期也算释放；秒数封顶。
func TestAwakeHold(t *testing.T) {
	g, ts, rec, _ := newAwakeGW(t, nil)
	waitFor(t, "起来后关", time.Second, func() bool { return rec.last() == "off" })
	for _, body := range []string{
		`{"service":"nope","id":"a","seconds":10}`,
		`{"service":"omlx","id":"a","seconds":10}`,
		`{"service":"testhost","id":"a b","seconds":10}`,
		`{"service":"testhost","id":"a","seconds":0}`,
		`not json`,
	} {
		if code, m := doJSON(t, "POST", ts.URL+"/gw/awake/hold", body, nil); code != 400 {
			t.Fatalf("%s 应 400，得 %d %v", body, code, m)
		}
	}
	code, m := doJSON(t, "POST", ts.URL+"/gw/awake/hold", `{"service":"testhost","id":"r1","seconds":99999,"note":"从 65.9 跑测试"}`, nil)
	if code != 200 || m["seconds"] != float64(500) {
		t.Fatalf("%d %v", code, m)
	}
	waitFor(t, "登记后开", time.Second, func() bool { return rec.last() == "on" })
	code, st := doJSON(t, "GET", ts.URL+"/gw/awake", "", nil)
	holds := st["holds"].([]any)
	if code != 200 || st["state"] != "on" || len(holds) != 1 || holds[0].(map[string]any)["note"] != "从 65.9 跑测试" {
		t.Fatalf("%d %v", code, st)
	}
	if _, ok := st["services"].(map[string]any)["omlx"]; !ok {
		t.Fatalf("services 里应有 omlx：%v", st["services"])
	}
	if code, m := doJSON(t, "DELETE", ts.URL+"/gw/awake/hold?service=testhost&id=r1", "", nil); code != 200 || m["removed"] != true {
		t.Fatalf("%d %v", code, m)
	}
	t0 := time.Now()
	waitFor(t, "释放后关", time.Second, func() bool { return rec.last() == "off" })
	if el := time.Since(t0); el < 80*time.Millisecond {
		t.Fatalf("释放后关得太早：%v", el)
	}
	// 过期：登记 50ms，不续期
	g.awake.setHold("testhost", "r2", 50, "")
	waitFor(t, "再登记开", time.Second, func() bool { return rec.last() == "on" })
	waitFor(t, "过期后关", time.Second, func() bool { return rec.last() == "off" })
	if len(g.awake.status()["holds"].([]map[string]any)) != 0 {
		t.Fatal("过期登记没清")
	}
}

// 开着期间每 refresh 重发 on；失败隔 retry 再试。
func TestAwakeRefreshAndRetry(t *testing.T) {
	g, _, rec, _ := newAwakeGW(t, func(a *AwakeConfig) { a.RefreshSeconds = 60 })
	rec.mu.Lock()
	rec.fail = 2
	rec.mu.Unlock()
	g.awake.setHold("testhost", "r", 500, "")
	waitFor(t, "失败后重试成功", time.Second, func() bool { return g.awake.status()["state"] == "on" })
	c := rec.calls()
	if len(c) != 3 || c[0] != "on" || c[2] != "on" {
		t.Fatalf("calls=%v", c)
	}
	if g.awake.status()["last_error"] != nil {
		t.Fatal("成功后 last_error 应清空")
	}
	time.Sleep(200 * time.Millisecond)
	if n := len(rec.calls()); n < 5 || n > 8 {
		t.Fatalf("开着期间 200ms 内按 60ms 重发，共 %d 次", n)
	}
}

func writeKeys(t *testing.T, content string) string {
	p := filepath.Join(t.TempDir(), "keys")
	os.WriteFile(p, []byte(content), 0o600)
	return p
}

// 带钥匙的入口：没带、带错 401；Bearer 或 x-api-key 对了放行并原样转发；改配置 403；钥匙文件读不了 503。
func TestKeyedHandler(t *testing.T) {
	g, _, rec, up := newAwakeGW(t, nil)
	g.auth = &AuthConfig{Listen: []string{"127.0.0.1:2"}, KeysFile: writeKeys(t, "#c\n\nk-good\nk-other\n")}
	kts := httptest.NewServer(g.KeyedHandler())
	defer kts.Close()
	for _, h := range []map[string]string{nil, {"Authorization": "Bearer k-bad"}, {"Authorization": "k-good"}, {"X-Api-Key": "#c"}} {
		if code, _ := doJSON(t, "GET", kts.URL+"/gw/status", "", h); code != 401 {
			t.Fatalf("%v 应 401，得 %d", h, code)
		}
	}
	if code, _ := doJSON(t, "GET", kts.URL+"/gw/awake", "", map[string]string{"X-Api-Key": "k-other"}); code != 200 {
		t.Fatal(code)
	}
	if code, _ := doJSON(t, "PUT", kts.URL+"/gw/config", "{}", map[string]string{"Authorization": "Bearer k-good"}); code != 403 {
		t.Fatal("网络入口不许改配置", code)
	}
	if code, _ := doJSON(t, "POST", kts.URL+"/gw/awake/hold", `{"service":"testhost","id":"n","seconds":100}`,
		map[string]string{"Authorization": "Bearer k-good"}); code != 200 {
		t.Fatal(code)
	}
	waitFor(t, "网络入口登记后开", time.Second, func() bool { return rec.last() == "on" })
	up.release("k")
	if code, _ := doJSON(t, "POST", kts.URL+"/v1/messages", `{"model":"m"}`,
		map[string]string{"Authorization": "Bearer k-good", "X-Test": "k"}); code != 200 {
		t.Fatal(code)
	}
	if got := <-up.auth; got != "Bearer k-good" {
		t.Fatalf("钥匙没原样转给上游：%q", got)
	}
	g.auth = &AuthConfig{Listen: []string{"127.0.0.1:2"}, KeysFile: filepath.Join(t.TempDir(), "missing")}
	if code, _ := doJSON(t, "GET", kts.URL+"/gw/status", "", map[string]string{"Authorization": "Bearer k-good"}); code != 503 {
		t.Fatal(code)
	}
}

func freeAddr(t *testing.T) string {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().String()
}

// Run 同时开回环入口（不验钥匙）和 auth.listen 入口（验钥匙）；PUT 改 auth 回 400。
func TestRunAuthListen(t *testing.T) {
	up := newFakeUp(t)
	loop, keyed := freeAddr(t), freeAddr(t)
	keys := writeKeys(t, "sekret\n")
	cfg := map[string]any{"listen": loop, "upstream": up.srv.URL,
		"auth":  map[string]any{"listen": []string{keyed}, "keys_file": keys},
		"awake": map[string]any{"command": []string{"true"}, "services": map[string]string{"testhost": "t"}}}
	b, _ := json.Marshal(cfg)
	path := filepath.Join(t.TempDir(), "gw.json")
	os.WriteFile(path, b, 0o644)
	ctx, cancel := context.WithCancel(context.Background())
	errc := make(chan error, 1)
	go func() { errc <- Run(ctx, path, io.Discard) }()
	waitFor(t, "起来", 2*time.Second, func() bool {
		c, err := net.Dial("tcp", keyed)
		if err == nil {
			c.Close()
		}
		return err == nil
	})
	if code, _ := doJSON(t, "GET", "http://"+loop+"/gw/awake", "", nil); code != 200 {
		t.Fatal("回环不用钥匙", code)
	}
	if code, _ := doJSON(t, "GET", "http://"+keyed+"/gw/awake", "", nil); code != 401 {
		t.Fatal("网络入口要钥匙", code)
	}
	if code, _ := doJSON(t, "GET", "http://"+keyed+"/gw/awake", "", map[string]string{"Authorization": "Bearer sekret"}); code != 200 {
		t.Fatal(code)
	}
	cfg["auth"] = map[string]any{"listen": []string{keyed, freeAddr(t)}, "keys_file": keys}
	b, _ = json.Marshal(cfg)
	if code, m := doJSON(t, "PUT", "http://"+loop+"/gw/config", string(b), nil); code != 400 {
		t.Fatal("auth 不许热改", code, m)
	}
	cancel()
	select {
	case err := <-errc:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Run 没退出")
	}
}

// 带钥匙的地址起来时被占（如 wg 网卡还没起）：回环入口照常服务，之后重试监听上。
func TestKeyedListenRetry(t *testing.T) {
	old := keyedRetry
	keyedRetry = 20 * time.Millisecond
	defer func() { keyedRetry = old }()
	up := newFakeUp(t)
	loop := freeAddr(t)
	busy, _ := net.Listen("tcp", "127.0.0.1:0")
	keyed := busy.Addr().String()
	cfg := map[string]any{"listen": loop, "upstream": up.srv.URL,
		"auth": map[string]any{"listen": []string{keyed}, "keys_file": writeKeys(t, "k\n")}}
	b, _ := json.Marshal(cfg)
	path := filepath.Join(t.TempDir(), "gw.json")
	os.WriteFile(path, b, 0o644)
	ctx, cancel := context.WithCancel(context.Background())
	errc := make(chan error, 1)
	go func() { errc <- Run(ctx, path, io.Discard) }()
	waitFor(t, "回环入口照常", 2*time.Second, func() bool {
		resp, err := http.Get("http://" + loop + "/gw/status")
		if err == nil {
			resp.Body.Close()
		}
		return err == nil
	})
	busy.Close()
	waitFor(t, "带钥匙入口重试后监听上", 2*time.Second, func() bool {
		req, _ := http.NewRequest("GET", "http://"+keyed+"/gw/status", nil)
		req.Header.Set("Authorization", "Bearer k")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			return false
		}
		resp.Body.Close()
		return resp.StatusCode == 200
	})
	cancel()
	select {
	case err := <-errc:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Run 没退出")
	}
}
