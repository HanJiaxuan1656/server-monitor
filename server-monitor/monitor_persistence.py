"""Bounded, ordered background processing for observations from live collectors."""
from collections import deque
import logging
import threading

logger = logging.getLogger('server_monitor.persistence')


class PersistenceQueue:
    """Serialize each node while allowing other nodes and SSH to make progress."""

    def __init__(self, process, reset, *, workers=4, max_pending=120):
        self._process = process
        self._reset = reset
        self._max_pending = max(1, max_pending)
        self._condition = threading.Condition()
        self._queues = {}
        self._busy = set()
        self._stopping = False
        self._threads = [threading.Thread(target=self._run, name=f'persistence-{i}', daemon=True)
                         for i in range(max(1, workers))]
        for worker in self._threads:
            worker.start()

    def submit(self, key, value):
        with self._condition:
            if self._stopping:
                return False
            queue = self._queues.setdefault(key, deque())
            reset = len(queue) >= self._max_pending
            if reset:
                queue.clear()
                logger.warning('节点 %s 的存储队列已满，丢弃积压采样并重置连续计时', key)
            queue.append((value, reset))
            self._condition.notify_all()
            return True

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: any(key not in self._busy for key in self._queues)
                                         or (self._stopping and not self._queues))
                if self._stopping and not self._queues:
                    return
                key = next(key for key in self._queues if key not in self._busy)
                queue = self._queues.pop(key)
                value, reset = queue.popleft()
                if queue:
                    self._queues[key] = queue
                self._busy.add(key)
            try:
                if reset:
                    self._reset(key)
                self._process(key, value)
            except Exception:
                logger.exception('节点 %s 的存储处理失败，下一次采样将重置连续计时', key)
                # Never let an unexpected callback failure establish continuity.
                try:
                    self._reset(key)
                except Exception:
                    logger.exception('节点 %s 的存储状态重置失败', key)
            finally:
                with self._condition:
                    self._busy.discard(key)
                    self._condition.notify_all()

    def close(self, timeout=6):
        """Reject new work and drain queued observations within a shared deadline."""
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            return self._condition.wait_for(lambda: not self._queues and not self._busy,
                                            timeout=timeout)
