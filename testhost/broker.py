#!/usr/bin/env python3
"""SSH forced-command relay for trusted testhost developers (standard library only)."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from client import Transport, THError
from awake import AwakeHold

AWAKE_URL = 'http://127.0.0.1:18192'  # broker 跑在 Ubuntu 上：网关本机入口，不要钥匙


class BrokerError(ValueError):
    pass


NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')
SINGLE = {'ping', 'inventory', 'capabilities', 'update', 'media-spec'}
NAMED = {'sync', 'snapshot', 'status', 'fetch', 'fetchx', 'full_log', 'artifacts', 'cancel'}
ACTIONS = SINGLE | NAMED | {'plugin', 'prepare', 'run', 'clean', 'media-put',
                             'media-audio', 'media-frames', 'media-clean'}


def command_line(command):
    """Parse a protocol command, never pass unparsed shell source to the next hop.

    Studio's forced-command entry owns full action-specific validation, including
    task arguments and media ranges. Here restrict the protocol envelope and IDs.
    """
    if not isinstance(command, str) or any(ord(c) < 32 or ord(c) == 127 for c in command):
        raise BrokerError('invalid command characters')
    try:
        args = shlex.split(command)
    except ValueError as e:
        raise BrokerError('invalid command quoting') from e
    if not args or args[0] not in ACTIONS:
        raise BrokerError('unknown testhost action')
    action, rest = args[0], args[1:]
    if action in SINGLE:
        valid = not rest
    elif action in NAMED:
        valid = len(rest) == 1 and bool(NAME.fullmatch(rest[0]))
    elif action == 'plugin':
        valid = (len(rest) == 2 and bool(NAME.fullmatch(rest[0]))
                 and bool(re.fullmatch(r'[A-Za-z0-9_]{1,60}\.py', rest[1])))
    elif action in {'prepare', 'run'}:
        valid = len(rest) >= 2 and bool(NAME.fullmatch(rest[0]))
        if action == 'prepare':
            valid = valid and any(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}=[0-9a-f]{7,40}', x)
                                  for x in rest[1:])
        else:
            valid = valid and not rest[1].startswith(('/', '-')) and '..' not in rest[1]
    elif action == 'clean':
        valid = (rest in [['runs'], ['envs'], ['snapshots'], ['repos']]
                 or (len(rest) == 2 and rest[0] == 'run' and bool(NAME.fullmatch(rest[1])))
                 or (len(rest) == 3 and rest[:2] == ['runs', '--keep']
                     and bool(re.fullmatch(r'[0-9]{1,3}', rest[2]))))
    elif action == 'media-clean':
        valid = ((len(rest) == 1 and bool(re.fullmatch(r'[0-9a-f]{64}', rest[0])))
                 or (len(rest) == 2 and rest[0] == '--older-than'
                     and bool(re.fullmatch(r'[0-9]{1,4}(\.[0-9]{1,3})?', rest[1]))))
    else:
        valid = bool(rest) and bool(re.fullmatch(r'[0-9a-f]{64}', rest[0]))
        if action == 'media-put':
            valid = valid and (len(rest) == 2 or (len(rest) == 4 and rest[2] == '--size' and rest[3].isdigit()))
        elif action == 'media-audio':
            valid = valid and (len(rest) == 1 or (len(rest) == 3 and rest[1] == '--segment-min'))
        else:
            valid = valid and (len(rest) in (3, 5) and rest[1] == '--at'
                               and (len(rest) == 3 or rest[3] == '--width'))
    if not valid:
        raise BrokerError('invalid testhost action arguments')
    return shlex.join(args)


def upstream(data):
    allowed = {'host', 'key', 'port', 'host_key_alias', 'known_hosts', 'system', 'awake'}
    if not isinstance(data, dict) or set(data) - allowed:
        raise BrokerError('invalid broker configuration fields')
    if data.get('system', 'darwin') not in ('darwin', 'windows'):
        raise BrokerError('invalid upstream system')
    if 'awake' in data and type(data['awake']) is not bool:
        raise BrokerError('awake must be boolean')
    for key in ('host', 'key', 'known_hosts'):
        if not isinstance(data.get(key), str) or not data[key]:
            raise BrokerError('broker configuration requires ' + key)
    if data['host'].startswith('-') or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in data['host']):
        raise BrokerError('invalid upstream host')
    if 'port' in data and (type(data['port']) is not int or not 1 <= data['port'] <= 65535):
        raise BrokerError('invalid upstream port')
    if 'host_key_alias' in data and (not isinstance(data['host_key_alias'], str)
                                    or not data['host_key_alias'] or any(c.isspace() or ord(c) < 32 or ord(c) == 127
                                                                         for c in data['host_key_alias'])):
        raise BrokerError('invalid upstream host_key_alias')
    for key in ('key', 'known_hosts'):
        if any(ord(c) < 32 or ord(c) == 127 for c in data[key]):
            raise BrokerError('invalid upstream ' + key)
        data[key] = str(Path(data[key]).expanduser())
    return data


def load_config(path):
    data = json.loads(Path(path).expanduser().read_text())
    if not isinstance(data, dict) or 'targets' not in data:
        return upstream(data)  # legacy single Studio service
    if set(data) != {'targets', 'clients'} or not all(isinstance(v, dict) for v in data.values()):
        raise BrokerError('invalid service configuration')
    for name in (*data['targets'], *data['clients']):
        if not NAME.fullmatch(name):
            raise BrokerError('invalid service name')
    for route in data['targets'].values():
        upstream(route)
    for allowed in data['clients'].values():
        if not isinstance(allowed, list) or not all(
                isinstance(t, str) and t in data['targets'] for t in allowed):
            raise BrokerError('invalid client target list')
    return data


def route_request(config, client, command):
    if 'targets' not in config:
        if client is not None:
            raise BrokerError('client requires multi-target configuration')
        return config, command
    if client not in config['clients']:
        raise BrokerError('unauthorized client')
    prefix, _, rest = command.partition(' ')
    target, _, action = rest.partition(' ')
    if prefix != 'target' or target not in config['targets']:
        raise BrokerError('missing or unknown target')
    if target not in config['clients'][client]:
        raise BrokerError('unauthorized target')
    return config['targets'][target], action


class LeaseHold(AwakeHold):
    """Broker-side Studio awake lease: renewed while one request runs, never released early.

    Each protocol action is its own SSH request (a run is polled every 15 s), so the
    lease shared by one client identity bridges the gaps and lapses 3 minutes after
    that client's last request. Consumers need no gateway key of their own."""

    def __init__(self, client):
        super().__init__(f'testhost broker {client or "legacy"}', urls=[AWAKE_URL], key='')
        self.id = f'broker-{client or "legacy"}'

    def __exit__(self, *exc):
        self._stop.set()
        return False


def awake_hold(route, client):
    """Studio (darwin) upstreams keep the machine awake via the local gateway by default."""
    if not route.get('awake', route.get('system', 'darwin') == 'darwin'):
        return None
    return LeaseHold(client)


def relay_argv(config, command):
    canonical = command_line(command)
    tr = Transport(config['host'], config['key'], port=config.get('port'),
                   host_key_alias=config.get('host_key_alias'), known_hosts=config['known_hosts'])
    tr.windows = config.get("system") == "windows"
    tr.local = None  # TESTHOST_LOCAL is only a test-client facility, never a broker route.
    argv, _ = tr._argv(canonical)
    return argv


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='Ubuntu-local upstream JSON file')
    parser.add_argument("--client", help="identity bound by authorized_keys")
    a = parser.parse_args(argv)
    try:
        config = load_config(a.config)
        route, action = route_request(config, a.client, os.environ.get('SSH_ORIGINAL_COMMAND', ''))
        argv = relay_argv(route, action)
        hold = awake_hold(route, a.client)
        if hold is None:
            # exec preserves stdin/stdout/stderr (including large binary streams) and
            # the upstream SSH exit status; no Python buffers, temporary tar or shell.
            os.execvp(argv[0], argv)
        with hold:
            # ssh inherits the same descriptors, so streams are still not buffered here.
            return subprocess.call(argv)
    except (OSError, ValueError, THError) as e:
        print(json.dumps({'success': False, 'code': 'broker_error', 'message': str(e)}), file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())
