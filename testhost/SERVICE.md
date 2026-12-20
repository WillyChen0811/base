# 使用方接入清单

1. 每台机器生成一把专用钥匙。65.9 已登记，沿用对应私钥，勿覆盖。新机器将公钥和指纹交给 65.2 管理员，注明所需目标，按 [REMOTE.md](REMOTE.md) 登记。

```sh
ssh-keygen -t ed25519 -f ~/.ssh/testservice_65_2 -C "testservice-client@$(hostname)"
ssh-keygen -lf ~/.ssh/testservice_65_2.pub
```

2. 向 65.2 管理员独立核对 /etc/ssh/ssh_host_ed25519_key.pub 和指纹，将核实后的公钥按下列格式写到 ~/.ssh/testservice_known_hosts。遇变更先重新确认。

```text
192.168.65.2 ssh-ed25519 <核实后的公钥主体>
```

3. 在 ~/.ssh/config 的通配规则之前加入下列别名。按实际私钥路径调整 IdentityFile 和下一步的 ssh_key。使用带口令私钥先用 ssh-add 加载。

```sshconfig
Host svc-studio svc-win
    HostName 192.168.65.2
    User chenwy
    IdentityFile ~/.ssh/testservice_65_2
    IdentitiesOnly yes
    UserKnownHostsFile ~/.ssh/testservice_known_hosts
    StrictHostKeyChecking yes
    ForwardAgent no
```

4. 本机 ~/.config/testhost/targets.json 示例。已有文件只合并 hosts 和 targets 条目，保留原 default_target。别名、目标 ID 和 broker_target 分别对应 SSH 连接、本机 --host 和 65.2 授权名称。使用含此功能的 base 客户端，显式指定 --host。未指定时仍走旧 Studio 默认行为。

```json
{
  "version":1, "default_target":"svc-studio",
  "hosts":{"studio":{"cpu":18,"memory_gb":128},"win":{"cpu":4,"memory_gb":8}},
  "targets":{
    "svc-studio":{"backend":"ssh","host_id":"studio","system":"darwin","arch":"arm64","broker_target":"studio","ssh_host":"svc-studio","ssh_key":"~/.ssh/testservice_65_2"},
    "svc-win":{"backend":"ssh","host_id":"win","system":"windows","arch":"amd64","broker_target":"win","ssh_host":"svc-win","ssh_key":"~/.ssh/testservice_65_2"}
  }
}
```

5. 在本机同级检出 base、xxyi、websubmit，先提交要测试的改动。在共同父目录执行。Studio 不睡眠由 65.2 服务自己向本机网关登记（每个使用方一份租约，请求期间续期，最后一次请求后 3 分钟失效），使用方不登记、也不需要网关钥匙。

```sh
python3 base/testhost/client.py --host svc-studio ping
python3 base/testhost/client.py --host svc-win ping
python3 base/testhost/client.py --host svc-studio run --repo xxyi=xxyi --repo base=base --env-file mac/testenv.json --workdir xxyi --task selfcheck
python3 base/testhost/client.py --host svc-win run --repo xxyi=xxyi --env-file tests/windows.json --workdir xxyi --task console-win
python3 base/testhost/client.py --host svc-studio run --repo websubmit=websubmit --repo base=base --workdir websubmit --task macclient-test
python3 base/testhost/client.py --host svc-win run --repo websubmit=websubmit --repo base=base --workdir websubmit --task winclient-test-win
python3 base/testhost/client.py --host svc-win run --repo websubmit=websubmit --repo base=base --workdir websubmit --task winclient-build-full-win --out-dir ./win-dist
```

--repo 取本机提交，--out-dir 写入本机。保持同一 --host，把 run 及后续参数换成 `status ID`、`result ID --out-dir ./dist`、`fetch ID --out-dir ./dist`、`cancel ID`、`clean run ID` 或 `inventory`。push-tool 会更新共享入口，仅在计划升级时使用。media 只用 svc-studio。
