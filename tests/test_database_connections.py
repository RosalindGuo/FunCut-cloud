import sqlite3

import pytest

from app import auth, credits


@pytest.mark.parametrize('module', [auth, credits])
def test_repeated_database_use_closes_every_connection(tmp_path, monkeypatch, module):
    monkeypatch.setattr(module, 'DB_PATH', tmp_path / 'test.db')
    retained = []
    for _ in range(1500):
        with module._connect() as conn:
            assert conn.execute('SELECT 1').fetchone()[0] == 1
            retained.append(conn)
    # Retain references so garbage collection cannot mask a leaked connection.
    for conn in retained:
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            conn.execute('SELECT 1')


@pytest.mark.parametrize('module', [auth, credits])
def test_transactions_commit_rollback_and_close(tmp_path, monkeypatch, module):
    monkeypatch.setattr(module, 'DB_PATH', tmp_path / 'test.db')
    with module._connect() as conn:
        conn.execute('CREATE TABLE checks (value INTEGER)')
        conn.execute('INSERT INTO checks VALUES (1)')
    failed = None
    with pytest.raises(RuntimeError, match='abort'):
        with module._connect() as conn:
            failed = conn
            conn.execute('INSERT INTO checks VALUES (2)')
            raise RuntimeError('abort')
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        failed.execute('SELECT 1')
    with module._connect() as conn:
        assert [r[0] for r in conn.execute('SELECT value FROM checks')] == [1]
