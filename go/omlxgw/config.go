// Package omlxgw 是 oMLX 的统一入口网关：透明反向代理 + 并发/优先级调度。
package omlxgw

import (
	"encoding/json"
	"fmt"
	"net"
	"net/url"
	"os"
	"path/filepath"
)

// ModelRule 是单个模型的并发规则。
type ModelRule struct {
	MaxConcurrent int  `json:"max_concurrent"`
	Exclusive     bool `json:"exclusive"`
}

// Config 是网关配置。listen、upstream 启动后不可热改。
type Config struct {
	Listen          string               `json:"listen"`
	Upstream        string               `json:"upstream"`
	DefaultPriority int                  `json:"default_priority"`
	Models          map[string]ModelRule `json:"models"`
	DefaultModel    ModelRule            `json:"default_model"`
	MaxTotal        int                  `json:"max_total"`
	Wake            *WakeConfig          `json:"wake,omitempty"`
	Awake           *AwakeConfig         `json:"awake,omitempty"`
	Auth            *AuthConfig          `json:"auth,omitempty"`
}

// WakeConfig 控制上游睡着时的唤醒（省略则关闭）。
type WakeConfig struct {
	Host           string `json:"host"`
	KnockPorts     []int  `json:"knock_ports"`
	MaxWaitSeconds int    `json:"max_wait_seconds"`
}

// AwakeConfig 控制 Studio 的不睡眠开关（省略则关闭）。
// 执行 command 加一个参数 on / off；任一登记服务在用就 on（期间每 refresh_seconds 重发），
// 都不用满 off_delay_seconds 才 off；失败隔 retry_seconds 再试。
type AwakeConfig struct {
	Command               []string          `json:"command"`
	Services              map[string]string `json:"services"` // 允许登记的服务：名 → 说明（omlx 网关自己登记，不用写）
	OmlxIdleSeconds       int               `json:"omlx_idle_seconds"`
	OffDelaySeconds       int               `json:"off_delay_seconds"`
	RefreshSeconds        int               `json:"refresh_seconds"`
	RetrySeconds          int               `json:"retry_seconds"`
	MaxHoldSeconds        int               `json:"max_hold_seconds"`
	CommandTimeoutSeconds int               `json:"command_timeout_seconds"`
}

// AuthConfig 让网关另外监听非回环地址：那些地址上的请求一律要带钥匙（Authorization: Bearer 或 x-api-key），
// 钥匙是 keys_file 里的任一行（空行、# 开头的行不算）。启动后不可热改。
type AuthConfig struct {
	Listen   []string `json:"listen"`
	KeysFile string   `json:"keys_file"`
}

func (c *Config) applyDefaults() {
	if c.DefaultModel.MaxConcurrent == 0 {
		c.DefaultModel.MaxConcurrent = 8
	}
	if c.MaxTotal == 0 {
		c.MaxTotal = 16
	}
	if c.Wake != nil && c.Wake.MaxWaitSeconds == 0 {
		c.Wake.MaxWaitSeconds = 120
	}
	if a := c.Awake; a != nil {
		for p, d := range map[*int]int{&a.OmlxIdleSeconds: 600, &a.OffDelaySeconds: 120, &a.RefreshSeconds: 300,
			&a.RetrySeconds: 30, &a.MaxHoldSeconds: 3600, &a.CommandTimeoutSeconds: 30} {
			if *p == 0 {
				*p = d
			}
		}
		if a.Services == nil {
			a.Services = map[string]string{}
		}
	}
	if c.Models == nil {
		c.Models = map[string]ModelRule{}
	}
}

// Validate 校验配置。
func (c *Config) Validate() error {
	host, _, err := net.SplitHostPort(c.Listen)
	if err != nil {
		return fmt.Errorf("listen 无效: %v", err)
	}
	if host != "127.0.0.1" && host != "localhost" && host != "::1" {
		return fmt.Errorf("listen 只允许回环地址")
	}
	u, err := url.Parse(c.Upstream)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return fmt.Errorf("upstream 无效")
	}
	if c.DefaultPriority < 0 || c.DefaultPriority > 9 {
		return fmt.Errorf("default_priority 须在 0-9")
	}
	if c.MaxTotal < 1 {
		return fmt.Errorf("max_total 须 >= 1")
	}
	if c.DefaultModel.MaxConcurrent < 1 {
		return fmt.Errorf("default_model.max_concurrent 须 >= 1")
	}
	for name, r := range c.Models {
		if r.MaxConcurrent < 1 {
			return fmt.Errorf("models[%s].max_concurrent 须 >= 1", name)
		}
	}
	if w := c.Wake; w != nil {
		if w.Host == "" {
			return fmt.Errorf("wake.host 不能为空")
		}
		for _, p := range w.KnockPorts {
			if p < 1 || p > 65535 {
				return fmt.Errorf("wake.knock_ports 含无效端口 %d", p)
			}
		}
		if w.MaxWaitSeconds < 1 {
			return fmt.Errorf("wake.max_wait_seconds 须 >= 1")
		}
	}
	if a := c.Awake; a != nil {
		if len(a.Command) == 0 || a.Command[0] == "" {
			return fmt.Errorf("awake.command 不能为空")
		}
		if a.OmlxIdleSeconds < 1 || a.OffDelaySeconds < 1 || a.RefreshSeconds < 1 || a.RetrySeconds < 1 ||
			a.MaxHoldSeconds < 1 || a.CommandTimeoutSeconds < 1 {
			return fmt.Errorf("awake 的各个秒数须 >= 1")
		}
		for name := range a.Services {
			if name == OmlxService || !holdIDRe.MatchString(name) {
				return fmt.Errorf("awake.services 名字 %q 不行（omlx 保留；只许 [A-Za-z0-9._:@-]）", name)
			}
		}
	}
	if a := c.Auth; a != nil {
		if len(a.Listen) == 0 {
			return fmt.Errorf("auth.listen 不能为空")
		}
		for _, l := range a.Listen {
			if _, _, err := net.SplitHostPort(l); err != nil {
				return fmt.Errorf("auth.listen %q 无效: %v", l, err)
			}
			if l == c.Listen {
				return fmt.Errorf("auth.listen 不能和 listen 相同")
			}
		}
		if !filepath.IsAbs(a.KeysFile) {
			return fmt.Errorf("auth.keys_file 须是绝对路径")
		}
	}
	return nil
}

func (c *Config) rule(model string) ModelRule {
	if r, ok := c.Models[model]; ok {
		return r
	}
	return c.DefaultModel
}

// LoadConfig 读取并校验配置文件。
func LoadConfig(path string) (*Config, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return ParseConfig(b)
}

// ParseConfig 解析 JSON（拒绝未知字段）、补缺省并校验。
func ParseConfig(b []byte) (*Config, error) {
	var c Config
	dec := json.NewDecoder(bytesReader(b))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&c); err != nil {
		return nil, fmt.Errorf("配置不是合法 JSON: %v", err)
	}
	c.applyDefaults()
	if err := c.Validate(); err != nil {
		return nil, err
	}
	return &c, nil
}

// writeFileAtomic 先写临时文件再 rename。
func writeFileAtomic(path string, data []byte) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".omlxgw-*.tmp")
	if err != nil {
		return err
	}
	tmp := f.Name()
	defer os.Remove(tmp)
	if _, err := f.Write(data); err != nil {
		f.Close()
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if err := os.Chmod(tmp, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}
