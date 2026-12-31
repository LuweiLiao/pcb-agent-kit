"""Black-box writer tests. Only disposable board/scenario files and loopback sockets."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from pcbtwin.core import server
from pcbtwin.core.write_lock import claim_directory


ROOT = Path(__file__).resolve().parents[1]
TRACK = {'net': 'A', 'layer': 'TOP', 'w': 0.15, 'pts': [[0, 0], [2, 0]]}
TRACK_B = dict(TRACK, net='B', pts=[[0, 1], [2, 1]])
DESIGN = '/scenario/work/design'


class Client:
    def __init__(self, port):
        self.port = port

    def request(self, path, body=None, token=None, *, status=200, method=None, tag=None):
        headers = {'Content-Type': 'application/json'}
        if token is not None:
            headers['X-PCBTwin-Lock'] = token
        if tag is not None:
            headers['If-Match'] = tag
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=8)
        try:
            conn.request(method or ('GET' if body is None else 'POST'), '/api' + path,
                         None if body is None else json.dumps(body), headers)
            reply = conn.getresponse()
            payload = json.loads(reply.read())
            assert reply.status == status, (reply.status, payload)
            return payload, reply.getheader('ETag')
        finally:
            conn.close()

    def call(self, *args, **kwargs):
        return self.request(*args, **kwargs)[0]

    def acquire(self, name, **kw):
        return self.call('/lock/acquire', dict(owner=name, **kw))['token']

    def release(self, token):
        self.call('/lock/release', {}, token)

    def wait_queue(self, count):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            if self.call('/lock')['queued'] == count:
                return
            time.sleep(.01)
        pytest.fail('unexpected lock queue')


@pytest.fixture
def board(tmp_path):
    data = {'layers': ['TOP', 'BOT'], 'comps': {}, 'nets': {'A': [], 'B': []}}
    path = tmp_path / 'demo'
    path.mkdir()
    (path / 'board.json').write_text(json.dumps(data), encoding='utf8')
    return path


@pytest.fixture
def api(board):
    class Handler(server.Handler):
        T = server.Twin(board)

    with server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield Client(http.server_port)
        finally:
            http.shutdown()
            thread.join()


def test_exclusion_readers_and_all_entrypoints(api, board):
    api.call('/scenario/work/copy', {'to': 'other'})
    key = api.acquire('同名')
    assert key not in json.dumps(api.call('/lock'))
    api.call('/route/track', TRACK, key)
    assert len(api.call(DESIGN)['tracks']) == 1
    assert 'summary' in api.call(DESIGN + '/check')
    assert api.call('/board')['layers'] == ['TOP', 'BOT']
    api.call('/lock/acquire', {'owner': '同名'}, status=423)
    api.call('/lock/release', {}, 'wrong', status=409)
    api.call('/lock/renew', {}, 'wrong', status=409)
    api.call('/route/via', {}, 'wrong', status=409)
    api.call('/scenario/work/copy', {'to': 'no'}, status=423)
    api.call('/scenario/other/design/track', TRACK, status=423)
    api.call('/route', {}, status=423, method='PUT')
    for op in ['track', 'via', 'region', 'set_pts', 'delete', 'delete_net',
               'replace_nets', 'replace', 'drop_ad']:
        for path in ['/route/', DESIGN + '/']:
            api.call(path + op, {}, status=423)
    assert not (board / 'scenarios/no.json').exists()
    assert api.call('/route?sc=other')['tracks'] == []
    assert key not in json.dumps(api.call('/log'))
    api.call('/scenario/work/copy', {'to': 'yes'}, key)
    assert len(api.call('/route?sc=yes')['tracks']) == 1
    api.release(key)
    api.call('/route/track', TRACK_B, key, status=409)
    api.call('/route/track', TRACK_B)
    assert len(api.call('/route')['tracks']) == 2


def test_fifo_and_stale_snapshot(api):
    first = api.acquire('A')
    stale, v0 = api.request('/route')
    with ThreadPoolExecutor(2) as pool:
        b = pool.submit(api.acquire, 'B', wait=5)
        api.wait_queue(1)
        c = pool.submit(api.acquire, 'C', wait=5)
        api.wait_queue(2)
        api.call(DESIGN + '/track', TRACK, first)
        api.release(first)
        second = b.result(timeout=2)
        assert api.call('/lock')['owner'] == 'B' and not c.done()
        api.call('/route', stale, second, status=428, method='PUT')
        api.call('/route', stale, second, status=412, tag=v0, method='PUT')
        api.call(DESIGN + '/replace', stale, second, status=412, tag=v0)
        current, v1 = api.request(DESIGN)
        assert v0 and v1 and v0 != v1
        current['tracks'].append(dict(TRACK_B, id='t2'))
        current['next_id'] = 3
        api.call('/route', current, second, method='PUT', tag=v1)
        api.release(second)
        third = c.result(timeout=2)
        assert third != first and [t['net'] for t in api.call('/route')['tracks']] == ['A', 'B']
        api.release(third)
        assert api.call('/lock') == {'owner': None, 'remaining': 0, 'queued': 0}
        api.call('/route', stale, tag=v0, status=428)


def test_reader_during_edit_and_concurrent_writers(api):
    # Each writer reads the current plan after it wins the lock. A reader must
    # never see a partially saved JSON document or make the next save fail.
    start = threading.Barrier(5)

    def worker(i):
        start.wait(timeout=5)
        token = api.acquire(f'writer-{i}', wait=5)
        try:
            before = api.call('/route')
            for j in range(3):
                api.call('/route/track', dict(TRACK, pts=[[0, 3*i+j], [2, 3*i+j]]), token)
            assert len(api.call('/route')['tracks']) == len(before['tracks']) + 3
        finally:
            api.release(token)

    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(worker, i) for i in range(4)]
        start.wait(timeout=5)
        for _ in range(20):
            tracks = api.call(DESIGN)['tracks']
            assert len(tracks) == len({t['id'] for t in tracks})
        for job in jobs:
            job.result(timeout=5)
    result = api.call('/route')['tracks']
    assert len(result) == 12
    assert len({t['pts'][0][1] for t in result}) == 12
    for j in range(0, 12, 3):
        assert len({t['pts'][0][1] // 3 for t in result[j:j+3]}) == 1


def test_timeout_renew_expire_and_cancelled_waiter(api):
    key = api.acquire('A', ttl=5)
    api.call('/lock/acquire', {'owner': 'B', 'wait': 1}, status=423)
    assert api.call('/lock')['queued'] == 0
    conn = http.client.HTTPConnection('127.0.0.1', api.port, timeout=3)
    conn.request('POST', '/api/lock/acquire', json.dumps({'owner': 'gone', 'wait': 5}))
    api.wait_queue(1)
    conn.close()
    api.wait_queue(0)
    api.call('/lock/renew', {}, key)
    api.release(key)
    expired = api.acquire('B', ttl=1)
    new = api.acquire('B', wait=3)
    assert new != expired
    api.call('/route/track', TRACK, expired, status=409)
    api.call('/lock/release', {}, expired, status=409)
    api.call('/lock/renew', {}, expired, status=409)
    api.call('/route/track', TRACK_B, new)
    api.release(new)


@pytest.mark.parametrize('body', [{'owner': '  '}, {'owner': 'a', 'ttl': 0},
                                 {'owner': 'a', 'wait': 591}, {'owner': 'b', 'ttl': True}])
def test_bad_lock_args(api, body):
    api.call('/lock/acquire', body, status=400)
    assert api.call('/lock')['owner'] is None


def test_directory_guard(board):
    with claim_directory(board):
        with pytest.raises(RuntimeError):
            claim_directory(board)
    with claim_directory(board):
        pass


def test_boards_cannot_share_a_listening_port():
    with server.TwinHTTPServer(('127.0.0.1', 0), server.Handler) as first:
        with pytest.raises(SystemExit, match='找不到空闲端口'):
            with server.bind(first.server_port):
                pytest.fail('two boards bound to the same port')


def test_real_server_and_cli(board, tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), PT_BOARD=str(board))
    env.pop('PT_LOCK_TOKEN', None)
    cmd = [sys.executable, '-B', '-I', str(ROOT / 'pcbtwin/core/server.py'), str(board)]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf8')
    client = None
    try:
        reg = tmp_path / '.pcb-twin/instances/demo.json'
        deadline = time.monotonic() + 20.0
        while not reg.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(proc.stdout.read())
            time.sleep(.05)
        if not reg.exists():
            if proc.poll() is None:
                proc.kill()
            out = proc.communicate(timeout=5)[0]
            pytest.fail(f'server did not write registry {reg} within 20s (rc={proc.returncode}): {out}')
        entry = json.loads(reg.read_text(encoding='utf8'))
        assert entry['pid'] == proc.pid
        client = Client(entry['port'])
        other = subprocess.run(cmd, env=env, capture_output=True, timeout=15)
        assert other.returncode != 0 and entry['url'].encode() in other.stderr
        health = client.call('/health')
        assert health['pid'] == proc.pid and health['write_lock']
        cli = [sys.executable, '-B', '-m', 'pcbtwin', 'pt']

        def pt(*args, token=None, status=0):
            r = subprocess.run(cli + list(args), cwd=ROOT, capture_output=True,
                               env=env if token is None else dict(env, PT_LOCK_TOKEN=token),
                               encoding='utf8', timeout=15)
            if r.returncode != status:
                lookup = subprocess.run([sys.executable, '-B', '-I', str(ROOT / 'pcbtwin/core/twin_ctl.py'), 'list'],
                                        env=env, capture_output=True, encoding='utf8', timeout=15)
                pytest.fail(f'{r.returncode}: {r.stdout} {r.stderr} / {lookup.stdout} {lookup.stderr}')
            return r.stdout

        token = json.loads(pt('lock', 'acquire', 'manual'))['token']
        assert json.loads(pt('lock', 'status'))['owner'] == 'manual'
        assert json.loads(pt('tr', 'work', 'A', 'TOP', '.15', '0,0', '1,0', status=1))['http'] == 423
        pt('new', 'trial', 'A', token=token)
        assert client.call('/route?sc=trial')['replace_nets'] == ['A']
        pt('lock', 'renew', token=token)
        pt('lock', 'release', token=token)
        child = ("import subprocess,sys,time; time.sleep(1.4); "
                 "subprocess.check_call([sys.executable,'-B','-m','pcbtwin','pt','tr','work',"
                 "'A','TOP','.15','0,0','2,0'])")
        pt('lock', 'run', 'wrapped', '--ttl', '1', '--', sys.executable, '-c', child)
        assert len(client.call('/route')['tracks']) == 1
        assert client.call('/lock')['owner'] is None
        pt('lock', 'run', 'failed', '--', sys.executable, '-c', 'raise SystemExit(7)', status=7)
        assert client.call('/lock')['owner'] is None
    finally:
        if client and proc.poll() is None:
            try:
                if client.call('/health')['pid'] == proc.pid:
                    client.call('/shutdown', {})
            except OSError:
                pass  # The child exited between poll and shutdown.
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
