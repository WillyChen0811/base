package omlxgw

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"slices"
	"strings"
)

func sameAuth(a, b *AuthConfig) bool {
	if a == nil || b == nil {
		return a == b
	}
	return a.KeysFile == b.KeysFile && slices.Equal(a.Listen, b.Listen)
}

// requestKey 取请求带的钥匙：Authorization: Bearer <k>，没有再看 x-api-key。
func requestKey(r *http.Request) string {
	if v := r.Header.Get("Authorization"); v != "" {
		if k, ok := strings.CutPrefix(v, "Bearer "); ok {
			return strings.TrimSpace(k)
		}
	}
	return strings.TrimSpace(r.Header.Get("X-Api-Key"))
}

// keyOK 每次现读钥匙文件（文件很小；换钥匙不用重启网关）。
func keyOK(path, got string) (bool, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return false, err
	}
	ok := false
	for _, line := range strings.Split(string(b), "\n") {
		k := strings.TrimSpace(line)
		if k == "" || strings.HasPrefix(k, "#") {
			continue
		}
		if subtle.ConstantTimeCompare([]byte(k), []byte(got)) == 1 {
			ok = true
		}
	}
	return ok, nil
}

// KeyedHandler 是非回环监听用的处理器：先验钥匙，再走和回环一样的接口；改配置只许在本机。
// 钥匙原样转给上游（oMLX 自己也会再验）。
func (g *Gateway) KeyedHandler() http.Handler {
	inner := g.Handler()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got := requestKey(r)
		ok, err := keyOK(g.auth.KeysFile, got)
		if err != nil {
			g.logger.Printf("钥匙文件读不了: %v", err)
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "网关钥匙文件读不了"})
			return
		}
		if got == "" || !ok {
			writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "钥匙不对"})
			return
		}
		if r.URL.Path == "/gw/config" && r.Method != http.MethodGet {
			writeJSON(w, http.StatusForbidden, map[string]string{"error": "改网关配置只能在本机"})
			return
		}
		inner.ServeHTTP(w, r)
	})
}

func (g *Gateway) handleAwake(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "只支持 GET"})
		return
	}
	st := g.awake.status()
	if st == nil {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "网关没开不睡眠管理（配置里没有 awake）"})
		return
	}
	writeJSON(w, 200, st)
}

// handleHold：POST 登记/续期 {"service","id","seconds","note"}；DELETE ?service=&id= 释放。
func (g *Gateway) handleHold(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodPost:
		var req struct {
			Service string `json:"service"`
			ID      string `json:"id"`
			Seconds int    `json:"seconds"`
			Note    string `json:"note"`
		}
		b, err := io.ReadAll(io.LimitReader(r.Body, 64<<10))
		if err == nil {
			err = json.Unmarshal(b, &req)
		}
		if err != nil {
			writeJSON(w, 400, map[string]string{"error": "请求体要 JSON：{\"service\",\"id\",\"seconds\",\"note\"}"})
			return
		}
		secs, err := g.awake.setHold(req.Service, req.ID, req.Seconds, req.Note)
		if err != nil {
			code := 500
			var he holdErr
			if errors.As(err, &he) {
				code = 400
			}
			writeJSON(w, code, map[string]string{"error": err.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"service": req.Service, "id": req.ID, "seconds": secs})
	case http.MethodDelete:
		q := r.URL.Query()
		writeJSON(w, 200, map[string]any{"removed": g.awake.dropHold(q.Get("service"), q.Get("id"))})
	default:
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "只支持 POST、DELETE"})
	}
}
