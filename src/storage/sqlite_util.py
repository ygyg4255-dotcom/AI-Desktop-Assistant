"""Shared SQLite helper: a connection whose ``with`` block commits/rolls back AND closes."""
import sqlite3


class _Closing:
    """sqlite3's own context manager commits but never closes; Windows keeps the file locked."""

    def __init__(self, c):
        self._c = c

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __enter__(self):
        return self._c

    def __exit__(self, et, ev, tb):
        try:
            (self._c.rollback if et else self._c.commit)()
        finally:
            self._c.close()
        return False


def connect_closing(path, timeout: float = 5) -> _Closing:
    """Open ``path`` (row factory set, busy timeout ``timeout`` s); use as ``with connect_closing(p) as c:``."""
    c = sqlite3.connect(str(path), timeout=timeout)
    c.row_factory = sqlite3.Row
    return _Closing(c)
