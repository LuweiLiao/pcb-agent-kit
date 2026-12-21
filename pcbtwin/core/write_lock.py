"""One writer per board directory. The lease spans requests, never a thread lock."""
import collections
import math
import os
import secrets
import time


class LockError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def claim_directory(directory):
    """Keep this handle open for the server lifetime. The OS unlocks it on exit."""
    path = os.path.join(directory, 'state', 'server.lock')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle = open(path, 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        handle.close()
        raise RuntimeError(f'无法独占板目录 {directory}，请检查现有实例和文件权限') from e
    return handle


class BoardLock:
    """State and updates to scenario files use the same condition as Twin."""

    def __init__(self, cv, clock=time.monotonic):
        self.cv = cv
        self.clock = clock
        self.queue = collections.deque()
        self.owner = self.token = None
        self.deadline = 0
        self.ttl = 0

    def _clear(self):
        self.owner = self.token = None
        self.deadline = 0
        self.cv.notify_all()

    def _expire(self):
        if self.token and self.clock() >= self.deadline:
            self._clear()

    def status(self):
        with self.cv:
            self._expire()
            return {'owner': self.owner, 'queued': len(self.queue),
                    'remaining': max(0, math.ceil(self.deadline - self.clock()))}

    def acquire(self, owner, ttl, wait, disconnected, stopping):
        if not isinstance(owner, str) or not owner.strip() or len(owner) > 80 or not owner.isprintable():
            raise LockError(400, '请提供 1 到 80 个可显示字符的持锁人名称')
        if type(ttl) is not int or not 1 <= ttl <= 600:
            raise LockError(400, 'ttl 应为 1 到 600 秒的整数')
        if type(wait) is not int or not 0 <= wait <= 590:
            raise LockError(400, 'wait 应为 0 到 590 秒的整数')
        until = self.clock() + wait
        ticket = object()
        with self.cv:
            self.queue.append(ticket)
            try:
                while True:
                    self._expire()
                    if stopping():
                        raise LockError(503, '服务正在关闭')
                    if disconnected():
                        raise ConnectionAbortedError()
                    now = self.clock()
                    if wait and now >= until:
                        raise LockError(423, '等待写锁超时')
                    if self.token is None and self.queue[0] is ticket:
                        self.token = secrets.token_urlsafe(24)
                        self.owner = owner.strip()
                        self.ttl = ttl
                        self.deadline = now + ttl
                        return {'ok': True, 'owner': self.owner, 'token': self.token, 'ttl': ttl}
                    if not wait:
                        raise LockError(423, '写锁已占用或已有排队请求')
                    # Wake on release or expiry, and periodically drop disconnected clients.
                    delay = min(0.5, until - now)
                    if self.token:
                        delay = min(delay, self.deadline - now)
                    self.cv.wait(delay)
            finally:
                self.queue.remove(ticket)
                self.cv.notify_all()

    def require(self, token, *, allow_single=False):
        """Call under cv, keeping it through the file update."""
        self._expire()
        if token is not None:
            if self.token is None or token != self.token:
                raise LockError(409, '写锁无效或已过期，请重新取锁并读回当前方案')
        elif self.token or self.queue:
            raise LockError(423, '写锁已占用或已有排队请求')
        elif not allow_single:
            raise LockError(428, '需要先获取全板写锁')

    def renew(self, token):
        with self.cv:
            self.require(token)
            self.deadline = self.clock() + self.ttl
            return {'ok': True, 'ttl': self.ttl}

    def release(self, token):
        with self.cv:
            self.require(token)
            self._clear()
            return {'ok': True}
