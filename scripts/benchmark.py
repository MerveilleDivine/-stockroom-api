"""Opt-in, bounded in-process API benchmark using a disposable SQLite database."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from math import ceil

from fastapi.testclient import TestClient

from stockroom.api import create_app
from stockroom.auth import create_user
from stockroom.database import connect
from stockroom.migration import upgrade


def run(requests: int, workers: int) -> dict:
    with TemporaryDirectory() as directory:
        url = f'sqlite:///{Path(directory) / "benchmark.db"}'
        engine, sessions = connect(url)
        try:
            upgrade(engine)
            with sessions() as db:
                create_user(db, 'admin@example.com', 'benchmark-only-password', 'admin')
        finally:
            engine.dispose()
        with TestClient(create_app(url)) as client:
            token = client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'benchmark-only-password'}).json()['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            initial_stock = requests // 2
            assert client.post('/products', json={'sku': 'BENCH', 'name': 'Benchmark product', 'stock': initial_stock}).status_code == 201
            def reserve(i):
                start = perf_counter()
                response = client.post('/orders', json={'sku': 'BENCH', 'quantity': 1}, headers={'Idempotency-Key': str(i)})
                return response.status_code, (perf_counter() - start) * 1000
            started = perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(reserve, range(requests)))
            elapsed = perf_counter() - started
            statuses, times = zip(*results)
            assert statuses.count(201) == initial_stock
            assert statuses.count(409) == requests - initial_stock
            assert client.get('/products/BENCH').json()['stock'] == 0
            return {'requests': requests, 'workers': workers, 'success': statuses.count(201),
                    'stock_conflicts': statuses.count(409), 'seconds': round(elapsed, 3),
                    'requests_per_second': round(requests / elapsed, 1),
                    'p50_ms': round(median(times), 2), 'p95_ms': round(sorted(times)[ceil(.95 * requests) - 1], 2)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--requests', type=int, default=80)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if not 2 <= args.requests <= 200 or not 1 <= args.workers <= 8:
        parser.error('requests must be 2–200 and workers 1–8')
    print(json.dumps(run(args.requests, args.workers), indent=2))
