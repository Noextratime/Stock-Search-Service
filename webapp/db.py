"""DB 접속 — 대기 가능한 커넥션 풀.

## 왜 풀인가(실사고 2026-07-28)
예전에는 요청마다 `psycopg2.connect()`로 새 커넥션을 열었다. 이 서버의 Postgres는
`max_connections=20`인데 **같은 서버의 다른 프로젝트(stock-rag `kb` DB)가 임베딩
백필로 커넥션 17개를 정상적으로 장시간 점유**하자 남은 슬롯이 없어 webui가
`/terms`·`/privacy` 등에서 전부 500으로 죽었다. 즉 요청당 신규 접속은 **이웃
프로젝트의 부하에 그대로 끌려가는 구조**였다.

## 왜 "대기"가 필요한가(실사고 2026-07-29, 공개 전 부하테스트에서 발견)
위 문제를 풀로 바꿨더니 이번엔 동시성에서 터졌다. `psycopg2`의
`ThreadedConnectionPool.getconn()`은 **커넥션이 전부 대여 중이면 기다리지 않고
즉시 `PoolError("connection pool exhausted")`를 던진다.** 그 결과 동시 10요청
부하에서 재무 페이지의 **57%가 500**을 반환했다(메모리·DB커넥션은 여유로웠으므로
자원 문제가 아니라 순전히 이 즉시 실패 동작 때문). 공개했다면 첫 트래픽에서
바로 무너졌을 결함.

그래서 `getconn`을 **짧은 폴링으로 감싸 대기**시킨다. 커넥션은 수십 ms 안에
반납되므로, 잠깐 기다리면 500 대신 정상 응답이 된다. 무한 대기는 요청 스레드를
묶어 더 큰 장애가 되므로 상한(`_ACQUIRE_TIMEOUT`)을 두고, 그마저 넘으면 그때는
정직하게 예외를 올린다.

## 풀 크기를 크게 잡지 않는 이유
`max_connections=20`은 **다른 프로젝트와 공유하는 자원**이다. 크게 잡으면 이번엔
webui가 이웃을 굶기는 가해자가 되어 2026-07-28 사고가 반대 방향으로 재발한다.
대기 로직이 있으면 적은 커넥션으로도 동시성을 흡수할 수 있으므로, 크기는 작게
유지하고 부족분은 대기로 흡수한다.
"""
import threading
import time
from contextlib import contextmanager

import psycopg2
import psycopg2.extras
import psycopg2.pool

DSN = "dbname=webui user=ubuntu"

_POOL_MIN = 2
_POOL_MAX = 8          # 공유 자원(max_connections=20) 배려해 보수적으로
_ACQUIRE_TIMEOUT = 10.0  # 초 — 이 이상 못 얻으면 정직하게 실패
_RETRY_INTERVAL = 0.02

_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    """풀을 지연 생성 — 기동 시점에 슬롯이 없어도 프로세스가 죽지 않고,
    여유가 생기면 그때 정상 동작하도록(가용성 우선)."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = psycopg2.pool.ThreadedConnectionPool(_POOL_MIN, _POOL_MAX, DSN)
    return _pool


def _acquire(pool):
    """커넥션을 얻을 때까지 짧게 폴링하며 대기 — psycopg2 풀은 자체 대기 기능이
    없어(고갈 시 즉시 PoolError) 여기서 대신 기다려 준다."""
    deadline = time.monotonic() + _ACQUIRE_TIMEOUT
    while True:
        try:
            return pool.getconn()
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(_RETRY_INTERVAL)


@contextmanager
def get_conn():
    pool = _get_pool()
    conn = _acquire(pool)
    try:
        yield conn
        conn.commit()
    except Exception:
        # 롤백까지 실패한 커넥션(끊김 등)은 풀에 되돌리지 않고 폐기해야
        # 오염된 커넥션이 계속 재사용되는 것을 막는다.
        try:
            conn.rollback()
        except Exception:
            pool.putconn(conn, close=True)
            conn = None
            raise
        raise
    finally:
        if conn is not None:
            pool.putconn(conn)


@contextmanager
def get_cursor():
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
