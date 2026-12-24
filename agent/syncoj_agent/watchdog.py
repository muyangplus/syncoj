"""整轮看门狗：一次阻塞调用不许让心跳停摆太久。"""

from __future__ import annotations

import logging
import os
import signal
import threading
from typing import Optional

from .constants import EXIT_RESTART
from .winplat import IS_WINDOWS

log = logging.getLogger("syncoj.agent")

#: Windows 上正在走的那只闹钟
_timer: Optional[threading.Timer] = None


class RoundTimeout(Exception):
    """看门狗掐掉了一轮 —— **中止这一轮**，不是退出进程。

    它由 SIGALRM 的处理函数抛出，落进 ``run_forever`` 那个 ``except``，
    记一条 WARNING 后照常进入下一轮。
    """


def watchdog_supported() -> bool:
    """这个平台上看门狗能不能用。

    Windows 没有 SIGALRM，抛不出 :class:`RoundTimeout`，改用线程计时：到点直接结束进程，
    由计划任务在一分钟内重新拉起。
    """
    return IS_WINDOWS or hasattr(signal, "setitimer") and hasattr(signal, "SIGALRM")


def _watchdog_handler(signum, frame) -> None:  # pragma: no cover - 由信号触发
    raise RoundTimeout("这一轮超过了看门狗上限")


def _exit_stuck() -> None:  # pragma: no cover - 会结束进程
    log.warning("这一轮超过了看门狗上限，结束进程等计划任务重新拉起")
    logging.shutdown()
    os._exit(EXIT_RESTART)


def arm_watchdog(seconds: float) -> bool:
    """给当前这一轮上闹钟；返回是否真的装上了。

    只有**主线程**能用 SIGALRM —— ``run_forever`` 就是主线程。``--once`` /
    ``--check`` 与测试**不装**它：那几条路径要么是排障、要么要跑到自己想要的
    地方为止。

    SIGALRM 与既有的 SIGTERM/SIGINT **是两条线**：那两个把 ``self._stop`` 置位
    （"跑完这一轮就退出"），SIGALRM 抛异常（"这一轮不算，重来"）。两者互不覆盖：
    这里只注册 SIGALRM，不动另外两个。
    """
    if not watchdog_supported():
        return False
    if IS_WINDOWS:
        global _timer
        disarm_watchdog()
        _timer = threading.Timer(float(seconds), _exit_stuck)
        _timer.daemon = True
        _timer.start()
        return True
    signal.signal(signal.SIGALRM, _watchdog_handler)
    signal.setitimer(signal.ITIMER_REAL, float(seconds))
    return True


def disarm_watchdog() -> None:
    """撤掉闹钟。**每轮结束时都要撤**，否则会漂到下一轮里去。"""
    if not watchdog_supported():
        return
    if IS_WINDOWS:
        global _timer
        if _timer is not None:
            _timer.cancel()
            _timer = None
        return
    signal.setitimer(signal.ITIMER_REAL, 0)
