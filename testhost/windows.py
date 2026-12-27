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
    runtime = dict(system='windows' if sys.platform == 'win32' else sys.platform,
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


def configuration(run, args):
    parser = argparse.ArgumentParser(exit_on_error=False)
    parser.add_argument('workdir')
    parser.add_argument('--task')
    parser.add_argument('--plugin', action='append', default=[])
    parser.add_argument('--plugin-env', action='append', default=[])
    for flag in ('-n', '-k', '-m'):
        parser.add_argument(flag)
    parser.add_argument('tests', nargs='*')
    a = parser.parse_intermixed_args(args)
    key, desc = json.loads((run / 'spec').read_text())
    cwd = inside(run / 'src', a.workdir)
    scripts = ENVS / key / 'Scripts'
    env = dict(desc.get('env', {}))
    env.update(dict(pair.split('=', 1) for pair in a.plugin_env))
    env = {k: v.replace('{run}', str(run)) for k, v in env.items()}
    env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PYTHONNOUSERSITE='1',
               VIRTUAL_ENV=str(scripts.parent), PATH=str(scripts) + ';' + os.environ['PATH'],
               HOME=str(run / 'home'), TMP=str(run / 'tmp'), TEMP=str(run / 'tmp'),
               CMDPROTO_RAMDISK_ROOT=str(run / 'ramdisk'), TESTHOST_OUT_DIR=str(run / 'out'),
               PYTHONPATH=';'.join([str(run / 'plugins')] +
                                   [str((cwd / p).resolve()) for p in desc.get('pythonpath', [])]))
    if a.task:
        spec = desc['tasks'][a.task]
        env['TESTHOST_TASK'] = a.task
        cwd = inside(cwd, spec.get('cwd', '.'))
        cmd = spec['cmd']
        if not isinstance(cmd, list) or not cmd:
            raise ValueError('task cmd must be a nonempty array')
        cmd = [s.replace('{run}', str(run)) for s in cmd]
    else:
        cmd = ['python', '-m', 'pytest', '-p', 'no:cacheprovider', '-v', '-rfE',
               '--junitxml=' + str(run / 'out/junit.xml')]
        if int(a.n or 1) > 1:
            cmd.extend(['-n', a.n])
        for flag, value in [('-k', a.k), ('-m', a.m)]:
            if value:
                cmd.extend([flag, value])
        for plugin in a.plugin:
            cmd.extend(['-p', plugin])
    cmd[0] = shutil.which(cmd[0], path=env['PATH']) or cmd[0]
    cmd.extend(a.tests)
    # cmd.exe parses the rest of /c itself. list2cmdline escapes embedded quotes
    # for the C runtime, which corrupts set "VAR=value" and quoted paths.
    if Path(cmd[0]).stem.lower() == 'cmd' and '/c' in [x.lower() for x in cmd]:
        idx = [x.lower() for x in cmd].index('/c') + 1
        cmd = subprocess.list2cmdline(cmd[:idx]) + ' ' + ' '.join(cmd[idx:])
    return dict(cmd=cmd, cwd=str(cwd), env=env, task=a.task)


def launch(run, args):
    spec = configuration(run, args)
    with (run / 'request').open('x') as f:
        json.dump(spec, f)
    (run / 'out/start').write_text(str(int(time.time())))
    (run / 'running').touch()
    # cancel writes its marker before looking at 'running', so one of the two sides sees the other.
    if (run / 'cancel').exists():
        (run / 'out/cancelled').touch()
        (run / 'out/exit.end').write_text(str(int(time.time())))
        (run / 'out/exit').write_text('130')
        (run / 'running').unlink()
        return dict(run_id=run.name, started=False, state='cancelled')
    try:
        # Windows OpenSSH closes its session job on disconnect. WMI starts
        # an independent supervisor with the same account, without a password.
        line = subprocess.list2cmdline([sys.executable, '-X', 'utf8', __file__, 'worker', run.name])
        pid = powershell("$ErrorActionPreference='Stop'; $p=Invoke-CimMethod -ClassName Win32_Process "
                         "-MethodName Create -Arguments @{CommandLine='" + line.replace("'", "''") +
                         "'};if ($p.ReturnValue) {throw $p.ReturnValue};$p.ProcessId")
        (run / 'pid').write_text(str(int(pid)))
    except Exception:
        (run / 'running').unlink(missing_ok=True)
        raise
    return dict(run_id=run.name, started=True)


def supervise(run, log):
    if (run / 'cancel').exists():       # cancelled before the task started
        (run / 'out/cancelled').touch()
        return 130
    import ctypes as c
    from ctypes import wintypes as w

    class BasicLimits(c.Structure):
        _fields_ = [('user', c.c_int64), ('job', c.c_int64), ('flags', w.DWORD),
                    ('minimum', c.c_size_t), ('maximum', c.c_size_t), ('count', w.DWORD),
                    ('affinity', c.c_size_t), ('priority', w.DWORD), ('schedule', w.DWORD)]

    class ExtendedLimits(c.Structure):
        _fields_ = [('basic', BasicLimits), ('io', c.c_uint64 * 6), ('memory', c.c_size_t * 4)]

    kernel = c.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    job = w.HANDLE(kernel.CreateJobObjectW(None, None))
    if not job:
        raise c.WinError(c.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)):
            raise c.WinError(c.get_last_error())
        # Gate all user code until the child belongs to our private job.
        child = subprocess.Popen([sys.executable, '-X', 'utf8', __file__, 'child', run.name],
                                 stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
        if not kernel.AssignProcessToJobObject(job, w.HANDLE(int(child._handle))):
            child.stdin.close()
            raise c.WinError(c.get_last_error())
        child.stdin.write(b'1')
        child.stdin.close()
        while child.poll() is None:
            if (run / 'cancel').exists():
                if not kernel.TerminateJobObject(job, 130):
                    raise c.WinError(c.get_last_error())
                child.wait()
                (run / 'out/cancelled').touch()
                return 130
            time.sleep(.2)
        return child.returncode
    finally:
        kernel.CloseHandle(job)


def worker(run):
    code = 3
    with (run / 'out/log').open('wb') as log:
        try:
            code = supervise(run, log)
        except Exception:
            import traceback
            log.write(traceback.format_exc().encode())
    (run / 'out/exit.end').write_text(str(int(time.time())))
    (run / 'out/exit').write_text(str(code))
    (run / 'running').unlink()


def child(run):
    if sys.stdin.buffer.read(1) != b'1':
        return 3
    req = json.loads((run / 'request').read_text())
    # cancel may land after the supervisor's last look and before this process is released.
    if (run / 'cancel').exists():
        (run / 'out/cancelled').touch()
        return 130
    return subprocess.call(req['cmd'], cwd=req['cwd'], env={**os.environ, **req['env']},
                           stdin=subprocess.DEVNULL)


def tail(run):
    path = run / 'out/log'
    if not path.exists():
        return ''
    with path.open('rb') as f:
        f.seek(max(0, path.stat().st_size - 32768))
        data = f.read()
    try:
        return data.decode().rstrip()
    except UnicodeDecodeError:
        return data.decode('gbk', errors='replace').rstrip()


def status(run):
    out = run / 'out'
    request = run / 'request'
    task = json.loads(request.read_text())['task'] if request.exists() else None
    state = 'prepared'
    if (run / 'running').exists():
        state = 'running'
    elif (out / 'exit').exists():
        state = 'cancelled' if (out / 'cancelled').exists() else 'finished'
    elif (run / 'cancel').exists():
        state = 'cancelled'
    elif request.exists():
        state = 'dead'
    done = state in ('finished', 'cancelled', 'dead')
    passed = failed = skipped = 0
    if done and (out / 'junit.xml').exists():
        try:
            for suite in ET.parse(out / 'junit.xml').iter('testsuite'):
                failed += int(suite.get('failures', 0)) + int(suite.get('errors', 0))
                skipped += int(suite.get('skipped', 0))
                passed += int(suite.get('tests', 0))
            passed -= failed + skipped
        except ET.ParseError:
            pass
    return dict(state=state, task=task, finished=done, log_tail=tail(run)[-2000:],
                passed=passed, failed=failed, skipped=skipped, percent=100 if done else 0,
                exit=int((out / 'exit').read_text()) if done and (out / 'exit').exists() else None)


def tar_bytes(tf, key, data):
    info = tarfile.TarInfo(key)
    info.size = len(data)
    tf.addfile(info, io.BytesIO(data))


def fetch(run):
    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as tf:
        tar_bytes(tf, 'log.tail', tail(run).encode())
        for key in ('exit', 'exit.end', 'start', 'junit.xml'):
            p = run / 'out' / key
            if p.is_file():
                tf.add(p, key, recursive=False)


def action_run(action, run, args):
    if action == 'run':
        return launch(run, args)
    if action == 'status':
        return status(run)
    if action == 'cancel':
        if not (run / 'out/exit').exists():
            (run / 'cancel').touch()
        if (run / 'running').exists():
            for _ in range(100):
                if not (run / 'running').exists():
                    break
                time.sleep(.1)
            else:
                raise ValueError('supervisor did not confirm cancellation')
        return status(run)
    if action == 'plugin':
        (run / 'plugins' / name(args[0])).write_bytes(sys.stdin.buffer.read())
        return {}
    if not status(run)['finished']:
        raise ValueError('run not finished')
    if action == 'fetch':
        return fetch(run)
    if action == 'artifacts':
        return artifacts(run)
    if action == 'full_log':
        with (run / 'out/log').open('rb') as f:
            shutil.copyfileobj(f, sys.stdout.buffer)
        return None
    raise ValueError(action)


def artifacts(run):
    out = run / 'out'
    task = status(run)['task']
    paths = set()
    for folder, internal in ((run, {'spec', 'request', 'running', 'cancel', 'pid'}),
                             (out, {'start', 'exit', 'exit.end', 'log', 'cancelled', 'junit.xml'})):
        for path in folder.iterdir():
            if path.name not in internal and path.is_file() and path.stat().st_size <= 50 * 1024**2:
                paths.add(path)
    if task:
        _, desc = json.loads((run / 'spec').read_text())
        for pattern in desc['tasks'][task].get('outputs', []):
            if Path(pattern).anchor or '..' in Path(pattern).parts or ':' in pattern:
                raise ValueError('unsafe output pattern')
            for folder in (run, out):
                paths.update(p for p in folder.glob(pattern) if p.is_file())
    entries = []
    total = 0
    for p in sorted(paths):
        if p.resolve() != p or not p.resolve().is_relative_to(run.resolve()):
            raise ValueError('unsafe artifact')
        size = p.stat().st_size
        total += size
        if total > 10 * 1024**3:
            raise ValueError('artifacts exceed 10 GiB')
        with p.open('rb') as f:
            entries.append(dict(path=p.relative_to(run).as_posix(), size=size,
                                sha256=hashlib.file_digest(f, 'sha256').hexdigest()))
    manifest = dict(version=1, files=entries, total_bytes=total)
    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|', dereference=True) as tf:
        tar_bytes(tf, '.testhost-artifacts.json', json.dumps(manifest).encode())
        for entry in entries:
            tf.add(run / entry['path'], entry['path'], recursive=False)


def snapshot(key):
    dest = SNAPS / name(key)
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        with tempfile.TemporaryFile() as f:
            shutil.copyfileobj(sys.stdin.buffer, f)
            f.seek(0)
            folder = Path(tmp) / 'src'
            folder.mkdir()
            unpack(f, folder)
            if not dest.exists():
                folder.rename(dest)
    return dict(snapshot=key)


def clean(kind, *args):
    runs = sorted(RUNS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
    if kind == 'run':
        selected = [RUNS / name(args[0])]
    elif kind == 'runs':
        if args and (len(args) != 2 or args[0] != '--keep' or not args[1].isdigit()):
            raise ValueError('clean runs [--keep N]')
        selected = runs[int(args[1]) if args else 0:]
    else:
        if any((r / 'running').exists() for r in runs):
            raise ValueError('run active')
        selected = list({'repos': REPOS, 'envs': ENVS, 'snapshots': SNAPS}[kind].iterdir())
    deleted = 0
    for p in selected:
        if (p / 'running').exists():
            if kind == 'run':
                raise ValueError('run active')
            continue
        if p.is_dir():
            shutil.rmtree(p, onexc=retry_readonly)
            deleted += 1
    return dict(deleted=deleted)


def retry_readonly(func, path, exc):
    if not isinstance(exc, PermissionError):
        raise exc
    os.chmod(path, 0o700)
    func(path)


def handle(action, *args):
    import msvcrt
    ROOT.mkdir(parents=True, exist_ok=True)
    # Serialize mutations of shared caches. Status and cancellation stay available.
    with (ROOT / 'lock').open('a+b') as lock:
        if action in ('clean', 'sync', 'prepare', 'snapshot', 'run', 'plugin', 'artifacts', 'fetch', 'full_log'):
            # Finished runs are immutable. Let fetch proceed during another
            # run's pip install, while clean must exclude both operations.
            lock.seek(1 if action in ('fetch', 'artifacts', 'full_log') else 0)
            length = 2 if action == 'clean' else 1
            deadline = time.monotonic() + 120
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, length)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise ValueError('Windows cache busy, retry later') from exc
                    time.sleep(.25)
        return dispatch(action, *args)


def dispatch(action, *args):
    for folder in (RUNS, REPOS, ENVS, SNAPS):
        folder.mkdir(parents=True, exist_ok=True)
    if action == 'ping':
        return ping()
    if action == 'inventory':
        return dict(repos={p.name: command('git', '-C', p, 'for-each-ref', '--format=%(objectname)',
                                           'refs/testhost').splitlines() for p in REPOS.iterdir()},
                    snapshots=os.listdir(SNAPS), envs=os.listdir(ENVS))
    if action == 'snapshot':
        return snapshot(*args)
    if action == 'clean':
        return clean(*args)
    if action == 'sync':
        return sync(*args)
    if action == 'prepare':
        return prepare(RUNS / name(args[0]), args[1:])
    if action == 'capabilities':
        return dict(capabilities=['artifacts-v1'])
    run = RUNS / name(args[0])
    if not run.is_dir():
        raise FileNotFoundError(run.name)
    return action_run(action, run, args[1:])


if __name__ == '__main__':
    if sys.argv[1] in ('worker', 'child'):
        sys.exit(globals()[sys.argv[1]](RUNS / name(sys.argv[2])))
    args = []
    try:
        args = shlex.split(base64.b64decode(sys.argv[1]).decode())
        result = handle(*args)
        if result is not None:
            print(json.dumps(dict(success=True, **result), ensure_ascii=False))
    except Exception as exc:
        stream = sys.stderr if args and args[0] in ('fetch', 'artifacts', 'full_log') else sys.stdout
        code = 'not_found' if isinstance(exc, FileNotFoundError) else 'error'
        print(json.dumps(dict(success=False, message=str(exc), code=code), ensure_ascii=False), file=stream)
        sys.exit(3)
