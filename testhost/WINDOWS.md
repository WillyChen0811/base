# 从 Linux 派活到 Windows x64

客户端仍在 Linux 上运行。Windows 入口用 Python 3.12 标准库，能直接收发 Git bundle、tar 和 UTF-8 JSON，且能通过 ctypes 操作 Windows Job Object。PowerShell 5.1 负责启动解释器、查询系统位数和调用 WMI。只给可信开发者开放此账户，SSH 权限允许执行项目代码和更新入口。

## 服务方首次准备（65.2）

1. 给虚拟机安装 OpenSSH Server，给构建账户配置 65.2 的下游公钥，使用方公钥只登记在 65.2，默认 shell 设为 Windows PowerShell 5.1。确认非交互会话能找到 x64 Python 3.12、Git、Node 22 和 npm。用 `python -V`、`git --version`、`node -v` 和 `npm.cmd -v` 检查。账户须能用 WMI 创建本机进程。后台任务没有交互桌面。
2. 在可信控制台用 `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub` 查看指纹。65.2 把候选公钥写到临时文件，逐项核对算法和 SHA256 指纹后才追加到 known_hosts。遇到变更先重新核验。客户端始终使用 StrictHostKeyChecking=yes。
3. 给构建账户开放 `C:\build` 写权限，开启 Windows 长路径支持，运行 `git config --global core.longpaths true` 和 `git config --global core.autocrlf false`。确认插电不睡眠。检查 Defender 是否在扫描依赖目录，如确需排除，仅按本机策略处理可信构建目录。
4. 将以下示例合并到 65.2的 `~/.config/testhost/targets.json`，替换主机名、账户和密钥路径。已有注册表保留原 default_target。无参数的客户端仍走 Studio。

```json
{
  "version": 1,
  "default_target": "win-testhost",
  "hosts": {"win": {"cpu": 4, "memory_gb": 8}},
  "targets": {
    "win-testhost": {
      "backend": "ssh", "host_id": "win",
      "system": "windows", "arch": "amd64",
      "ssh_host": "builder@windows.example", "ssh_key": "~/.ssh/xxyi_testhost"
    }
  }
}
```

## 服务方安装与直连检查

在 base 和 websubmit 的共同父目录执行。先提交，再派活。显式提供 base 可覆盖项目声明里的 main 引用，两个仓库都取当前 HEAD。

```sh
python3 base/testhost/client.py --host win-testhost push-tool
python3 base/testhost/client.py --host win-testhost ping
python3 base/testhost/client.py --host win-testhost run --repo websubmit=websubmit --repo base=base --workdir websubmit --task winclient-test-win
python3 base/testhost/client.py --host win-testhost run --repo websubmit=websubmit --repo base=base --workdir websubmit --task winclient-build-full-win --out-dir ./win-dist
```

`push-tool` 首次安装和升级都写到 `%USERPROFILE%\xxyi-testhost\windows.py`。简写等价于 `--targets-file ~/.config/testhost/targets.json --target win-testhost`。只有显式 --host 与本机注册表里的 Windows 目标名完全匹配才启用简写。缺省连接和 TESTHOST_SSH 仍沿用原 SSH 行为。任务可用 `"requirements":{"system":"windows","arch":"amd64"}` 限制平台。客户端只检查选中的目标，声明或实测不符即失败。Windows 跳过网关登记和并发减半逻辑。

在 65.2 按 [REMOTE.md](REMOTE.md) 配置 win 上游和使用方权限。broker 独立读取 broker.json，必须指定 "system":"windows"。前面的 targets.json 只用于管理员直连。

## 使用方配置

按 [接入清单](SERVICE.md) 配置 65.2 服务钥匙、主机公钥、svc-win 别名和本机注册表（broker_target 为 win）。在使用方本机的共同父目录执行，提交和输出都在本机。客户端在 ping 和 run 时核验实测 Windows x64，broker 负责封装 PowerShell 入口。

```sh
python3 base/testhost/client.py --host svc-win ping
python3 base/testhost/client.py --host svc-win run --repo xxyi=xxyi --env-file tests/windows.json --workdir xxyi --task console-win
python3 base/testhost/client.py --host svc-win run --repo websubmit=websubmit --repo base=base --workdir websubmit --task winclient-test-win
python3 base/testhost/client.py --host svc-win run --repo websubmit=websubmit --repo base=base --workdir websubmit --task winclient-build-full-win --out-dir ./win-dist
```

## 环境和协议

- `C:\build\th` 下的 repos、snapshots、envs、pip 和 r 分别存裸仓库、快照、虚拟环境、pip 缓存和各次运行。代码通过 git archive 展开，工作区不含 .git。使用短 run id 避免老工具触发 MAX_PATH。
- 按描述的 Python 版本和 pip 列表缓存 venv，自动补 pytest 和 pytest-xdist。只支持已安装的 3.12，conda 项全部跳过并列出，所需外部命令自行预装。pytest 用原有的测试路径、-n、-k、-m 和外挂参数。支持 env 中的 {run} 和 {snapshot:键}、pythonpath 以及插件变量。
- task 的 cwd 相对 --workdir，cmd 为 argv 数组。shell 语法显式使用 `["cmd.exe","/d","/c","npm ci && npm test"]`，或调用 powershell.exe -NoProfile -File。只传入可信 shell 参数。输出写到 `{run}\\out`，大于 50 MiB 的文件须在 outputs 声明，如 `["out/*.zip"]`。--out-dir 流式接收并检查大小和 SHA256，总上限 10 GiB。
- websubmit 完整版任务另外复用 `C:\build\venv` 的 x64 PyInstaller、filecore/pybase 和 psycopg[binary]，以及 `C:\build\cache` 的 JRE/JMeter 下载包。新机器按 winClient/README.md 准备。确认 npm 源和 Electron 下载缓存可用。
- WMI 启动独立监督进程。子进程先等待加入本次运行独占的 Job Object，再启动任务。cancel 通知监督进程终止该 Job，关闭句柄也会清理残留子进程。Ctrl-C 只退出客户端。用同一目标前缀执行 `status ID`、`result ID --out-dir ./dist`、`fetch ID --out-dir ./dist`、`cancel ID`。pytest 数量在结束后读 JUnit。media 仍用 Studio。
- `inventory` 查看缓存，`clean run ID` 或 `clean runs --keep 5` 清理运行，`clean envs`、`clean repos`、`clean snapshots` 只作用于 th 下的相应缓存。缓存操作互斥，提示 busy 时稍后重试。

## 排错

- 乱码时检查入口是否通过 python -X utf8 启动。SSH 命令用 Base64 包装 UTF-8 参数，二进制通过 stdin/stdout 直传，不经过 PowerShell 管道。任务日志优先按 UTF-8 读，失败回退 GBK。混合编码时可在 cmd 任务开头执行 `chcp 65001 >nul &&`，并检查程序自己的编码选项。
- 任务卡住时看 `C:\build\th\r\ID\out\log` 和 WMI 权限。首次 pip 下载可能较久，检查网络、证书和磁盘空间。若依赖展开慢或报路径太长，检查 Defender、本机长路径策略和第三方工具的路径限制。
- ping 失败先核对 SSH 主机指纹、Python PATH 和 PowerShell 默认 shell。实测须为 64 位系统、PROCESSOR_ARCHITECTURE 为 AMD64，且无 WOW64 转译信号。
