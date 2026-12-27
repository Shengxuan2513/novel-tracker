"""Atomic, optimistic mutations for the shared JSON record files."""
import json
import math
import os
import threading
import time
import warnings
from copy import deepcopy
from pathlib import Path
from typing import Callable, Dict, Optional, TypeVar

from core.safe_publish import ConcurrentBookChange, capture_states, file_state, publish_outputs


Records = Dict[str, dict]
T = TypeVar("T")


class InvalidRecordFile(ValueError):
    """The file needs manual recovery and must not be replaced."""


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON 不能包含非有限数")
    return number


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复的 JSON 键")
        result[key] = value
    return result


def _retry(operation: Callable[[], T], timeout=2) -> T:
    # On Windows an unrelated reader can briefly prevent os.replace and the
    # replace itself can block an open(). Retry these transient races as well.
    started = time.monotonic()
    delay = 0.005
    while True:
        try:
            return operation()
        except (ConcurrentBookChange, PermissionError) as error:
            if isinstance(error, PermissionError) and os.name != "nt":
                raise
            if time.monotonic() - started >= timeout:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.05)


class JsonRecordStore:
    """Persist a mapping of names to records, retaining the original JSON format.

    Mutations must only edit the supplied records. A competing writer may cause
    the operation to run again against a more recent snapshot.
    """

    def __init__(self, storage_path, *, optional=False):
        self.storage_path = str(storage_path)
        self._path = Path(storage_path).resolve()
        self._optional = optional
        self._lock = threading.RLock()
        try:
            self.load()
        except (InvalidRecordFile, OSError):
            # WebApp also serves existing downloads. A broken watchlist should
            # fail its own requests, not prevent the other routes from starting.
            self._remember({})

    @staticmethod
    def _validate(records) -> None:
        if not isinstance(records, dict) or not all(
            isinstance(key, str) and isinstance(value, dict)
            for key, value in records.items()
        ):
            raise ValueError("需要以书名为键的 JSON 对象")

    def _read(self) -> Optional[Records]:
        try:
            raw = _retry(self._path.read_bytes, timeout=0.25)
        except FileNotFoundError:
            return {}
        except OSError as error:
            if not self._optional:
                raise
            warnings.warn(f"无法读取 {self._path.name}，已跳过缓存。{error}", RuntimeWarning)
            return None
        try:
            # Accept a new, pre-created empty file. Never rotate a known backup
            # away if the current file was truncated.
            if not raw and not Path(str(self._path) + ".bak").exists():
                return {}
            records = json.loads(
                raw.decode("utf-8-sig"), object_pairs_hook=_unique_keys,
                parse_constant=_finite_float, parse_float=_finite_float,
            )
            self._validate(records)
            return records
        except (ValueError, OverflowError, RecursionError) as error:
            message = f"{self._path.name} 格式异常，已保留原文件。请检查文件或从 .bak 恢复。"
            if self._optional:
                warnings.warn(message, RuntimeWarning, stacklevel=2)
                return None
            raise InvalidRecordFile(message) from error

    def _remember(self, records: Records, stamp=None) -> None:
        self._stamp = stamp
        self.data = records
        self._baseline = deepcopy(records)

    def _version(self):
        try:
            return _retry(lambda: file_state(self._path), timeout=0.25)
        except OSError:
            # Try reading directly for a useful diagnostic if stat failed.
            return None

    def load(self) -> None:
        """Refresh the public data snapshot."""
        with self._lock:
            # Capture the version before the read. A racing publish then forces
            # a fresh read on the next lookup, never a stale cached snapshot.
            stamp = self._version()
            self._remember(self._read() or {}, stamp)

    def _records(self) -> Records:
        with self._lock:
            if self._stamp is None or self._version() != self._stamp:
                self.load()
            return self.data

    def _write(self, records: Records, expected) -> None:
        self._validate(records)
        with publish_outputs([self._path], expected=expected) as staged:
            with open(staged[str(self._path)], "w", encoding="utf-8") as file:
                json.dump(records, file, ensure_ascii=False, indent=2, allow_nan=False)

    def save(self) -> None:
        """Keep explicit data + save() supported, rejecting a stale replacement."""
        with self._lock:
            expected = capture_states([self._path])
            current = self._read()
            if current is None:
                raise InvalidRecordFile(f"无法覆盖损坏的 {self._path.name}。")
            if current != self._baseline:
                raise ConcurrentBookChange(f"{self._path.name} 已更新，请重新加载后再保存。")
            self._write(self.data, expected)
            self._baseline = deepcopy(self.data)

    def _change(self, operation: Callable[[Records], T]) -> T:
        def attempt():
            expected = capture_states([self._path])
            current = self._read()
            if current is None:
                # A damaged optional cache must not stop book publication.
                self._remember({})
                return operation({})
            pending = deepcopy(current)
            result = operation(pending)
            if pending != current:
                self._write(pending, expected)
            self._remember(pending)
            return result

        with self._lock:
            return _retry(attempt)
