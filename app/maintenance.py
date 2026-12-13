"""Reserve application shutdown without racing new task or data requests."""

from contextlib import contextmanager
from threading import Lock


class MaintenanceGate:
    def __init__(self):
        self._lock = Lock()
        self._active = 0
        self._reserved = False

    @contextmanager
    def mutation(self):
        with self._lock:
            allowed = not self._reserved
            if allowed:
                self._active += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self._lock:
                    self._active -= 1

    def reserve(self, worker_busy):
        with self._lock:
            if self._reserved or self._active or worker_busy():
                return False
            self._reserved = True
            return True

    def release(self):
        with self._lock:
            self._reserved = False
