"""Write serialization primitives shared by the review service and the
consignment settlement ledger.

The HTTP server is ThreadingHTTPServer and opens one SQLite connection per
request, so concurrent writes can race.  Every ledger-mutating operation that
must observe a consistent total order runs inside ``immediate_transaction``:

* the process-wide ``WRITE_LOCK`` queues writers inside one server process;
* ``BEGIN IMMEDIATE`` takes SQLite's write lock up front, so across processes
  (or test threads with separate connections) writers are still totally
  ordered by the SQLite lock plus ``busy_timeout``.

All money/weight invariants are re-checked inside the transaction after the
lock is acquired, which makes each committed operation equivalent to some
complete sequential execution.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager

# Re-entrant so a high-level operation may call helpers that also take the
# lock without deadlocking (each acquisition is paired with a release).
WRITE_LOCK = threading.RLock()


@contextmanager
def immediate_transaction(conn: sqlite3.Connection):
    WRITE_LOCK.acquire()
    try:
        # Connections are opened with isolation_level=None (autocommit),
        # so an explicit BEGIN is required; IMMEDIATE reserves the write
        # lock before any read-modify-write decision.
        conn.execute("BEGIN IMMEDIATE")
        yield
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        WRITE_LOCK.release()
