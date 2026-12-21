'''PCB 布线孪生服务（纯标准库）：网页展示板子和网络分类、收用户请求；判断和布线由等待中的 agent 会话做。
python -I server.py <板目录> [--port N] [--name 实例名]
- 前端包含 app.js/index.html/style.css/view3d.js + twin-ext.js（网络树、4 级审签、对话面板）。
  twin-core 前端要的数据格式由这里转换：/data/*（board.json、modules.json、bodies.json、mesh）、/api/scenarios、
  /api/scenario/<方案>[/design[/check|/poured|/<操作>]|/metrics|/route]、/api/events?sc=<方案>。
- 端口：给了 --port 就用它，否则从 8796 往上找空闲端口（跳过 8793/8794/8795，都占了就绑 0 让系统给）。
- 登记：绑定成功后写 ~/.pcb-twin/instances/<实例名>.json（name/port/pid/project/board/board_dir/started），退出删掉。
  实例名默认 = 板名；同名登记还活着（pid 在）就用 <板名>-<端口>。
- 数据：<板目录>/board.json（tools/build_board.py 生成）、webdata/（twin-core 的 modules/bodies/mesh）、
  nets.json（分类，网页改了直接写回，带 by=user 和 prev）、scenarios/<方案>.json（走线，route 字段格式同 twin-core rdesign，默认方案 work）、
  state/events.jsonl（说明、请求、方案、评审的记录，重开网页能看到历史）。
接口见 README.md。
'''
import argparse
import atexit
import collections
import datetime
import hashlib
import json
import mimetypes
import os
import re
import select
import shutil
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

H = os.path.dirname(os.path.abspath(__file__))
if __package__:
    from . import route_check as RC, route_store as RS, twin_ctl
    from .write_lock import BoardLock, LockError, claim_directory
else:
    sys.path.insert(0, H)  # python -I server.py
    import route_check as RC
    import route_store as RS
    import twin_ctl
    from write_lock import BoardLock, LockError, claim_directory

WEB = os.path.join(os.path.dirname(H), 'web')
LOCK_HEADER = 'X-PCBTwin-Lock'
REG_DIR = os.path.join(os.path.expanduser('~'), '.pcb-twin', 'instances')
AVOID = {8793, 8794, 8795}          # 已有的三个孪生，绝不占
PORT0 = 8796
WAIT_MAX = 590                       # 长轮询服务端上限（agent 端默认 570）
SHOT_EXT = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg'}
SCEN_RE = re.compile(r'^[\w\-.一-鿿]{1,64}$')
DEFAULT_SC = 'work'
mimetypes.add_type('application/javascript', '.js')     # Windows 注册表有时把 .js 配成 text/plain，模块脚本会被拒


def route_etag(design):
    data = json.dumps(design, sort_keys=True, separators=(',', ':')).encode()
    return '"' + hashlib.sha256(data).hexdigest() + '"'


def now():
    return datetime.datetime.now().isoformat(timespec='seconds')


def jload(p, default=None):
    try:
        return json.load(open(p, encoding='utf-8'))
    except (OSError, ValueError):
        return default


def jsave(p, obj):
    tmp = p + '.tmp'
    json.dump(obj, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def pid_alive(pid):
    if not pid:
        return False
    if os.name == 'nt':
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259            # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


class BadRequest(Exception):
    '''请求体不对（不是 JSON、不是对象、缺字段）：回 400。'''


def utf8_console():
    '''python -I 忽略 PYTHONIOENCODING，Windows 下 stdout 默认 GBK：统一改成 UTF-8（Claude Code 按 UTF-8 读）。'''
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding='utf-8')
        except (AttributeError, ValueError):
            pass


def _peer_gone(conn):
    '''长轮询期间看一眼 socket：对端关了就返回 True（可读且读到 0 字节）。'''
    try:
        r, _, _ = select.select([conn], [], [], 0)
        if not r:
            return False
        return conn.recv(1, socket.MSG_PEEK) == b''
    except (OSError, ValueError):
        return True


class Twin:
    '''一块板的全部运行状态。可变状态都在 self.cv 这把锁下改。'''

    def __init__(self, bdir):
        self.bdir = os.path.abspath(bdir)
        self.cfg = jload(os.path.join(self.bdir, 'twin.json'), {}) or {}
        self.name = self.cfg.get('name') or os.path.basename(self.bdir)
        self.board_path = os.path.join(self.bdir, 'board.json')
        self.nets_path = os.path.join(self.bdir, 'nets.json')
        self.facts_path = os.path.join(self.bdir, 'netfacts.json')
        self.webdata = os.path.join(self.bdir, 'webdata')
        self.scen_dir = os.path.join(self.bdir, 'scenarios')
        os.makedirs(self.scen_dir, exist_ok=True)
        os.makedirs(os.path.join(self.bdir, 'state'), exist_ok=True)
        if not os.path.exists(self.scen_path(DEFAULT_SC)):
            RS.save(self.scen_path(DEFAULT_SC), {'name': DEFAULT_SC, 'route': RS.empty_design()})
        self.log_path = os.path.join(self.bdir, 'state', 'events.jsonl')
        self.board = jload(self.board_path)
        if self.board is None:
            sys.exit(f'没有 {self.board_path}，先跑 python -I tools/build_board.py {self.bdir}')
        self.cv = threading.Condition()
        self.writer = BoardLock(self.cv)
        self.seq = 0
        self.events = collections.deque(maxlen=2000)        # (seq, type, obj)：SSE 补发和 /api/log 用
        self.queue = []                                     # 待领取的请求（用户请求 + 评审意见）
        self.items = {}                                     # id -> 请求/方案/评审（含状态）
        self.nid = collections.Counter()
        self.waiter = None                                  # 正在长轮询的 agent：{'since'}
        self.cancel = False
        self.agent_seen = 0.0                               # agent 最近一次调用 agent 接口的时间
        self.agent_busy = None                              # agent 领走、还没交方案的请求 id
        self.stopping = False
        self.ck_cache = {}                                  # 方案名 -> (mtime, check 结果)
        self._replay()

    # ---------- 方案文件 ----------
    def scen_path(self, n):
        return os.path.join(self.scen_dir, n + '.json')

    def scen_names(self):
        return sorted((f[:-5] for f in os.listdir(self.scen_dir) if f.endswith('.json')),
                      key=lambda n: -os.path.getmtime(self.scen_path(n)))

    def scen_mtime(self, n):
        if n == 'snapshot':
            return self.board.get('mtime', 0)
        p = self.scen_path(n)
        return os.path.getmtime(p) if os.path.exists(p) else 0

    def design(self, n):
        '''snapshot = AD 当前（只读，设计为空，铜都在 board.json 里）；其余读 scenarios/<n>.json 的 route。'''
        if n == 'snapshot':
            return RS.empty_design()
        return RS.design_of(self.read_scenario(n))

    def read_scenario(self, n):
        # Only serialize file access, not the reader's analysis. On Windows an
        # open reader can otherwise prevent os.replace during a concurrent edit.
        with self.cv:
            p = self.scen_path(n)
            if not os.path.exists(p):
                raise KeyError(f'没有方案 {n}')
            return RS.load(p)

    def check(self, n):
        with self.cv:
            mt = self.scen_mtime(n)
            c = self.ck_cache.get(n)
            if c and c[0] == mt:
                return c[1]
            design = self.design(n)
        ck = RC.check(self.board, design)
        with self.cv:
            stale = mt != self.scen_mtime(n)
            ck.update(mtime=mt, stale=stale)
            if not stale:
                self.ck_cache[n] = (mt, ck)
        return ck

    # ---------- 事件 ----------
    def _replay(self):
        '''重启后从 events.jsonl 恢复历史和未领取的队列（不恢复“正在等待”这类连接状态）。'''
        if not os.path.exists(self.log_path):
            return
        for ln in open(self.log_path, encoding='utf-8'):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            self.seq = max(self.seq, e['seq'])
            self.events.append((e['seq'], e['type'], e['data']))
            d = e['data']
            if e['type'] in ('request', 'proposal', 'review') and 'id' in d:
                self.items[d['id']] = dict(d)
                self.nid[d['id'][0]] = max(self.nid[d['id'][0]], int(d['id'][1:]))
            if e['type'] == 'taken' and d.get('id') in self.items:
                self.items[d['id']]['state'] = 'taken'
            if e['type'] == 'review' and d.get('proposal') in self.items:
                self.items[d['proposal']]['state'] = d['verdict']
        self.queue = [it for it in self.items.values() if it.get('kind') in ('request', 'review') and it.get('state') == 'queued']

    def emit(self, typ, data, persist=True):
        '''发一条事件：进内存环、（可选）写 events.jsonl；SSE 循环按序号取。'''
        with self.cv:
            self.seq += 1
            e = {'seq': self.seq, 'type': typ, 'time': now(), 'data': data}
            self.events.append((self.seq, typ, data))
            if persist:
                with open(self.log_path, 'a', encoding='utf-8') as fh:
                    fh.write(json.dumps(e, ensure_ascii=False) + '\n')
            self.cv.notify_all()
            return self.seq

    def new_id(self, p):
        self.nid[p] += 1
        return f'{p}{self.nid[p]}'

    # ---------- agent 状态 ----------
    def status(self):
        with self.cv:
            if self.waiter:
                st = 'waiting'
            elif self.agent_busy:
                st = 'working'
            elif time.time() - self.agent_seen < 120:
                st = 'connected'
            else:
                st = 'disconnected'
            return {'state': st, 'waiting_since': self.waiter['since'] if self.waiter else None,
                    'busy_with': self.agent_busy, 'last_seen': self.agent_seen or None, 'queued': len(self.queue)}

    def push_status(self):
        self.emit('agent', self.status(), persist=False)

    # ---------- 请求队列 ----------
    def add_request(self, nets, text):
        with self.cv:
            rid = self.new_id('r')
            it = {'id': rid, 'kind': 'request', 'nets': nets, 'text': text, 'time': now(), 'state': 'queued'}
            self.items[rid] = it
            self.queue.append(it)
        self.emit('request', it)
        self.push_status()
        return it

    def wait(self, timeout, conn):
        '''agent 长轮询：同一时间只许一个。返回 (结果, 条目)，结果 = ok / timeout / cancel / busy / gone。'''
        with self.cv:
            if self.waiter is not None:
                return 'busy', None
            self.waiter = {'since': now()}
            self.cancel = False
            self.agent_seen = time.time()
        self.push_status()
        end = time.time() + timeout
        res = ('timeout', None)
        try:
            while True:
                with self.cv:
                    if self.queue:
                        it = self.queue.pop(0)
                        it['state'] = 'taken'
                        it['taken'] = now()
                        if it['kind'] == 'request':
                            self.agent_busy = it['id']
                        res = ('ok', it)
                        break
                    if self.cancel or self.stopping:
                        res = ('cancel', None)
                        break
                    left = end - time.time()
                    if left <= 0:
                        break
                    self.cv.wait(min(1.0, left))
                if _peer_gone(conn):          # agent 那头断了（Ctrl+C、会话结束）：别把请求发给死连接
                    res = ('gone', None)
                    break
        finally:
            with self.cv:
                self.waiter = None
                self.cancel = False
                self.agent_seen = time.time()
        if res[0] == 'ok':
            self.emit('taken', {'id': res[1]['id'], 'kind': res[1]['kind']})
        self.push_status()
        return res

    def stop_wait(self):
        with self.cv:
            had = self.waiter is not None
            self.cancel = had
            self.cv.notify_all()
        return had

    def touch(self):
        with self.cv:
            self.agent_seen = time.time()

    # ---------- 方案、评审 ----------
    def add_proposal(self, d):
        with self.cv:
            pid = self.new_id('p')
            it = {'id': pid, 'kind': 'proposal', 'name': d.get('name') or pid, 'metrics': d.get('metrics') or {},
                  'text': d.get('text', ''), 'shot': d.get('shot') or d.get('screenshot') or '',
                  'scenario': d.get('scenario') or DEFAULT_SC, 'request': d.get('request') or self.agent_busy,
                  'time': now(), 'state': 'open'}
            self.items[pid] = it
            self.agent_busy = None
            self.agent_seen = time.time()
        self.emit('proposal', it)
        self.push_status()
        return it

    def review(self, pid, verdict, comment):
        with self.cv:
            p = self.items.get(pid)
            if not p or p['kind'] != 'proposal':
                raise KeyError(f'没有方案 {pid}')
            p['state'] = verdict
            rid = self.new_id('v')
            it = {'id': rid, 'kind': 'review', 'proposal': pid, 'proposal_name': p['name'], 'verdict': verdict,
                  'comment': comment, 'time': now(), 'state': 'queued'}
            self.items[rid] = it
            self.queue.append(it)        # 评审也排进队列：等待中的 agent 会领到它
        self.emit('review', it)
        self.push_status()
        return it

    # ---------- 分类 ----------
    def nets_doc(self):
        return jload(self.nets_path, {'nets': {}})

    def set_net(self, net, d):
        with self.cv:
            doc = self.nets_doc()
            if net not in self.board['nets'] and net not in doc['nets']:
                raise KeyError(f'没有这个网 {net}')
            old = doc['nets'].get(net, {})
            new = dict(old)
            for k in ('cat', 'group', 'why', 'conf'):
                if d.get(k) is not None:
                    new[k] = d[k]
            if new == old:
                return old
            new['by'] = 'user'
            new['edited'] = now()
            if 'prev' not in old:                # 记下 agent 原来的分类，只记第一次
                new['prev'] = {k: old.get(k) for k in ('cat', 'group', 'why', 'conf')}
            doc['nets'][net] = new
            jsave(self.nets_path, doc)
        self.emit('net', {'net': net, 'cls': new})
        return new

    # ---------- 走线 ----------
    def copy_scenario(self, src, dest, token, nets):
        with self.cv:
            self.writer.require(token, allow_single=True)
            if not SCEN_RE.fullmatch(dest) or dest == 'snapshot' or os.path.exists(self.scen_path(dest)):
                raise BadRequest(f'方案名 {dest} 不能用（已存在或含非法字符）')
            route = self.design(src)
            if nets:
                if not isinstance(nets, list) or not all(isinstance(n, str) for n in nets):
                    raise BadRequest('replace_nets 需提供网名列表')
                route['replace_nets'] = sorted(set(nets))
            RS.save(self.scen_path(dest), {'name': dest, 'route': route})
            return route.get('replace_nets', [])

    def route_op(self, op, d, sc=DEFAULT_SC, *, token=None, if_match=None):
        '''走线操作（twin-core rdesign 同名操作）：track / via / delete / delete_net / set_pts / replace。'''
        if sc == 'snapshot':
            raise ValueError('snapshot 是 AD 当前状态，只读')
        if not isinstance(d, dict):
            raise BadRequest('请求体要是 JSON 对象')
        if not SCEN_RE.fullmatch(sc):
            raise BadRequest('方案名无效')
        with self.cv:
            self.writer.require(token, allow_single=op != 'replace')
            p = self.scen_path(sc)
            s = RS.load(p)
            if op == 'replace' and not if_match:
                raise LockError(428, '整份替换需要先读取方案并携带 If-Match')
            if if_match is not None and if_match != route_etag(RS.design_of(s)):
                raise LockError(412, '方案已变化，请重新读取并核对修改')
            s.setdefault('name', sc)
            if op == 'track':
                r = RS.add_track(self.board, s, d['net'], d['layer'], d['pts'], d.get('w'))
            elif op == 'via':
                r = RS.add_via(self.board, s, d['net'], d['x'], d['y'], d.get('d'), d.get('h'))
            elif op == 'region':
                r = RS.add_region(self.board, s, d['net'], d['layer'], d['pts'])
            elif op == 'delete':
                r = {'deleted': RS.delete(s, d['ids'])}
            elif op == 'delete_net':
                r = {'deleted': RS.delete_net(s, d['net'])}
            elif op == 'set_pts':
                r = RS.set_pts(self.board, s, d['id'], d['pts'])
            elif op == 'replace_nets':  # 声明这些网在方案里重画：检查和网页都不再计 AD 原来的线和孔
                RS.design_of(s)['replace_nets'] = sorted(set(d.get('nets') or []))
                r = {'replace_nets': RS.design_of(s)['replace_nets']}
            elif op == 'drop_ad':      # 只拆 AD 原有的部分对象：{"tracks":[下标],"arcs":[..],"vias":[..]}，add=True 追加
                dd = RS.design_of(s).setdefault('drop_ad', {'tracks': [], 'arcs': [], 'vias': [], 'regions': []})
                for k in ('tracks', 'arcs', 'vias', 'regions'):
                    cur = set(dd.get(k, [])) if d.get('add', True) else set()
                    dd[k] = sorted(cur | set(int(i) for i in d.get(k, [])))
                r = {'drop_ad': {k: len(v) for k, v in dd.items()}}
            elif op == 'replace':      # 整份替换（agent 离线算好一次推上来）
                route = d.get('route', d)
                if not isinstance(route, dict):
                    raise BadRequest('route 要是 JSON 对象')
                for k, v in RS.empty_design().items():
                    route.setdefault(k, v)
                s['route'] = route
                r = RS.summary(s)
            else:
                raise LookupError(op)
            summ = RS.summary(s)
            RS.save(p, s)
            self.ck_cache.pop(sc, None)
            self.emit('route', {'scenario': sc, 'op': op, 'summary': summ, 'by': self.writer.owner or d.get('by', '')}, persist=False)
        return r


class Handler(BaseHTTPRequestHandler):
    T = None                 # Twin
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *a):
        pass

    def end_headers(self):    # 静态页面每次都向服务端确认，改了 app.js 浏览器不会用旧的（同 twin-core）
        if not self.path.startswith('/api/'):
            self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

    def js(self, obj, code=200, *, etag=None):
        b = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        if etag is not None:
            self.send_header('ETag', etag)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        '''请求体 JSON。先按 UTF-8 解；Windows 控制台里 curl 直接带中文发的是 GBK，退回 GB18030 再解。'''
        n = int(self.headers.get('Content-Length') or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            s = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            s = raw.decode('gb18030', 'replace')
        try:
            d = json.loads(s)
        except ValueError as e:
            raise BadRequest(f'请求体不是 JSON：{e}')
        if not isinstance(d, dict):
            raise BadRequest('请求体要是 JSON 对象')
        return d

    def file(self, p, ctype=None):
        try:
            b = open(p, 'rb').read()
        except OSError:
            return self.js({'error': 'not found'}, 404)
        self.send_response(200)
        self.send_header('Content-Type', ctype or mimetypes.guess_type(p)[0] or 'application/octet-stream')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    # ---------- SSE（写法照 autolab/twin/server.py 的 /api/events）----------
    def events(self, sc, last):
        '''两种订阅，同一个循环：
        ?sc=<方案>：twin-core 前端用。方案文件 mtime 变了推 scenario，再推 check（检查是同步算的，取的时候就是新的）。
        不带 sc：twin-ext 用。按序号推事件总线（say/request/taken/proposal/review/net/route/agent/server），
                 带 Last-Event-ID 或 ?since= 重连时补发漏掉的。15 s 一个注释心跳。'''
        T = self.T
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()
        self.close_connection = True

        def send(typ, obj, seq=None):
            head = f'id: {seq}\n' if seq is not None else ''
            self.wfile.write(f'{head}event: {typ}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n'.encode('utf-8'))
        last_lock = None
        last_mt, cur, t_ping = None, (T.seq if last is None else last), time.time()
        try:
            if sc:
                last_mt = T.scen_mtime(sc)
                send('hello', {'sc': sc, 'mtime': last_mt})
            else:
                send('hello', {'seq': T.seq, 'status': T.status(), 'port': SERVER_INFO.get('port'), 'web': web_version()}, T.seq)
            self.wfile.flush()
            while not T.stopping:
                wrote = False
                if sc:
                    mt = T.scen_mtime(sc)
                    if mt != last_mt:
                        last_mt = mt
                        send('scenario', {'mtime': mt})
                        send('check', {'mtime': mt, 'sec': 0, 'stale': False})
                        wrote = True
                else:
                    lock = T.writer.status()
                    if lock != last_lock:
                        send('write_lock', lock)
                        last_lock = lock
                        wrote = True
                    new = [e for e in list(T.events) if e[0] > cur]
                    for seq, typ, obj in new:
                        send(typ, obj, seq)
                        cur = seq
                        wrote = True
                if not sc:
                    wv = web_version()
                    if wv != getattr(self, '_wv', wv):
                        send('hello', {'seq': T.seq, 'status': T.status(), 'port': SERVER_INFO.get('port'), 'web': wv}, T.seq)
                        wrote = True
                    self._wv = wv
                if wrote:
                    self.wfile.flush()
                    t_ping = time.time()
                elif time.time() - t_ping > 15:
                    self.wfile.write(b': ping\n\n')
                    self.wfile.flush()
                    t_ping = time.time()
                time.sleep(0.5 if sc else 0.25)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def write_lock(self, method, seg):
        T = self.T
        if method == 'GET' and len(seg) == 1:
            return self.js(T.writer.status())
        if method != 'POST' or len(seg) != 2:
            return self.js({'error': 'not found'}, 404)
        d = self.body()
        token = self.headers.get(LOCK_HEADER)
        if seg[1] == 'acquire':
            if token is not None:
                raise LockError(409, '请勿重复取锁，持锁期间使用 renew 续期')
            result = T.writer.acquire(d.get('owner'), d.get('ttl', 120), d.get('wait', 0),
                                      lambda: _peer_gone(self.connection), lambda: T.stopping)
            return self.js(result)
        if seg[1] == 'renew':
            return self.js(T.writer.renew(token))
        if seg[1] == 'release':
            return self.js(T.writer.release(token))
        return self.js({'error': 'not found'}, 404)

    def get_design(self, name):
        design = self.T.design(name)
        return self.js(design, etag=route_etag(design))

    def edit_design(self, name, op):
        try:
            result = self.T.route_op(op, self.body(), name, token=self.headers.get(LOCK_HEADER),
                                     if_match=self.headers.get('If-Match'))
        except KeyError as e:
            raise BadRequest(f'缺少字段或对象：{e}') from e
        except LookupError:
            return self.js({'error': 'unknown op'}, 404)
        except (ValueError, TypeError) as e:
            raise BadRequest(str(e)) from e
        return self.js({'ok': True, 'result': result})

    # ---------- 前端方案接口 ----------
    def scenario(self, method, seg, q):
        T = self.T
        n = seg[1] if len(seg) > 1 else ''
        if not SCEN_RE.match(n):
            return self.js({'error': 'bad scenario name'}, 400)
        rest = seg[2:]
        if n != 'snapshot' and not os.path.exists(T.scen_path(n)) and not (method == 'POST' and rest == ['copy']):
            return self.js({'error': f'没有方案 {n}'}, 404)
        if method == 'GET' and not rest:
            s = T.read_scenario(n) if n != 'snapshot' else {}
            return self.js({'name': n, 'placements': {}, 'skeleton': s.get('skeleton'), 'readonly': n == 'snapshot',
                            'mtime': T.scen_mtime(n)})
        if method == 'GET' and rest == ['metrics']:
            return self.js(RC.metrics(T.check(n)))
        if method == 'GET' and rest == ['route']:          # 试布线（Freerouting）这里不做：前端显示“未试布”
            return self.js({'state': 'none'})
        if method == 'GET' and rest == ['export']:
            return self.js({'note': '这块板不摆件，没有挪件清单；走线在 /api/scenario/%s/design' % n})
        if method == 'POST' and rest == ['tryroute']:
            return self.js({'ok': False, 'error': '这块板的布线由 agent 做，网页不跑自动布线。请在右侧对话框里提要求。'})
        if method == 'POST' and rest in (['move'], ['flip']):
            return self.js({'error': '这块板只做布线，不挪件（器件位置以 PcbDoc 为准）'})
        if method == 'POST' and rest == ['copy']:
            d = self.body()
            to = (d.get('to') or '').strip()
            nets = T.copy_scenario(n, to, self.headers.get(LOCK_HEADER), d.get('replace_nets'))
            return self.js({'ok': True, 'name': to, 'replace_nets': nets})
        if rest[:1] == ['design']:
            op = rest[1] if len(rest) > 1 else ''
            if method == 'GET' and op == '':
                return self.get_design(n)
            if method == 'GET' and op == 'check':
                return self.js(T.check(n))
            if method == 'GET' and op == 'export_ad':       # 写回 AD 的清单（mil、AD 层名）；?nets=a,b 只出这些网
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                nets = [x for x in (q.get('nets', [''])[0]).split(',') if x] or None
                return self.js(RS.export_ad(T.board, {'route': T.design(n)}, nets))
            if method == 'GET' and op == 'poured':          # 不在这里算铺铜；方案旁边有 <方案>.pour（孪生里算好的铜形）就直接给
                pf = T.scen_path(n)[:-5] + '.pour'
                if os.path.exists(pf):
                    return self.js({'pours': json.load(open(pf, encoding='utf-8')).get('pours', []), 'stale': False})
                return self.js({'pours': [], 'stale': False})
            if method == 'POST' and op:
                return self.edit_design(n, op)
        return self.js({'error': 'not found'}, 404)

    # ---------- 路由 ----------
    def route(self, method):
        T = self.T
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        path = urllib.parse.unquote(u.path)
        if not path.startswith('/api/'):
            if method != 'GET':
                return self.js({'error': 'bad method'}, 405)
            if path == '/data/board.json':
                return self.file(T.board_path, 'application/json; charset=utf-8')
            if path.startswith('/data/'):                   # twin-core 的 modules.json / bodies.json / mesh/*.bin
                p = os.path.normpath(os.path.join(T.webdata, path[6:]))
                if not p.startswith(T.webdata):
                    return self.js({'error': 'forbidden'}, 403)
                return self.file(p)
            p = os.path.normpath(os.path.join(WEB, path.lstrip('/') or 'index.html'))
            if not p.startswith(WEB):
                return self.js({'error': 'forbidden'}, 403)
            return self.file(p)
        seg = path[5:].split('/')
        key = (method, seg[0])
        if seg[0] == 'lock':
            return self.write_lock(method, seg)
        if key == ('GET', 'health'):
            return self.js(dict(SERVER_INFO, ok=True, agent=T.status()['state'], write_lock=True))
        if key == ('GET', 'board'):
            return self.file(T.board_path, 'application/json; charset=utf-8')
        if key == ('GET', 'facts'):
            return self.file(T.facts_path, 'application/json; charset=utf-8')
        if key == ('GET', 'nets') and len(seg) == 1:
            return self.js(T.nets_doc())
        if key == ('PUT', 'nets') and len(seg) == 2:
            try:
                return self.js({'ok': True, 'net': seg[1], 'cls': T.set_net(seg[1], self.body())})
            except KeyError as e:
                return self.js({'error': str(e)}, 404)
        if key == ('GET', 'events'):
            last = self.headers.get('Last-Event-ID') or q.get('since')
            return self.events(q.get('sc'), int(last) if last and last.isdigit() else None)
        if key == ('GET', 'log'):        # 历史（网页刚打开时取；since= 只取之后的）
            since = int(q.get('since', 0))
            return self.js({'seq': T.seq, 'events': [{'seq': s, 'type': t, 'data': d} for s, t, d in T.events if s > since]})
        if key == ('GET', 'scenarios'):
            rows = [{'name': n, 'mtime': T.scen_mtime(n)} for n in T.scen_names()] + [{'name': 'snapshot', 'mtime': 0}]
            return self.js(rows if q.get('full') else [r['name'] for r in rows])
        if seg[0] == 'scenario':
            return self.scenario(method, seg, q)
        if key == ('POST', 'request'):
            d = self.body()
            text = (d.get('text') or '').strip()
            nets = [n for n in d.get('nets') or [] if isinstance(n, str)]
            if not text and not nets:
                return self.js({'error': '要求和网至少给一个'}, 400)
            return self.js({'ok': True, 'request': T.add_request(nets, text)})
        if key == ('GET', 'requests'):
            return self.js({'items': list(T.items.values()), 'queued': [it['id'] for it in T.queue]})
        if key == ('GET', 'shot'):       # 方案截图：只给登记在方案里的图片路径
            it = T.items.get(q.get('id', ''))
            p = it and it.get('shot')
            if not p or os.path.splitext(p)[1].lower() not in SHOT_EXT:
                return self.js({'error': 'no shot'}, 404)
            if not os.path.isabs(p):        # 相对路径：先找板目录，再找 pcbtwin 根目录（shots/ 在根目录）
                p = next((c for c in (os.path.join(T.bdir, p), os.path.join(H, p)) if os.path.exists(c)), os.path.join(T.bdir, p))
            return self.file(p)
        if key == ('POST', 'review'):
            d = self.body()
            raw = d.get('verdict') or d.get('action') or ('accept' if d.get('accept') else 'reject' if d.get('reject') else '')
            v = {'accept': 'accept', 'reject': 'reject', '接受': 'accept', '退回': 'reject'}.get(raw)
            if not v:
                return self.js({'error': 'verdict 要 accept 或 reject'}, 400)
            try:
                return self.js({'ok': True, 'review': T.review(d.get('proposal', ''), v, d.get('comment', ''))})
            except KeyError as e:
                return self.js({'error': str(e)}, 404)
        if seg[0] == 'agent' and len(seg) == 2:
            return self.agent(method, seg[1], q)
        if seg[0] == 'route':            # 默认方案 work 的走线（= /api/scenario/work/design），给 agent 用的短路径
            sc = q.get('sc', DEFAULT_SC)
            if not SCEN_RE.fullmatch(sc):
                raise BadRequest('方案名无效')
            if method == 'GET' and len(seg) == 1:
                return self.get_design(sc)
            if method in ('PUT', 'POST') and len(seg) <= 2:
                op = seg[1] if len(seg) == 2 else 'replace'
                return self.edit_design(sc, op)
        if key == ('POST', 'shutdown'):   # twin_ctl stop 先走这个，体面退出（删登记）
            if self.client_address[0] not in ('127.0.0.1', '::1'):
                return self.js({'error': 'forbidden'}, 403)
            self.js({'ok': True, 'pid': os.getpid()})
            threading.Thread(target=shutdown, daemon=True).start()
            return
        return self.js({'error': 'not found', 'path': path}, 404)

    def agent(self, method, op, q):
        T = self.T
        if (method, op) == ('GET', 'status'):
            return self.js(T.status())
        if (method, op) == ('GET', 'wait'):
            timeout = max(1.0, min(float(q.get('timeout', 570)), WAIT_MAX))
            r, it = T.wait(timeout, self.connection)
            if r == 'ok':
                return self.js({'ok': True, 'item': it})
            if r == 'busy':
                return self.js({'error': '已有 agent 在等待', 'status': T.status()}, 409)
            if r == 'gone':
                self.close_connection = True
                return
            return self.js({'ok': True, 'item': None, 'reason': r})
        if (method, op) == ('POST', 'cancel'):      # 网页“停止等待”
            return self.js({'ok': True, 'had_waiter': T.stop_wait()})
        if (method, op) == ('POST', 'say'):
            d = self.body()
            text = (d.get('text') or '').strip()
            if not text:
                return self.js({'error': 'text 为空'}, 400)
            T.touch()
            seq = T.emit('say', {'text': text, 'request': d.get('request') or T.agent_busy, 'time': now()})
            return self.js({'ok': True, 'seq': seq})
        if (method, op) == ('POST', 'proposal'):
            return self.js({'ok': True, 'proposal': T.add_proposal(self.body())})
        if (method, op) == ('POST', 'done'):        # agent 明说这条请求做完了（不交方案也能清掉“工作中”）
            with T.cv:
                T.agent_busy = None
                T.agent_seen = time.time()
            T.push_status()
            return self.js({'ok': True})
        return self.js({'error': 'not found'}, 404)

    def handle_any(self, method):
        try:
            self.route(method)
        except (ConnectionError, BrokenPipeError):
            pass
        except LockError as e:
            self.js({'ok': False, 'error': str(e), 'lock': self.T.writer.status()}, e.status)
        except BadRequest as e:
            self.js({'error': str(e)}, 400)
        except KeyError as e:
            self.js({'error': f'缺字段或找不到：{e}'}, 400)
        except Exception:
            tb = traceback.format_exc()
            print(tb, flush=True)
            try:
                self.js({'error': tb[-800:]}, 500)
            except OSError:
                pass

    def do_GET(self):
        self.handle_any('GET')

    def do_POST(self):
        self.handle_any('POST')

    def do_PUT(self):
        self.handle_any('PUT')


SERVER_INFO = {}


def web_version():
    """前端文件的版本号（最新修改时间）。网页连上 SSE 时对比，前端改过就自己刷新，不用用户按 F5。"""
    try:
        return int(max(os.path.getmtime(os.path.join(WEB, f)) for f in os.listdir(WEB) if f.endswith(('.js', '.css', '.html'))))
    except (OSError, ValueError):
        return 0
HTTPD = None
TWIN = None


class TwinHTTPServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR can deliver requests to either of two active boards.
    if os.name == 'nt':
        allow_reuse_address = False

        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()


def bind(port):
    '''给了端口就只试它；否则 8796 起往上找，跳过 AVOID，最后绑 0。'''
    cands = [port] if port else [p for p in range(PORT0, PORT0 + 100) if p not in AVOID] + [0]
    last = None
    for p in cands:
        try:
            s = TwinHTTPServer(('127.0.0.1', p), Handler)
        except OSError as e:
            last = e
            continue
        if s.server_address[1] in AVOID:     # 绑 0 碰巧给了这三个之一：换
            s.server_close()
            continue
        return s
    raise SystemExit(f'找不到空闲端口：{last}')


def reg_path():
    return os.path.join(REG_DIR, SERVER_INFO['name'] + '.json')


def unregister():
    p = SERVER_INFO.get('name') and reg_path()
    if p and os.path.exists(p) and jload(p, {}).get('pid') == os.getpid():     # 只删自己的登记
        os.remove(p)


def shutdown(*_):
    if TWIN:
        TWIN.stopping = True
        with TWIN.cv:
            TWIN.cv.notify_all()
    unregister()
    if HTTPD:
        HTTPD.shutdown()


def main():
    global HTTPD, TWIN
    utf8_console()
    ap = argparse.ArgumentParser()
    ap.add_argument('board_dir')
    ap.add_argument('--port', type=int, default=0)
    ap.add_argument('--name', default='')
    a = ap.parse_args()
    # A second service would otherwise have an independent in-memory writer.
    for entry in twin_ctl.find(a.board_dir):
        if twin_ctl.health(entry):
            sys.exit(f"该板已有服务，请复用 {entry['url']}")
    try:
        guard = claim_directory(a.board_dir)
    except RuntimeError as e:
        sys.exit(str(e))
    atexit.register(guard.close)
    TWIN = Twin(a.board_dir)
    Handler.T = TWIN
    HTTPD = bind(a.port)
    HTTPD.daemon_threads = True
    port = HTTPD.server_address[1]
    os.makedirs(REG_DIR, exist_ok=True)
    name = a.name or TWIN.name
    other = jload(os.path.join(REG_DIR, name + '.json'), {})
    if other and other.get('pid') != os.getpid() and pid_alive(other.get('pid')):
        name = f'{name}-{port}'
    SERVER_INFO.update(name=name, port=port, pid=os.getpid(), project=TWIN.cfg.get('project', ''),
                       board=TWIN.name, title=TWIN.cfg.get('title', TWIN.name), board_dir=TWIN.bdir.replace('\\', '/'),
                       pcbdoc=TWIN.board.get('source', ''), started=now(), url=f'http://127.0.0.1:{port}/')
    jsave(reg_path(), SERVER_INFO)
    atexit.register(unregister)
    for sig in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), lambda *_: threading.Thread(target=shutdown, daemon=True).start())
    print(f'pcbtwin {name} http://127.0.0.1:{port}/  pid {os.getpid()}  登记 {reg_path()}', flush=True)
    TWIN.emit('server', {'text': f'服务启动，端口 {port}', 'port': port}, persist=False)
    try:
        HTTPD.serve_forever(poll_interval=0.5)
    finally:
        unregister()


if __name__ == '__main__':
    main()
