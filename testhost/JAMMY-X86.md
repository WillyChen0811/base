# Studio 上的 Ubuntu 22.04 x86_64 构建环境

给所有能在 Ubuntu 派活机（65.2）上派 testhost 活的人和 AI：要产出**能部署到 x86_64 Linux（Ubuntu 22.04 及以上）**
的程序包时，用这里的方法，在 Studio 上打，不在 Ubuntu 本机打。

## 为什么不在 65.2 本机打

65.2 是 Ubuntu 24.04（glibc 2.39）。在它上面编出来的原生程序（PyInstaller/Nuitka 的启动器、Python 原生扩展）会依赖
`GLIBC_2.3x` 新符号，拿到 22.04（glibc 2.35）上直接报 `version 'GLIBC_2.38' not found` 起不来。
程序只能「在旧系统上编、到新系统上跑」，所以构建环境固定为 22.04、glibc 2.35。65.2 只用来派活和做最后的真机验收。

## 结构

```
Studio（macOS arm64，已装 Rosetta 2）
└─ Lima VM studio-linux-x86（Ubuntu 24.04 arm64，vz + Rosetta binfmt，8 vCPU/16 GiB/40 GiB）
   └─ chroot /opt/testhost/jammy-amd64（官方 ubuntu-base 22.04.5 amd64，按 SHA256 固定）
      python3.10 / venv / dev、build-essential、binutils —— x86_64 程序经 Rosetta 执行
```

- 工具：`tools/jammy_amd64.py`（probe / diag / setup / build / stop），VM 由 `tools/install_lima.py --rosetta` 建。
- 管理任务：`jammy-testenv.json`（jammy-vm-install / jammy-setup / jammy-probe / jammy-diag / jammy-stop）。
- 项目的构建任务写在**项目自己的** `testhost.json`，调用 `jammy_amd64.py build`；base 不放项目配方。

**不要用 qemu-user 代替 Rosetta**：实测 qemu-user-static 8.2 跑 x86_64 的 Python/pip 会算错哈希（pip 报 hash mismatch），
甚至 QEMU 自身 SIGSEGV，打出的包不可信。工具发现 VM 里没有 Rosetta binfmt 会直接退出（退出码 3），并停掉 qemu 的 x86_64 binfmt。

## 一次性准备（已完成，重建时才需要）

1. Studio 管理员装 Rosetta：`softwareupdate --install-rosetta --agree-to-license`（2026-12-09 已装）。
2. 建 VM（base 仓库根目录，用已提交的 commit）：
   ```sh
   python testhost/client.py run --repo . --workdir base --env-file testhost/jammy-testenv.json \
     --task jammy-vm-install --run-id <唯一名>
   ```
3. 铺 22.04 根文件系统（幂等；已就绪会校验后跳过；改了 `PACKAGES` 会补装）：
   ```sh
   python testhost/client.py run --repo . --workdir base --env-file testhost/jammy-testenv.json \
     --task jammy-setup --run-id <唯一名>
   ```
   Studio 直连 cdimage 常超时：先在 Ubuntu 下载 `ubuntu-base-22.04.5-base-amd64.tar.gz`，核对 SHA256
   （见 `jammy_amd64.py` 的 `BASE_SHA256`）后 `python testhost/client.py media put <文件>`，setup 会优先用 media 里同哈希的文件。

验证记录：2026-12-09 run `r1209-jammy-vm-install-2`（VM 建成、`Linux aarch64`）、`r1209-jammy-setup-r1`
（chroot 内 `Python 3.10.12`、`GLIBC 2.35`）。
**Rosetta 下的完整构建还没实跑过**（此前 qemu 时代的构建失败与本环境无关）：第一次用时留意 build 日志，跑通后在这里补 run id。

## 日常构建

### 1. 项目里声明任务

以 websubmit 为例（`websubmit/testhost.json`）：

```json
"release-backend-jammy-amd64": {
  "cmd": ["python", "../base/testhost/tools/jammy_amd64.py", "build",
          "--src", "websubmit=.", "--src", "base=../base",
          "--out", "{run}/out", "--stop-after", "--", "sh", "deploy/build-backend-jammy.sh"],
  "outputs": ["out/*.tar.gz", "out/*.sha256"]
}
```

`build` 的约定：

- 每个 `--src 名=目录` 打包（跳过 `.git`、`node_modules`、`__pycache__`）放进 chroot 的 `/build/<名>`；命令在
  `/build/<第一个名>` 下执行。所以构建脚本里别的仓库是 `../base`，产物写到 `../out`（即 `/build/out`），工具再取回到 `--out`。
- 没有 `.git`：版本号用透传进来的 `TESTHOST_REPO_COMMIT`（另透传 `WEBSUBMIT_BUILD_REVISION`）；其余环境变量一律不带（`env -i`）。
- 用 chroot 里的 `python3.10 -m venv` 建环境再装依赖，不用 Studio 的 conda 环境（那是 macOS arm64）。
- VM 能上网，pip 直接装；Studio 到 PyPI 时快时慢，脚本里设 `PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10`，不要 `pip install -U pip`（多一次易坏的下载）。
- `--stop-after` 构建完停 VM，把 CPU/内存还给 Studio 上的模型服务；下次 build 会自动启动（约 30 秒）。
- 构建脚本最后给每个产物写 `.sha256`。

### 2. 派活（在 65.2 上）

```sh
cd <websubmit 仓库>
python ../base/testhost/client.py run --repo . --workdir websubmit \
  --commit-of base=<base 提交> --task release-backend-jammy-amd64 \
  --run-id <唯一名> --out-dir <取回目录>
```

- testhost 从**已提交的代码**里读任务和构建脚本：工作区没提交的改动 Studio 看不到，先提交再派。
- 同一秒、同一 commit 派两个 run 会撞 run id，并行时一律显式给 `--run-id`。
- 65.2 上用缺省连接参数即可（钥匙 `~/.ssh/xxyi_testhost`）；别的机器经跳板时用 `--host <ssh 别名>`，接入方式见 [REMOTE.md](REMOTE.md)。
- 跑起来后 Ctrl-C 只停本地等待，`client.py result <run_id> --out-dir <目录>` 事后取回；看进度用 `status <run_id>`。

### 3. 验收（必须在真 x86_64 上做）

chroot 里的启动检查跑在 Rosetta 上，只说明「能起来」；发布前在 65.2（真 x86_64）上再做一遍：

```sh
sha256sum -c <包>.tar.gz.sha256
mkdir /tmp/chk && tar -xzf <包>.tar.gz -C /tmp/chk
# 全部 ELF 必须是 x86-64
find /tmp/chk -type f -exec file {} + | grep ELF | grep -v x86-64      # 应无输出
# 依赖的最高 glibc 版本必须 ≤ 2.35
find /tmp/chk -type f -exec file {} + | grep ELF | cut -d: -f1 \
  | xargs -r objdump -T 2>/dev/null | grep -o 'GLIBC_[0-9.]*' | sort -Vu | tail -1
```

再跑项目自己的启动检查（websubmit：解压后 `./start-backend.sh`，查 health、应用 baseline、列报告），并扫一遍包里有没有
不该带出去的内容（手机号、内网 IP、人名、`.env`）。

## 管理与排错

| 任务（`--env-file testhost/jammy-testenv.json`） | 作用 |
|---|---|
| `jammy-probe` | 只读：宿主 Rosetta、VM 状态、VM 内架构/系统/binfmt/磁盘 |
| `jammy-diag` | 诊断信息（构建异常时先跑它） |
| `jammy-stop` | 停 VM（构建中断没停下时用） |

- 宿主没装 Rosetta → probe 里 `rosetta_runtime: false`，`install_lima.py --rosetta` 拒绝建 VM。
- VM 内没有 `/proc/sys/fs/binfmt_misc/rosetta` → setup 退出码 3：VM 不是用 `--rosetta` 建的，要重建。
- 旧 VM `studio-linux-arm64-30`（arm64 原生，qemu 时代留下 qemu-user-static 和一份 jammy 根文件系统）与本环境无关，不要在它上面打 x86 包。
- Studio 资源和 macOS、模型服务共用；不要同时跑多个 jammy build（同一个根文件系统，`/build` 会互相覆盖）。
- Studio 上传慢（实测约 100 KB/s）：大文件用 `media put` 传一次复用，别每次随 run 带。
