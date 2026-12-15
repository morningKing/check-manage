"""utils/conn_budget.py：对外 API 独立进程的 PG 连接预算自检。"""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import conn_budget


def _fake_connect(max_connections, reserved):
    """替身连接：`with conn.cursor() as cur: cur.fetchone()` 回传 PG 的两个设置。"""
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (
        max_connections, reserved)
    return lambda *a, **kw: conn


def test_default_budget_under_default_pg():
    rep = conn_budget.budget(100, 3)
    assert rep['available'] == 14
    assert rep['others'] == {'main_pool': 72, 'mcp_pool': 5,
                             'batch_listen': 1, 'transient': 5}


def test_exceeds_is_strictly_greater():
    assert not conn_budget.exceeds(14, 14)
    assert conn_budget.exceeds(15, 14)


def test_available_goes_negative_when_main_pool_grows():
    assert conn_budget.budget(100, 3, main_pool=90)['available'] == -4


def test_check_own_pool_passes_at_default(monkeypatch):
    monkeypatch.setattr(conn_budget.psycopg2, 'connect', _fake_connect(100, 3))
    assert conn_budget.check_own_pool(14)['available'] == 14


def test_check_own_pool_raises_with_the_arithmetic(monkeypatch):
    monkeypatch.setattr(conn_budget.psycopg2, 'connect', _fake_connect(80, 3))
    with pytest.raises(conn_budget.ConnectionBudgetExceeded) as ei:
        conn_budget.check_own_pool(14)
    msg = str(ei.value)
    for needle in ('池上限 14 > 可用 -6', 'max_connections=80',
                   'OPENAPI_DB_POOL_MAXCONN', 'OPENAPI_SPLIT=0'):
        assert needle in msg, msg


def test_main_pool_override_comes_from_the_caller(monkeypatch):
    monkeypatch.setattr(conn_budget.psycopg2, 'connect', _fake_connect(100, 3))
    with pytest.raises(conn_budget.ConnectionBudgetExceeded):
        conn_budget.check_own_pool(14, main_pool=80)     # 100−3−(80+5+1+5)=6 < 14
