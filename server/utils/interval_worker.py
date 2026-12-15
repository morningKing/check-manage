"""不重叠的单线程周期任务循环。

用于承载「一轮 tick 可能跑很久」的后台 worker（ETL 执行、大文件导入、
字段索引构建、statusBadge 超时扫描等）。原先这些 worker 用 APScheduler 的
interval job + max_instances=1 实现串行；但 APScheduler 在上一轮 tick 还没
结束时，每次到达触发时间都会打一条 WARNING
（``Execution of job ... skipped: maximum number of running instances reached``）。
这些 tick 本身就会同步跑长任务，于是任务跑多久就每 interval 秒刷一条警告，
生产日志会被刷爆，而且 4 个 job 都叫 ``_safe_tick``，光看告警分不清是谁。

这里改成固定线程循环：**跑完一轮，再等 interval 秒**跑下一轮，天然不重叠。
同时保留卡死诊断信号——tick 超过 slow_warn_sec（默认 30s）仍在运行时打一条
WARNING，之后按 slow_warn_interval_sec（默认 5 分钟）节流重复，日志里带
worker 名字。
"""
import logging
import threading
import time

logger = logging.getLogger(__name__)

DEFAULT_SLOW_WARN_SEC = 30.0
DEFAULT_SLOW_WARN_INTERVAL_SEC = 300.0


class IntervalWorker:
    """在守护线程里串行执行 ``fn``，上一轮结束等待 interval 后再执行下一轮。

    - ``fn`` 抛出的异常会被吞掉记日志，不会终止循环（与 APScheduler job
      执行器的行为一致）；
    - ``start()`` 幂等：已在运行则不重复起线程；
    - ``initial_delay`` 默认等于 ``interval_sec``（对齐 APScheduler interval
      trigger 首次运行时机）；传 0 表示立即跑第一轮。
    """

    def __init__(self, fn, interval_sec, *, name, logger=None,
                 initial_delay=None,
                 slow_warn_sec=DEFAULT_SLOW_WARN_SEC,
                 slow_warn_interval_sec=DEFAULT_SLOW_WARN_INTERVAL_SEC):
        self._fn = fn
        self.interval_sec = max(0.0, float(interval_sec))
        self.name = name
        self._log = logger or logging.getLogger(__name__)
        self._initial_delay = (self.interval_sec if initial_delay is None
                               else max(0.0, float(initial_delay)))
        self._slow_warn_sec = float(slow_warn_sec or 0)
        self._slow_warn_interval_sec = max(0.0, float(slow_warn_interval_sec))
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=self.name, daemon=True)
        self._thread.start()
        return self

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    def stop(self, timeout=3.0):
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _run(self):
        if self._initial_delay and self._stop.wait(self._initial_delay):
            return
        while not self._stop.is_set():
            self._run_tick()
            if self._stop.wait(self.interval_sec):
                return

    def _run_tick(self):
        """把一轮 tick 放到子线程执行并等待；等待期间只做低频慢告警。

        用独立线程是为了外层能带着超时等待，从而在 tick 卡住/长跑时定期
        报告「仍在运行」，而不是沉默。外层线程不会进入下一轮，因此同一
        worker 的 tick 永远不会重叠。
        """
        started = time.monotonic()
        done = threading.Event()

        def _target():
            try:
                self._fn()
            except Exception:
                self._log.exception('%s tick crashed', self.name)
            finally:
                done.set()

        threading.Thread(
            target=_target, name=f'{self.name}-run', daemon=True).start()

        if self._slow_warn_sec <= 0:
            done.wait()
            return

        next_warn = started + self._slow_warn_sec
        while not done.wait(timeout=max(0.01, next_warn - time.monotonic())):
            elapsed = time.monotonic() - started
            self._log.warning(
                '%s tick still running after %.1fs (interval=%ss)',
                self.name, elapsed, self.interval_sec)
            next_warn = time.monotonic() + self._slow_warn_interval_sec
