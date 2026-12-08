'''布线孪生实例管理（只按登记的 PID 管，绝不按进程名杀 python）。
python -I tools/twin_ctl.py start <板目录> [--port N]   已有同板目录的实例且 /api/health 通过就复用，否则后台启动新实例；打印端口
python -I tools/twin_ctl.py list [--prune]              列出登记的实例和健康状态（--prune 删掉进程已死的登记）
python -I tools/twin_ctl.py stop <实例名>               先请它自己退出（POST /api/shutdown），没退再按登记 PID 结束
python -I tools/twin_ctl.py url <板目录或实例名>        只打印 URL（给 agent_wait / curl 用），找不到退出码 1
登记目录：~/.pcb-twin/instances/<实例名>.json
'''
import json
import os
import subprocess
import sys
import time
import urllib.request

H = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(H)
REG_DIR = os.path.join(os.path.expanduser('~'), '.pcb-twin', 'instances')


def norm(p):
    return os.path.normcase(os.path.abspath(p)).replace('\\', '/')


def regs():
    out = []
    if os.path.isdir(REG_DIR):
        for f in sorted(os.listdir(REG_DIR)):
            if f.endswith('.json'):
                try:
                    r = json.load(open(os.path.join(REG_DIR, f), encoding='utf-8'))
                except (OSError, ValueError):
                    continue
                r['_file'] = os.path.join(REG_DIR, f)
                out.append(r)
    return out


def health(r, timeout=2.0):
    '''健康 = 端口能答 /api/health，且答的 pid 和登记一致（防止端口被别的进程接手）。'''
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{r['port']}/api/health", timeout=timeout) as f:
            h = json.loads(f.read().decode('utf-8'))
        return h if h.get('ok') and h.get('pid') == r.get('pid') else None
    except (OSError, ValueError):
        return None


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


def find(key):
    '''按实例名或板目录找登记。'''
    k = norm(key) if os.path.isdir(key) else None
    for r in regs():
        if r.get('name') == key or (k and norm(r.get('board_dir', '')) == k):
            yield r


def start(bdir, port=0):
    bdir = os.path.abspath(bdir)
    for r in find(bdir):
        if health(r):
            print(f"复用 {r['name']} 端口 {r['port']} pid {r['pid']} {r['url']}")
            return r
    if not os.path.exists(os.path.join(bdir, 'board.json')):
        sys.exit(f'{bdir} 没有 board.json，先跑 python -I tools/build_board.py {bdir}')
    os.makedirs(os.path.join(bdir, 'state'), exist_ok=True)
    log = open(os.path.join(bdir, 'state', 'server.log'), 'a', encoding='utf-8')
    cmd = [sys.executable, '-I', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'server.py'), bdir] + (['--port', str(port)] if port else [])
    kw = {}
    if os.name == 'nt':        # 脱离当前控制台、不开窗口：Claude Code 会话结束服务还在
        kw['creationflags'] = 0x00000200 | 0x08000000      # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        kw['start_new_session'] = True
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=ROOT, env=env, **kw)
    t0 = time.time()
    while time.time() - t0 < 20:
        for r in regs():
            if r.get('pid') == p.pid and health(r):
                print(f"启动 {r['name']} 端口 {r['port']} pid {r['pid']} {r['url']}")
                return r
        if p.poll() is not None:
            sys.exit(f'服务退出了（返回码 {p.returncode}），看日志 {log.name}')
        time.sleep(0.3)
    sys.exit(f'20 s 内没等到登记（pid {p.pid}），看日志 {log.name}')


def list_(prune=False):
    rs = regs()
    if not rs:
        print('没有登记的实例')
    for r in rs:
        h = health(r)
        st = 'ok' if h else ('pid 活着但端口不答' if pid_alive(r.get('pid')) else '已死（登记残留）')
        print(f"{r.get('name'):<20} 端口 {r.get('port'):<6} pid {r.get('pid'):<7} {st:<10} agent={h.get('agent') if h else '-'}  "
              f"{r.get('board_dir')}  启动 {r.get('started')}")
        if prune and not h and not pid_alive(r.get('pid')):
            os.remove(r['_file'])
            print('   已删登记', r['_file'])


def stop(name):
    rs = [r for r in regs() if r.get('name') == name]
    if not rs:
        sys.exit(f'没有登记的实例 {name}（twin_ctl list 看看）')
    r = rs[0]
    pid = r.get('pid')
    if health(r):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{r['port']}/api/shutdown", data=b'{}', method='POST'),
                                   timeout=3).read()
        except OSError:
            pass
        for _ in range(30):
            if not pid_alive(pid):
                break
            time.sleep(0.2)
    if pid_alive(pid):
        # 只结束登记里的这一个 PID（不带 /T，不按进程名）
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True)
        else:
            os.kill(pid, 15)
        time.sleep(0.5)
    if pid_alive(pid):
        sys.exit(f'pid {pid} 还在，登记没删，请人工看看')
    if os.path.exists(r['_file']):
        os.remove(r['_file'])
    print(f'已停 {name}（pid {pid}）')


def url(key):
    for r in find(key):
        if health(r):
            print(r['url'].rstrip('/'))
            return
    sys.exit(1)


def utf8_console():
    '''python -I 忽略 PYTHONIOENCODING，Windows 下 stdout 默认 GBK：统一改成 UTF-8。'''
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding='utf-8')
        except (AttributeError, ValueError):
            pass


def main():
    utf8_console()
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    cmd = a[0]
    if cmd == 'start' and len(a) >= 2:
        port = int(a[a.index('--port') + 1]) if '--port' in a else 0
        start(a[1], port)
    elif cmd == 'list':
        list_('--prune' in a)
    elif cmd == 'stop' and len(a) == 2:
        stop(a[1])
    elif cmd == 'url' and len(a) == 2:
        url(a[1])
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    main()
