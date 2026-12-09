"""Studio 上的 Ubuntu 22.04 x86_64 构建环境（声明任务入口）。

做法：在开了 Rosetta 的 Lima arm64 VM（install_lima.py --rosetta 建的 studio-linux-x86）里
放一份官方 ubuntu-base 22.04 amd64 根文件系统，x86_64 程序经 Rosetta 的 binfmt 执行；构建在该
根文件系统里 chroot 跑，产物的 glibc 基线即 22.04 的 2.35。root 只在 VM 里用。
不用 qemu-user：实测 x86_64 的 Python/pip 在 qemu-user 8.2 下会算错哈希、甚至 QEMU 自身 SIGSEGV，
打出来的东西不可信。宿主需由管理员装一次 Rosetta（softwareupdate --install-rosetta）。

根文件系统按 SHA256 固定版本，宿主先下载校验（缓存在 ~/xxyi-testhost/downloads），
再经 limactl shell 的 stdin 送进 VM，不挂载宿主目录。VM 里位置见 ROOTFS。

子命令：
  probe                     只读：宿主 Rosetta、Lima 实例、VM 内架构/系统/binfmt/磁盘
  setup                     幂等：启动 VM、装 binfmt、铺根文件系统并装基础包（有就校验跳过）
  build --src 名=目录 ... --out 目录 -- 命令...
                            先 setup；把各源码目录放进根文件系统 /build/<名>，
                            在 /build/<第一个名> 下 chroot 执行命令，取回 /build/out 到 --out
  stop                      停 VM（构建完让出 Studio 资源）
"""
import argparse
import hashlib
import io
import json
import os
import pwd
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.install_lima import download  # noqa: E402

LIMA_VERSION = '2.3.0'
DEFAULT_INSTANCE = 'studio-linux-x86'
BASE_URL = ('https://cdimage.ubuntu.com/ubuntu-base/releases/22.04/release/'
            'ubuntu-base-22.04.5-base-amd64.tar.gz')
BASE_SHA256 = '242cd8898b33ea806ef5f13b1076ed7c76f9f989d18384452f7166692438ff1a'
ROOTFS = '/opt/testhost/jammy-amd64'
# 根文件系统里装的包；改了这里 READY 标记随之变化，下次 setup 会补装
PACKAGES = ['python3.10', 'python3.10-venv', 'python3.10-dev', 'python3-pip',
            'binutils', 'ca-certificates', 'build-essential']
# 透传进 chroot 的环境变量（构建脚本拿来命名产物）
PASS_ENV = ('TESTHOST_REPO_COMMIT', 'WEBSUBMIT_BUILD_REVISION')

# VM 内的 chroot 入口：按需挂 proc/sys/dev，退出时卸载；env -i 起，只带显式变量
RUNNER = r'''#!/bin/sh
set -eu
R="$1"; shift
WD="$1"; shift
for m in proc sys dev dev/pts; do mkdir -p "$R/$m"; done
mounted=""
cleanup() { for m in $mounted; do umount -l "$R/$m" 2>/dev/null || true; done; }
trap cleanup EXIT INT TERM
mountpoint -q "$R/proc" || { mount -t proc proc "$R/proc"; mounted="proc $mounted"; }
mountpoint -q "$R/sys" || { mount --rbind /sys "$R/sys"; mounted="sys $mounted"; }
mountpoint -q "$R/dev" || { mount --rbind /dev "$R/dev"; mounted="dev $mounted"; }
# Rosetta 的 binfmt 解释器在 /mnt/lima-rosetta；chroot 里同路径也要能找到（不依赖 F 标志）
if [ -d /mnt/lima-rosetta ]; then
  mkdir -p "$R/mnt/lima-rosetta"
  mountpoint -q "$R/mnt/lima-rosetta" || { mount --bind /mnt/lima-rosetta "$R/mnt/lima-rosetta"; mounted="mnt/lima-rosetta $mounted"; }
fi
cp -L /etc/resolv.conf "$R/etc/resolv.conf"
chroot "$R" /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  HOME=/root LANG=C.UTF-8 LC_ALL=C.UTF-8 DEBIAN_FRONTEND=noninteractive $JAMMY_ENV \
  /bin/sh -c 'cd "$0" && exec "$@"' "$WD" "$@"
'''


def account_root():
    # testhost 把 HOME 换成 run 目录，真实账户 home 从 passwd 取
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / 'xxyi-testhost'


class Guest:
    def __init__(self, instance):
        root = account_root()
        self.root = root
        self.instance = instance
        self.limactl = str(root / 'tools' / ('lima-' + LIMA_VERSION) / 'bin/limactl')
        self.env = os.environ.copy()
        self.env.update(HOME=str(root.parent), LIMA_HOME=str(root / 'lima'),
                        PATH=str(Path(self.limactl).parent) + ':/usr/bin:/bin:/usr/sbin:/sbin')

    def lima(self, *argv, timeout=120, check=True):
        r = subprocess.run([self.limactl, *argv], env=self.env, capture_output=True,
                           text=True, timeout=timeout)
        if check and r.returncode:
            raise SystemExit(f'limactl {argv[0]} 失败：{r.stderr.strip()[-2000:]}')
        return r

    def status(self):
        for line in self.lima('list', '--json').stdout.splitlines():
            item = json.loads(line)
            if item.get('name') == self.instance:
                return item.get('status')
        raise SystemExit(f'没有 Lima 实例 {self.instance}（先跑 lima-install-30）')

    def start(self):
        if self.status() != 'Running':
            print(f'启动 VM {self.instance}', flush=True)
            self.lima('start', '--tty=false', self.instance, timeout=1200)

    def sh(self, script, stdin=None, timeout=3600, capture=False, sudo=True):
        """在 VM 里执行固定脚本（脚本出自本文件，不接受调用方传 shell）"""
        argv = [self.limactl, 'shell', self.instance, '--']
        argv += (['sudo', '-n', 'sh', '-c', script] if sudo else ['sh', '-c', script])
        r = subprocess.run(argv, env=self.env, input=stdin, timeout=timeout,
                           stdout=subprocess.PIPE if capture else None)
        if r.returncode:
            raise SystemExit(f'VM 内命令失败（rc={r.returncode}）')
        return r.stdout


def run(argv, env=None, timeout=60):
    try:
        r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)
        return {'rc': r.returncode, 'out': r.stdout.strip()[-4000:], 'err': r.stderr.strip()[-2000:]}
    except (OSError, subprocess.TimeoutExpired) as e:
        return {'rc': None, 'err': str(e)}


def probe(args):
    g = Guest(args.instance)
    script = ('uname -m; . /etc/os-release; echo "$PRETTY_NAME"; ldd --version | head -1; '
              'ls /proc/sys/fs/binfmt_misc/; cat /proc/sys/fs/binfmt_misc/rosetta 2>/dev/null; '
              f'cat {ROOTFS}/.testhost-ready 2>/dev/null || echo no-rootfs; '
              'df -h / | tail -1; nproc; free -g | sed -n 2p; sudo -n true && echo sudo-ok')
    print(json.dumps({
        'rosetta_runtime': Path('/Library/Apple/usr/libexec/oah/libRosettaRuntime').exists(),
        'status': g.status(),
        'guest': run([g.limactl, 'shell', args.instance, 'sh', '-c', script], g.env, timeout=120),
    }, indent=2, ensure_ascii=False))


def diag(args):
    """只读：chroot 里 apt 验签相关的状态"""
    g = Guest(args.instance)
    g.start()
    script = ('uname -m; ls -ld /tmp; ls -la /etc/apt/trusted.gpg.d; '
              'od -An -tx1 -N4 /etc/apt/trusted.gpg.d/ubuntu-keyring-2018-archive.gpg; '
              'gpgv --version | head -1; apt-get --version | head -1; '
              'gpgv --keyring /etc/apt/trusted.gpg.d/ubuntu-keyring-2018-archive.gpg /dev/null /dev/null; '
              'echo rc=$?; ls -la /dev/null; id')
    g.sh(f"JAMMY_ENV= /opt/testhost/jammy-run.sh {ROOTFS} / /bin/sh -c '{script}' || true; "
         'cat /proc/sys/fs/binfmt_misc/rosetta', timeout=300)


def ready_marker():
    spec = json.dumps({'base': BASE_SHA256, 'packages': PACKAGES, 'runner': RUNNER}, sort_keys=True)
    return hashlib.sha256(spec.encode()).hexdigest()


def setup(args):
    g = Guest(args.instance)
    g.start()
    marker = ready_marker()
    have = g.sh(f'cat {ROOTFS}/.testhost-ready 2>/dev/null || true', capture=True).decode().strip()
    if have == marker:
        print(f'根文件系统已就绪（{marker[:12]}）', flush=True)
        return g
    # 1) binfmt：x86_64 程序必须由 Rosetta 执行（不退回 qemu-user，见模块说明）
    g.sh('set -eu; [ -e /proc/sys/fs/binfmt_misc/rosetta ] || '
         '{ echo "VM 里没有 Rosetta binfmt：用 install_lima.py --rosetta 建的实例" >&2; exit 3; }; '
         'for f in /proc/sys/fs/binfmt_misc/qemu-x86_64*; do [ -e "$f" ] && echo -1 > "$f"; done; true')
    # 2) 根文件系统：宿主下载校验后经 stdin 送入；已铺过的（无论标记）只补装包
    archive = g.root / 'downloads' / (BASE_SHA256 + '.tar.gz')
    # Studio 到 cdimage 可能很慢：先看有没有经 `client.py media put` 传上来的同哈希文件
    staged = sorted((g.root / 'media' / BASE_SHA256).glob('*.tar.gz'))
    download(BASE_URL, archive, BASE_SHA256, str(staged[0]) if staged else None)
    exists = g.sh(f'[ -x {ROOTFS}/usr/bin/apt-get ] && echo yes || true', capture=True).decode().strip()
    if exists != 'yes':
        print('VM：解开 ubuntu-base 22.04.5 amd64', flush=True)
        with open(archive, 'rb') as f:
            g.sh(f'set -eu; rm -rf {ROOTFS}.tmp; mkdir -p {ROOTFS}.tmp; '
                 f'tar -xzf - -C {ROOTFS}.tmp --numeric-owner; '
                 f'rm -rf {ROOTFS}; mv {ROOTFS}.tmp {ROOTFS}', stdin=f.read(), timeout=600)
    # 3) chroot 入口
    g.sh(f'set -eu; mkdir -p /opt/testhost; cat > /opt/testhost/jammy-run.sh; '
         f'chmod 755 /opt/testhost/jammy-run.sh', stdin=RUNNER.encode())
    # 4) 根文件系统里装基础包。x86_64 的 gpgv 在仿真下验签曾报 "Unknown system error"（qemu-user），
    #    所以索引更新与下载用 VM 原生（arm64）apt 对着根文件系统做（Dir=根文件系统、架构 amd64，
    #    钥匙环用根文件系统自带的，签名照常严格校验）；chroot 里只从已校验的缓存安装、不再联网验签。
    print('apt（原生验签下载）：' + ' '.join(PACKAGES), flush=True)
    pkgs = ' '.join(PACKAGES)
    native = (f'apt-get -o Dir={ROOTFS} -o APT::Architecture=amd64 -o APT::Architectures::=amd64 '
              '-o Debug::NoLocking=1 -o APT::Sandbox::User=root -o Acquire::Retries=3 '
              f'-o Dir::State::status={ROOTFS}/var/lib/dpkg/status')
    g.sh(f'set -eu; export DEBIAN_FRONTEND=noninteractive; {native} update; '
         f'{native} install -y --download-only --no-install-recommends {pkgs}', timeout=3600)
    print('chroot：安装（--no-download）', flush=True)
    g.sh(f'JAMMY_ENV= /opt/testhost/jammy-run.sh {ROOTFS} / /bin/sh -c '
         f'"set -eu; apt-get -o APT::Sandbox::User=root install -y --no-download --no-install-recommends {pkgs}; '
         f'apt-get clean; python3.10 --version; ldd --version | head -1"', timeout=7200)
    g.sh(f'echo {marker} > {ROOTFS}/.testhost-ready')
    print(f'根文件系统就绪（{marker[:12]}）', flush=True)
    return g


def pack_sources(sources):
    """各源码目录打成一个 tar（顶层 = 名字），跳过 .git、node_modules"""
    buf = io.BytesIO()
    skip = {'.git', 'node_modules', '__pycache__'}

    def filt(ti):
        return None if skip & set(Path(ti.name).parts) else ti

    with tarfile.open(fileobj=buf, mode='w') as tar:
        for name, path in sources:
            tar.add(path, arcname=name, filter=filt)
    return buf.getvalue()


def build(args):
    if not args.command:
        raise SystemExit('build 需要在 -- 之后给出命令')
    sources = []
    for item in args.src:
        name, _, path = item.partition('=')
        if not name.replace('-', '').replace('_', '').isalnum() or not Path(path).is_dir():
            raise SystemExit(f'--src 不合法：{item}')
        sources.append((name, Path(path).resolve()))
    g = setup(args)
    print('VM：送入源码 ' + ', '.join(n for n, _ in sources), flush=True)
    g.sh(f'set -eu; rm -rf {ROOTFS}/build; mkdir -p {ROOTFS}/build/out; tar -xf - -C {ROOTFS}/build',
         stdin=pack_sources(sources), timeout=600)
    # 值只许字母数字和 -（上面校验），RUNNER 里 $JAMMY_ENV 按空白拆开直接当 env 参数
    passed = ' '.join(f"{k}={os.environ[k]}" for k in PASS_ENV
                      if os.environ.get(k, '').replace('-', '').isalnum())
    quoted = ' '.join("'" + a.replace("'", "'\\''") + "'" for a in args.command)
    print('chroot：' + ' '.join(args.command), flush=True)
    g.sh(f"JAMMY_ENV=\"{passed}\" /opt/testhost/jammy-run.sh {ROOTFS} /build/{sources[0][0]} {quoted}",
         timeout=args.timeout)
    data = g.sh(f'tar -cf - -C {ROOTFS}/build/out .', capture=True)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        names = [m.name for m in tar.getmembers() if m.isfile()]
        tar.extractall(out, filter='data')
    print(json.dumps({'fetched': names}, ensure_ascii=False))
    if args.stop_after:
        g.lima('stop', args.instance, timeout=300)


def stop(args):
    g = Guest(args.instance)
    if g.status() == 'Running':
        g.lima('stop', args.instance, timeout=300)
    print(g.status())


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    for name, func in (('probe', probe), ('diag', diag), ('setup', setup), ('build', build), ('stop', stop)):
        s = sub.add_parser(name)
        s.add_argument('--instance', default=DEFAULT_INSTANCE)
        s.set_defaults(func=func)
        if name == 'build':
            s.add_argument('--src', action='append', default=[], required=True, metavar='名=目录')
            s.add_argument('--out', required=True)
            s.add_argument('--timeout', type=int, default=7200)
            s.add_argument('--stop-after', action='store_true', help='构建完停 VM')
            s.add_argument('command', nargs=argparse.REMAINDER)
    args = p.parse_args()
    if getattr(args, 'command', None) and args.command[0] == '--':
        args.command = args.command[1:]
    args.func(args)


if __name__ == '__main__':
    main()
