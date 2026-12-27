"""Broker protocol and local routing contract; real SSH coverage is separate."""
import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import broker

SHA = 'a' * 64


@pytest.mark.parametrize('command', [
    'ping', 'inventory', 'capabilities', 'update', 'media-spec',
    'sync base', 'snapshot base-a123', 'status run1', 'fetch run1',
    'fetchx run1', 'full_log run1', 'artifacts run1', 'cancel run1', 'plugin run1 helper.py',
    'prepare run1 base=abcdef0 --env testhost/testenv.json --snap fixture=one',
    'run run1 base -n 2 -k "foo and not bar" tests/test_x.py',
    'run run1 base --plugin-env "OUT={run}/out/a b" --task build -- "--arg=$HOME; echo hi"',
    'clean runs --keep 2', 'clean run run1', 'clean envs', 'clean snapshots', 'clean repos',
    f'media-put {SHA} "录音 1.mp4" --size 123',
    f'media-audio {SHA} --segment-min 0.01',
    f'media-frames {SHA} --at 0,1000 --width 960',
    f'media-clean {SHA}', 'media-clean --older-than 1.5',
])
def test_existing_protocol_commands(command):
    assert shlex.split(broker.command_line(command)) == shlex.split(command)


@pytest.mark.parametrize('command', [
    '', 'bash -c whoami', 'ping; id', 'ping && id', 'ping extra', 'ping\nrun',
    'status ../../foo', 'sync -option', 'status', 'plugin run1 ../../evil.py',
    'prepare run1 --env foo', 'run run1 /tmp', 'run run1 ../base',
    'clean /tmp', 'clean run ../../foo', 'clean runs --keep many',
    f'media-put {SHA}', 'media-clean ../../file', "run run1 base 'unterminated",
])
def test_reject_non_protocol_commands(command):
    with pytest.raises(broker.BrokerError):
        broker.command_line(command)


def test_shell_metacharacters_are_literal_arguments():
    args = ['run', 'r1', 'base', '--task', 'build', '--', '$(touch /tmp/no)', ';id', '`id`', "a'b"]
    canonical = broker.command_line(shlex.join(args))
    assert shlex.split(canonical) == args
    assert "'$(touch /tmp/no)'" in canonical


def test_local_config_and_upstream_validation(tmp_path):
    path = tmp_path / 'broker.json'
    config = {'host': 'svc@studio', 'key': '~/key', 'known_hosts': '~/known',
              'port': 12222, 'host_key_alias': 'studio'}
    path.write_text(json.dumps(config))
    parsed = broker.load_config(path)
    assert parsed['host'] == 'svc@studio'
    assert parsed['key'] == str(Path.home() / 'key')
    for bad in ({}, {**config, 'port': True}, {**config, 'host': '-oProxyCommand=id'},
                {**config, 'host': 'studio extra'}, {**config, 'extra': 'no'},
                {**config, 'known_hosts': ''}, {**config, 'host_key_alias': 'a b'},
                {**config, 'host_key_alias': 'a\x00b'}, {**config, 'key': '/key\nbad'},
                {**config, 'known_hosts': '/known\x00bad'}):
        path.write_text(json.dumps(bad))
        with pytest.raises(broker.BrokerError):
            broker.load_config(path)


def test_relay_uses_pinned_upstream_and_ignores_local_test_mode(monkeypatch):
    calls = []

    class Transport:
        def __init__(self, host, key, **kwargs):
            calls.append((host, key, kwargs))
            self.local = '/should/not/run'

        def _argv(self, command):
            assert self.local is None
            return ['ssh', 'configured-upstream', command], None

    monkeypatch.setattr(broker, 'Transport', Transport)
    config = {'host': 'configured', 'key': '/key', 'known_hosts': '/known',
              'port': 12222, 'host_key_alias': 'studio'}
    argv = broker.relay_argv(config, 'sync base')
    assert calls == [('configured', '/key', {'port': 12222, 'host_key_alias': 'studio', 'known_hosts': '/known'})]
    assert argv == ['ssh', 'configured-upstream', 'sync base']
    with pytest.raises(broker.BrokerError):
        broker.relay_argv(config, 'ssh attacker')


def test_main_exec_preserves_standard_streams_and_exit_status(tmp_path, monkeypatch):
    path = tmp_path / 'broker.json'
    # awake off keeps the zero-copy exec path; awake-on Studio relays are covered below.
    path.write_text(json.dumps({'host': 'studio', 'key': '/key', 'known_hosts': '/known', 'awake': False}))
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'artifacts r1')
    monkeypatch.setattr(broker, 'relay_argv', lambda config, command: ['ssh', 'studio', command])
    calls = []

    class ExecReplaced(BaseException):
        pass

    def execvp(program, args):
        calls.append((program, args))
        raise ExecReplaced

    monkeypatch.setattr(broker.os, 'execvp', execvp)
    with pytest.raises(ExecReplaced):
        broker.main(['--config', str(path)])
    assert calls == [('ssh', ['ssh', 'studio', 'artifacts r1'])]


def test_invalid_request_fails_before_upstream_spawn(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'broker.json'
    path.write_text(json.dumps({'host': 'studio', 'key': '/key', 'known_hosts': '/known'}))
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'bash')
    monkeypatch.setattr(broker.os, 'execvp', lambda *args: pytest.fail('must not connect'))
    assert broker.main(['--config', str(path)]) == 3
    assert json.loads(capsys.readouterr().err)['code'] == 'broker_error'


def test_service_routes_and_permissions(tmp_path, monkeypatch):
    import base64
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('TESTHOST_LOCAL', '/ignored')
    path = tmp_path / 'service.json'
    path.write_text(json.dumps({
        'targets': {
            'studio': dict(host='mac', key='/mac', known_hosts='/pins'),
            'win': dict(host='vm', key='/win', known_hosts='/winpins', system='windows',
                        port=2222, host_key_alias='vm-pin'),
        },
        'clients': {'both': ['studio', 'win'], 'limited': ['studio']},
    }))
    config = broker.load_config(path)

    def relay(client, command):
        return broker.relay_argv(*broker.route_request(config, client, command))

    for client, command in [(None, 'target studio ping'), ('unknown', 'target win ping'),
                            ('limited', 'target win ping'), ('both', 'target other ping'),
                            ('both', 'ping'), ('both', 'target studio target win ping'),
                            ('both', 'target win ping --host attacker')]:
        with pytest.raises(broker.BrokerError):
            relay(client, command)
    cmd = 'run id base --task test -- --host attacker'
    assert relay('limited', 'target studio ' + cmd)[-2:] == ['mac', cmd]
    for action in ('ping', 'sync base', cmd, 'status id', 'artifacts id', 'cancel id'):
        argv = relay('both', 'target win ' + action)
        assert argv[-2] == 'vm'
        assert {'/win', '2222', 'HostKeyAlias=vm-pin', 'UserKnownHostsFile=/winpins'} <= set(argv)
        assert 'windows.py' in argv[-1]
        assert base64.b64encode(action.encode()).decode() in argv[-1]
    assert 'compile(' in relay('both', 'target win update')[-1]


def test_service_windows_alias_checks_runtime(tmp_path, monkeypatch, capsys):
    import client
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('TESTHOST_LOCAL', raising=False)
    path = tmp_path / '.config/testhost/targets.json'
    path.parent.mkdir(parents=True)
    spec = dict(backend='ssh', host_id='vm', system='windows', arch='amd64',
                ssh_host='service-win', broker_target='win')
    path.write_text(json.dumps(dict(version=1, default_target='service-win',
                                    hosts={'vm': dict(cpu=4, memory_gb=8)},
                                    targets={'service-win': spec})))

    def call(tr, cmd):
        assert tr._argv(cmd)[0][-2:] == ['service-win', 'target win ping']
        return {'runtime': dict(system='windows', arch='amd64', emulated=False)}

    monkeypatch.setattr(client.Transport, 'call', call)
    assert client.main(['--host', 'service-win', 'ping']) == 3
    assert 'Windows x64' in capsys.readouterr().err


def test_awake_lease_only_for_studio_upstreams():
    studio = {'host': 'svc@studio', 'key': '/k', 'known_hosts': '/kh'}
    assert isinstance(broker.awake_hold(studio, 'client-a'), broker.LeaseHold)
    assert broker.awake_hold({**studio, 'system': 'windows'}, 'client-a') is None
    assert broker.awake_hold({**studio, 'awake': False}, 'client-a') is None
    assert isinstance(broker.awake_hold({**studio, 'system': 'windows', 'awake': True}, 'c'), broker.LeaseHold)
    hold = broker.awake_hold(studio, 'client-a')
    assert hold.id == 'broker-client-a' and hold.urls == [broker.AWAKE_URL] and hold.key == ''


def test_awake_config_must_be_boolean(tmp_path):
    path = tmp_path / 'broker.json'
    path.write_text(json.dumps({'host': 'svc@studio', 'key': '/k', 'known_hosts': '/kh', 'awake': 'yes'}))
    with pytest.raises(broker.BrokerError):
        broker.load_config(path)


def test_lease_renews_without_release(monkeypatch):
    calls = []
    hold = broker.LeaseHold('client-a')
    monkeypatch.setattr(hold, '_req', lambda url, method, path, body=None: calls.append((method, path, body)) or {})
    with hold:
        pass
    assert [c[0] for c in calls] == ['POST']
    assert calls[0][2]['id'] == 'broker-client-a' and calls[0][2]['service'] == 'testhost'


def test_studio_relay_runs_under_lease_and_keeps_exit_status(tmp_path, monkeypatch):
    path = tmp_path / 'svc.json'
    route = {'host': 'svc@studio', 'key': '/k', 'known_hosts': '/kh'}
    path.write_text(json.dumps({'targets': {'studio': route, 'win': {**route, 'system': 'windows'}},
                                'clients': {'c1': ['studio', 'win']}}))
    events = []

    class Hold:
        def __enter__(self):
            events.append('hold')

        def __exit__(self, *exc):
            events.append('done')

    monkeypatch.setattr(broker, 'awake_hold', lambda r, c: Hold() if r.get('system', 'darwin') == 'darwin' else None)
    monkeypatch.setattr(broker, 'relay_argv', lambda r, action: ['ssh', r.get('system', 'darwin'), action])
    monkeypatch.setattr(broker.subprocess, 'call', lambda argv: events.append(argv) or 7)
    class ExecReplaced(BaseException):
        pass

    def execvp(f, argv):
        events.append(('exec', argv))
        raise ExecReplaced

    monkeypatch.setattr(broker.os, 'execvp', execvp)
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'target studio ping')
    assert broker.main(['--config', str(path), '--client', 'c1']) == 7
    assert events == ['hold', ['ssh', 'darwin', 'ping'], 'done']
    events.clear()
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'target win ping')
    with pytest.raises(ExecReplaced):
        broker.main(['--config', str(path), '--client', 'c1'])
    assert events == [('exec', ['ssh', 'windows', 'ping'])]
