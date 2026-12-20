# 65.2 多目标 SSH 测试服务

使用方按[接入清单](SERVICE.md)配置自己的客户端。65.2 接收 testhost 协议和 Git bundle，按钥匙授权转发，标准流直接传输，产物回到使用方。65.2 无需检出业务项目，也无需新监听端口。

## 服务方部署

在 65.2 的 chenwy 账户下维护稳定的 base 检出 `~/.xxyi-testservice/base`。首次部署可从中心仓库克隆已包含多目标实现的分支。运行时只读此检出中的 testhost 代码。下游仅授权 65.2 的钥匙。Studio 使用原有强制入口，Windows 初始化见 [WINDOWS.md](WINDOWS.md)。

在仓库外建 `~/.xxyi-testservice/broker.json`（目录 700，文件 600）。将通过可信渠道核实过的两台机器的主机公钥按主机分别写入同目录 known_hosts。每个目标可独立指定 key、known_hosts、port、host_key_alias，后两项可省略。严格校验主机公钥，使用别名时按该别名固定公钥。

```json
{
  "targets": {
    "studio": {"host":"omlxwake@192.168.147.196","system":"darwin","key":"~/.ssh/xxyi_testhost","known_hosts":"~/.xxyi-testservice/known_hosts"},
    "win": {"host":"chenwy@192.168.147.154","system":"windows","key":"~/.ssh/xxyi_testhost","known_hosts":"~/.xxyi-testservice/known_hosts"}
  },
  "clients": {"client-65.9":["studio","win"], "example":["studio"]}
}
```

每把使用方公钥绑定一个独立的 clients 标识，核验指纹后在 65.2 的 ~/.ssh/authorized_keys 追加一行（替换示例公钥）。

```text
restrict,command="/usr/bin/python3 -B /home/chenwy/.xxyi-testservice/base/testhost/broker.py --config /home/chenwy/.xxyi-testservice/broker.json --client client-65.9" ssh-ed25519 AAAA... testservice-client@65.9
```

每次调用重新读配置。撤权先移除 clients 中的相应授权，再按需移除该钥匙。已有任务不会自动取消。旧单上游平铺配置仍接受无 --client 的旧命令。

## 协议与权限

客户端发送 `target <目标名> <testhost 动作及参数>`。broker 只接受已登记且对该身份开放的目标，校验动作并重新引用参数。路由和凭据只能来自服务方配置。Windows 的 PowerShell 包装和 windows.py 安装由 broker 生成。SSH 原样转发二进制、错误流与退出码，broker 配置或请求错误返回 3。

只授权可信开发者。授权包含执行提交的代码、读取目标上的运行结果、清理共享缓存以及 push-tool 更新入口的能力。同一目标上的任务没有按使用方隔离。使用方无需接入下游 SSH 或配置 ProxyJump。

## Studio 不睡眠

目标是 Studio（`system` 为 darwin，或显式 `"awake": true`）时，broker 在转发期间向 65.2 本机网关 `http://127.0.0.1:18192` 登记
不睡眠（服务名 `testhost`，本机入口不要钥匙），每个 clients 标识一份租约 `broker-<标识>`：请求期间每分钟续 3 分钟，结束不释放，
所以 run 每 15 秒一次的 status 轮询能把租约连起来，最后一次请求后 3 分钟自然失效。Windows 目标不登记；某个目标不想登记写 `"awake": false`。
使用方客户端对带 `broker_target` 的目标不再自己登记，因此不需要网关钥匙。网关不可用时 broker 只在错误流提示一次，不影响转发。
