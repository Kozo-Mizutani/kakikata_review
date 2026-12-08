"""進捗イベントと取り消し。仕様 14.2（将来の GUI 連携）。"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Callable

EventCallback = Callable[[dict[str, Any]], None]


class Cancelled(Exception):
    """取り消しが要求された。"""


class CancelToken:
    def __init__(self) -> None:
        self._ev = threading.Event()

    def cancel(self) -> None:
        self._ev.set()

    @property
    def cancelled(self) -> bool:
        return self._ev.is_set()

    def check(self) -> None:
        if self._ev.is_set():
            raise Cancelled()

    def sleep(self, seconds: float) -> None:
        if self._ev.wait(seconds):
            raise Cancelled()


class Events:
    """イベントを通知先へ送る。通知先がなければ何もしない。"""

    def __init__(self, callback: EventCallback | None = None, run_id: str = ""):
        self.callback = callback
        self.run_id = run_id
        self._lock = threading.Lock()

    def emit(self, event: str, **data: Any) -> None:
        if not self.callback:
            return
        payload = {"event": event, "time": datetime.now().astimezone().isoformat(timespec="seconds"),
                   "run_id": self.run_id, **data}
        with self._lock:
            self.callback(payload)
