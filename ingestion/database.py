"""Shared bounded PostgreSQL engines, transactions and source ownership."""
import atexit
import hashlib
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

_engines = {}
_mutex = threading.Lock()
_owner = ContextVar('postgres_source_owner', default=None)
_configuration = ContextVar('postgres_configuration', default=None)


@contextmanager
def configured_database(configuration):
    token = _configuration.set(configuration)
    try:
        yield
    finally:
        _configuration.reset(token)


def engine(database_url=None):
    configuration = _configuration.get()
    value = database_url or (configuration.get('url') if configuration is not None else os.environ.get('DATABASE_URL'))
    if not value:
        raise RuntimeError('Set database.url in the source configuration file' if configuration is not None else 'DATABASE_URL is required; local persistence is no longer supported')
    try:
        url = make_url(value)
        if url.drivername in {'postgres', 'postgresql'}:
            url = url.set(drivername='postgresql+psycopg')
        if url.drivername != 'postgresql+psycopg':
            raise ValueError()
    except Exception:
        raise RuntimeError('Expected a PostgreSQL connection URL') from None
    with _mutex:
        pool_size = int(configuration.get('pool_size', 2) if configuration is not None else os.environ.get('PG_POOL_SIZE', '2'))
        pool_timeout = float(configuration.get('pool_timeout_seconds', 30) if configuration is not None else os.environ.get('PG_POOL_TIMEOUT', '30'))
        connect_timeout = int(configuration.get('connect_timeout_seconds', 10) if configuration is not None else os.environ.get('PG_CONNECT_TIMEOUT', '10'))
        key = (url, pool_size, pool_timeout, connect_timeout)
        if key not in _engines:
            if pool_size < 2 or pool_timeout <= 0 or connect_timeout <= 0:
                raise RuntimeError('Database pool_size must be at least two; timeouts must be positive')
            _engines[key] = create_engine(
                url, pool_size=pool_size,
                max_overflow=0, pool_timeout=pool_timeout,
                pool_pre_ping=True, hide_parameters=True,
                connect_args={'connect_timeout': connect_timeout})
        return _engines[key]


@contextmanager
def transaction(database_url=None, *, owner=None):
    try:
        with engine(database_url).begin() as connection:
            assert_ownership(owner=owner)
            yield connection
    except SQLAlchemyError:
        raise RuntimeError('Postgres operation failed; transaction rolled back (connection details suppressed)') from None


def assert_ownership(force=True, owner=None):
    owner = owner or _owner.get()
    if owner:
        connection, backend, checked, mutex = owner
        with mutex:
            if checked[1]:
                raise RuntimeError(checked[1])
            try:
                if not force and time.monotonic() - checked[0] < 1:
                    return
                if connection.scalar(text('SELECT pg_backend_pid()')) != backend:
                    checked[1] = 'Source lock session changed; stop and restart this command'
                    raise RuntimeError(checked[1])
                checked[0] = time.monotonic()
            except SQLAlchemyError:
                checked[1] = 'Source lock connection lost; stop and restart this command'
                raise RuntimeError(checked[1]) from None


def _keep_source_lock_alive(owner, stop):
    """Keep idle lock sessions active during browser waits and local processing."""
    while not stop.wait(60):
        with owner[3]:
            if time.monotonic() - owner[2][0] < 60:
                continue
            try:
                assert_ownership(owner=owner)
            except RuntimeError:
                # The next foreground check raises the cached failure. Never
                # reconnect: a replacement session would not own the old lock.
                return


@contextmanager
def source_lock(source):
    key = int.from_bytes(hashlib.sha256(('books-crawler:' + source).encode()).digest()[:8], 'big', signed=True)
    try:
        with engine().connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
            if not connection.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key': key}):
                raise RuntimeError('Another command is already writing this source')
            owner = (connection, connection.scalar(text('SELECT pg_backend_pid()')),
                     [time.monotonic(), None], threading.RLock())
            token = _owner.set(owner)
            stop = threading.Event()
            heartbeat = threading.Thread(target=_keep_source_lock_alive, args=(owner, stop),
                                         name='postgres-source-lock', daemon=True)
            heartbeat.start()
            try:
                yield
                assert_ownership(force=False, owner=owner)
            finally:
                stop.set()
                heartbeat.join()
                _owner.reset(token)
                if owner[2][1]:
                    connection.invalidate()
                else:
                    try:
                        connection.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': key})
                    except SQLAlchemyError:
                        connection.invalidate()
    except SQLAlchemyError:
        raise RuntimeError('Postgres source lock failed (connection details suppressed)') from None


@atexit.register
def dispose():
    for item in _engines.values():
        item.dispose()
