"""Trusted Windows testhost endpoint. Invoke with Python 3.12 -X utf8."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET

ROOT = Path(r'C:\build\th')
RUNS, REPOS, SNAPS, ENVS = (ROOT / n for n in ('r', 'repos', 'snapshots', 'envs'))


def command(*args, **kwargs):
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    if p.returncode:
        raise ValueError((p.stdout + p.stderr)[-2000:].decode(errors='replace'))
    return p.stdout.decode('utf8').strip()


def powershell(script):
    return command('powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script)


def ping():
    arch = os.environ['PROCESSOR_ARCHITECTURE']
    runtime = dict(system=sys.platform.removeprefix('win32') or 'windows',
                   is64bit=powershell('[Environment]::Is64BitOperatingSystem') == 'True',
                   processor_architecture=arch, arch=arch.lower(),
                   emulated=bool(os.getenv('PROCESSOR_ARCHITEW6432')))
    return dict(testhost='windows-v1', host=socket.gethostname(), runtime=runtime,
                ncpu=os.cpu_count(), running=sum((r / 'running').exists() for r in RUNS.iterdir()))


def name(value):
    if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}', value) or value.endswith('.') or Path(value).is_reserved():
        raise ValueError('invalid identifier ' + value)
    return value


def inside(root, rel):
    path = (root / rel).resolve()
    if Path(rel).anchor or ':' in rel or not path.is_relative_to(root.resolve()):
        raise ValueError('unsafe path ' + rel)
    return path


def unpack(stream, dest):
    with tarfile.open(fileobj=stream, mode='r|') as archive:
        for member in archive:
            if member.isfile():
                path = inside(dest, member.name)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('xb') as f:
                    shutil.copyfileobj(archive.extractfile(member), f)
            elif not member.isdir() and not member.issym():
                raise ValueError('unsupported archive member')


def sync(key):
    repo = REPOS / name(key)
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        bundle = Path(tmp) / 'bundle'
        with bundle.open('wb') as f:
            shutil.copyfileobj(sys.stdin.buffer, f)
        command('git', 'init', '--bare', repo)
        command('git', '-C', repo, 'fetch', bundle, 'refs/testhost/*:refs/testhost/*')
    return {}


def prepare(run, args):
    start = time.time()
    parser = argparse.ArgumentParser(exit_on_error=False)
    parser.add_argument('repos', nargs='+')
    parser.add_argument('--env', required=True)
    parser.add_argument('--snap', action='append', default=[])
    a = parser.parse_args(args)
    run.mkdir()
    for part in ('out', 'plugins', 'tmp', 'home', 'ramdisk'):
        (run / part).mkdir()
    first = None
    for pair in a.repos:
        key, sha = pair.split('=', 1)
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ValueError('invalid SHA')
        dest = run / 'src' / name(key)
        dest.mkdir(parents=True)
        first = first or dest
        with tempfile.TemporaryFile() as f:
            subprocess.run(['git', '-C', REPOS / key, 'archive', sha], stdout=f, check=True)
            f.seek(0)
            unpack(f, dest)
    desc = json.loads(inside(first, a.env).read_text())
    snaps = dict(pair.split('=', 1) for pair in a.snap)
    for k, v in desc.get('env', {}).items():
        desc['env'][k] = re.sub(r'{snapshot:([^}]+)}', lambda m: str(
            (SNAPS / name(snaps[m[1]])).resolve(strict=True)), v.replace('{run}', str(run)))
    for k, spec in desc.get('snapshots', {}).items():
        if spec.get('repo_env'):
            desc.setdefault('env', {})[spec['repo_env']] = str(REPOS / name(k + '-src'))
    version = str(desc.get('python', '3.12'))
    if version not in ('3.12', sys.version.split()[0]):
        raise ValueError('requires Python ' + version)
    deps = list(desc.get('pip', []))
    for pkg in ('pytest', 'pytest-xdist'):
        if not any(re.split(r'[<>=!~ ;\[]', x.lower())[0] == pkg for x in deps):
            deps.append(pkg)
    key = hashlib.sha256(json.dumps([sys.version, deps]).encode()).hexdigest()[:12]
    env = ENVS / key
    ready = env / 'ready'
    reused = ready.exists()
    if not reused:
        command(sys.executable, '-m', 'venv', '--clear', env)
        command(env / 'Scripts/python.exe', '-m', 'pip', 'install', '--disable-pip-version-check',
                '--cache-dir', ROOT / 'pip', *deps)
        ready.touch()
    (run / 'spec').write_text(json.dumps([key, desc]))
    return dict(env=key, env_reused=reused, seconds=int(time.time()-start),
                skipped_conda=desc.get('conda', []))


def dispatch(action, *args):
    for folder in (RUNS, REPOS, ENVS, SNAPS):
        folder.mkdir(parents=True, exist_ok=True)
    if action == 'ping':
        return ping()
    if action == 'inventory':
        return dict(repos={p.name: command('git', '-C', p, 'for-each-ref', '--format=%(objectname)',
                                           'refs/testhost').splitlines() for p in REPOS.iterdir()},
                    snapshots=os.listdir(SNAPS), envs=os.listdir(ENVS))
    if action == 'sync':
        return sync(*args)
    if action == 'prepare':
        return prepare(RUNS / name(args[0]), args[1:])
    raise ValueError(action)


if __name__ == '__main__':
    try:
        result = dispatch(*shlex.split(base64.b64decode(sys.argv[1]).decode()))
        if result is not None:
            print(json.dumps(dict(success=True, **result), ensure_ascii=False))
    except Exception as exc:
        print(json.dumps(dict(success=False, message=str(exc), code='error'), ensure_ascii=False))
        sys.exit(3)
