'''agent 领请求：长轮询 /api/agent/wait，阻塞到有请求（用户请求或评审意见）就把它打印成一行 JSON 退出。
python -I tools/agent_wait.py [板目录|实例名|--url http://127.0.0.1:PORT] [--timeout 570]
  不给参数：用登记里唯一健康的实例（有多个就要指定）。
退出码：0 领到请求（stdout 一行 JSON）；2 超时或网页按了“停止等待”（stdout 打印空行）；
        3 已有 agent 在等待；1 找不到实例/连不上。
agent 的循环：agent_wait -> 处理 -> curl POST /api/agent/say、/api/agent/proposal -> 再 agent_wait。
'''
import json
import os
import sys
import urllib.error
import urllib.request

H = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, H)
import twin_ctl as C  # noqa: E402


def base_url(a):
    if '--url' in a:
        return a[a.index('--url') + 1].rstrip('/')
    keys = [x for i, x in enumerate(a) if not x.startswith('--') and (i == 0 or a[i - 1] not in ('--url', '--timeout'))]
    if keys:
        for r in C.find(keys[0]):
            if C.health(r):
                return r['url'].rstrip('/')
        sys.exit(f'找不到健康的实例 {keys[0]}')
    ok = [r for r in C.regs() if C.health(r)]
    if len(ok) != 1:
        print(f'健康的实例有 {len(ok)} 个，请指定板目录或实例名：' + ', '.join(r['name'] for r in ok), file=sys.stderr)
        sys.exit(1)
    return ok[0]['url'].rstrip('/')


def main():
    C.utf8_console()
    a = sys.argv[1:]
    if '-h' in a or '--help' in a:
        sys.exit(__doc__)
    timeout = float(a[a.index('--timeout') + 1]) if '--timeout' in a else 570.0
    url = base_url(a)
    try:
        with urllib.request.urlopen(f'{url}/api/agent/wait?timeout={timeout:g}', timeout=timeout + 30) as f:
            r = json.loads(f.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', 'replace')
        if e.code == 409:
            print(body, file=sys.stderr)
            sys.exit(3)
        print(f'HTTP {e.code} {body}', file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError) as e:
        print(f'连不上 {url}：{e}', file=sys.stderr)
        sys.exit(1)
    it = r.get('item')
    if not it:
        print('')
        print(f"没有请求（{r.get('reason', 'timeout')}）", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(it, ensure_ascii=False))


if __name__ == '__main__':
    main()
