"""Database connections for the API, kept open between requests.

A connection costs a TCP and TLS handshake plus a login, which is more CPU than
most endpoints' own work, so a warm instance hands a finished request's
connection to the next one. psycopg_pool would do it with background threads,
which a serverless instance freezes between requests; a list is enough here.
"""

from __future__ import annotations

import threading
import time

import psycopg

from pipeline import db

MAX_IDLE = 4  # connections kept open; more can be in use at once
# Not reused after this long: the instance may have been frozen meanwhile, and
# the pooler or a firewall may have dropped the connection without a word.
MAX_IDLE_SECONDS = 300

_lock = threading.Lock()  # sync endpoints and dependencies run in a thread pool
_idle: list[tuple[psycopg.Connection, float]] = []  # newest last, with when it was last used


def _open() -> psycopg.Connection:
    conn = db.connect(
        # A transaction pooler (Supabase, PgBouncer) can give each transaction a
        # different server session, where our prepared statements do not exist.
        prepare_threshold=None,
        connect_timeout=10,
        # Milliseconds before a peer that stopped answering counts as gone.
        tcp_user_timeout=5000,
    )
    conn.read_only = True  # every transaction is BEGIN READ ONLY
    return conn


def _take() -> psycopg.Connection:
    """A working connection: the most recently used idle one, or a new one."""
    while True:
        with _lock:
            if not _idle:
                break
            conn, used = _idle.pop()
        # Wall clock, not monotonic: the latter can stop while an instance is frozen.
        if time.time() - used < MAX_IDLE_SECONDS:
            try:
                conn.execute("SELECT 1")
                return conn
            except psycopg.Error:
                pass
        conn.close()
    return _open()


def _give_back(conn: psycopg.Connection) -> None:
    try:
        conn.rollback()  # ends the transaction, so a pooler can reuse its session
    except psycopg.Error:
        conn.close()
        return
    with _lock:
        if len(_idle) < MAX_IDLE:
            _idle.append((conn, time.time()))
            return
    conn.close()


def close_idle() -> None:
    with _lock:
        conns = [conn for conn, _ in _idle]
        _idle.clear()
    for conn in conns:
        conn.close()


def get_conn():
    """FastAPI dependency: a read-only connection for one request."""
    conn = _take()
    try:
        yield conn
    finally:
        _give_back(conn)
