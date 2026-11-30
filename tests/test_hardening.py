import json
import logging
import sqlite3
import time
from unittest.mock import patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from stockroom import auth, limits, service
from stockroom.models import AccessSession, AuthAttempt, User
from stockroom.reliability import retryable, transact
from test_inventory import parallel


def test_shared_atomic_rate_limit(anonymous, database, monkeypatch):
    monkeypatch.setattr(limits, 'IDENTIFIER_LIMIT', 3)
    monkeypatch.setattr(limits, 'WINDOW_SECONDS', 86400)
    payload = {'email': 'nobody@example.com', 'password': 'incorrect-password'}
    results = parallel(8, lambda _: anonymous.post('/auth/login', json=payload))
    assert sorted(r.status_code for r in results) == [401] * 3 + [429] * 5
    assert all(int(r.headers['Retry-After']) > 0 for r in results if r.status_code == 429)
    with database() as db:
        counts = db.scalars(select(AuthAttempt.attempts).where(AuthAttempt.scope.like('login:email:%'))).all()
        assert counts == [3]


def test_peer_limit_across_identifiers(anonymous, monkeypatch):
    monkeypatch.setattr(limits, 'PEER_LIMIT', 2)
    monkeypatch.setattr(limits, 'WINDOW_SECONDS', 86400)
    for i in range(3):
        response = anonymous.post('/auth/login', json={'email': f'user{i}@example.com', 'password': 'wrong-password'},
                                  headers={'X-Forwarded-For': f'192.0.2.{i}'})
        assert response.status_code == (401 if i < 2 else 429)


def test_registration_rate_limit(anonymous, monkeypatch):
    monkeypatch.setattr(limits, 'IDENTIFIER_LIMIT', 2)
    monkeypatch.setattr(limits, 'WINDOW_SECONDS', 86400)
    for i in range(3):
        response = anonymous.post('/auth/register', json={'email': 'Customer@EXAMPLE.COM', 'password': 'long-enough-password'})
        assert response.status_code == (202 if i < 2 else 429)


def test_password_verification_outside_transaction(database):
    with database() as db:
        original = auth._hasher.verify
        def verify(*args):
            assert not db.in_transaction()
            return original(*args)
        with patch.object(auth, '_hasher', wraps=auth._hasher) as hasher:
            hasher.verify.side_effect = verify
            assert auth.login(db, 'admin@example.com', 'test-password-long')


def test_disable_during_verification_prevents_session(database):
    with database() as db:
        original = auth._hasher.verify
        def verify(*args):
            result = original(*args)
            with database() as other, other.begin():
                other.execute(update(User).values(active=False))
            return result
        with patch.object(auth, '_hasher', wraps=auth._hasher) as hasher:
            hasher.verify.side_effect = verify
            with pytest.raises(service.DomainError, match='invalid_credentials'):
                auth.login(db, 'admin@example.com', 'test-password-long')
        assert db.scalar(select(AccessSession)) is None


def test_cleanup_all_accounts_and_old_counters(database):
    now = int(time.time())
    with database() as db:
        token = auth.login(db, 'admin@example.com', 'test-password-long')
        limits.check(db, 'login', 'test-peer', 'admin@example.com')
        with db.begin():
            user = db.scalar(select(User))
            db.add(AccessSession(token_hash='x'*64, user_id=user.id, expires_at=now-1))
            db.add(AuthAttempt(scope='old', window_start=now-120, attempts=1))
        assert auth.cleanup(db, now) == (1, 1)
        assert db.get(AccessSession, auth.token_hash(token)) is not None
        assert db.get(AccessSession, 'x'*64) is None
        assert db.get(AuthAttempt, ('old', now-120)) is None


def busy_error():
    original = sqlite3.OperationalError('database locked')
    original.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return OperationalError('private sql', {'secret': 'private'}, original)


def test_retry_rolls_back_partial_work(database):
    with database() as db:
        calls = 0
        def operation():
            nonlocal calls
            calls += 1
            with db.begin():
                assert db.scalar(select(User.active)) is True
                db.execute(update(User).values(active=False))
                if calls == 1:
                    raise busy_error()
                return 'done'
        assert transact(db, operation) == 'done'
        assert calls == 2
        assert db.scalar(select(User.active)) is False


def test_no_retry_after_ambiguous_disconnect(database):
    with database() as db:
        exc = busy_error()
        exc.connection_invalidated = True
        with patch('stockroom.reliability.time.sleep') as sleep:
            with pytest.raises(OperationalError):
                transact(db, lambda: (_ for _ in ()).throw(exc))
            sleep.assert_not_called()


def test_known_pg_abort_classification():
    for code in ('40001', '40P01', '23505', '08006'):
        original = Exception('private')
        original.sqlstate = code
        assert retryable(OperationalError(None, None, original)) == (code in ('40001', '40P01'))


def test_db_failure_is_sanitized(client, monkeypatch):
    def fail(*args):
        raise busy_error()
    monkeypatch.setattr(service, 'create_product', fail)
    response = client.post('/products', json={'sku':'A','name':'Cable','stock':1})
    assert response.status_code == 503
    assert response.json() == {'error':'database_unavailable'}
    assert 'private' not in response.text


def test_logs_do_not_contain_credentials_or_raw_paths(anonymous, caplog):
    with caplog.at_level(logging.INFO, logger='stockroom.requests'):
        response = anonymous.post('/auth/login', json={'email':'private@example.com','password':'private-password'})
        anonymous.get('/private-path?secret=private-query')
    entries = [json.loads(r.message) for r in caplog.records if r.name == 'stockroom.requests']
    assert entries[0]['request_id'] == response.headers['X-Request-ID']
    assert entries[0]['route'] == '/auth/login'
    assert entries[0]['status'] == 401
    assert 'private' not in json.dumps(entries)


@pytest.mark.parametrize('address', ['bad..local@example.com', 'a@-example.com', 'a@example..com'])
def test_email_syntax(address):
    with pytest.raises(service.DomainError, match='invalid_email'):
        auth.normalize_email(address)


def test_health(anonymous):
    assert anonymous.get('/health/live').json() == {'status': 'ok'}
    assert anonymous.get('/health/ready').json() == {'status': 'ok'}


def test_shared_limit_across_instances(anonymous, database_url, monkeypatch):
    from fastapi.testclient import TestClient
    from stockroom.api import create_app
    monkeypatch.setattr(limits, 'IDENTIFIER_LIMIT', 1)
    monkeypatch.setattr(limits, 'WINDOW_SECONDS', 86400)
    payload = {'email': 'nobody@example.com', 'password': 'incorrect-password'}
    assert anonymous.post('/auth/login', json=payload).status_code == 401
    with TestClient(create_app(database_url)) as other:
        assert other.post('/auth/login', json=payload).status_code == 429
