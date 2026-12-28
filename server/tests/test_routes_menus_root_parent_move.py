"""
根目录数据菜单改挂到项目下（真实 DB 集成测试）

背景：AI 建表工具默认把数据菜单挂在根目录（parent_id IS NULL），管理员需
要在菜单管理里把它移到某个项目下。前端父级候选曾因遍历 workspace 时提前
return 导致项目候选为空；后端这条路径也必须真的允许 root data → project。
"""
import sys
import os

import psycopg2
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from config import DB_CONFIG  # noqa: E402
import db as _db_module  # noqa: E402
from auth import create_token  # noqa: E402

PREFIX = '_t_menuroot'
WS_ID = f'{PREFIX}_ws'
PROJECT_ID = f'{PREFIX}_proj'
DATA_ID = f'{PREFIX}_data'


@pytest.fixture
def client():
    from app import app as flask_app
    for mod_name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        if getattr(mod, 'get_db', None) is not None and (
            mod_name.startswith('routes.') or mod_name.startswith('utils.') or mod_name == 'auth'
        ):
            try:
                mod.get_db = _db_module.get_db
            except (AttributeError, TypeError):
                pass
    flask_app.config['TESTING'] = True
    return flask_app.test_client()


def _admin_headers():
    token = create_token({'id': 'admin', 'username': 'admin', 'role': 'admin'})
    return {'Authorization': f'Bearer {token}'}


def _cleanup():
    conn = psycopg2.connect(**DB_CONFIG)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("DELETE FROM menus WHERE id LIKE %s", (f'{PREFIX}%',))
    conn.close()


@pytest.fixture(autouse=True)
def _seed():
    _cleanup()
    conn = psycopg2.connect(**DB_CONFIG)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO menus (id, name, menu_type) VALUES (%s, %s, 'workspace')",
        (WS_ID, '_t 根目录移动工作空间'),
    )
    cur.execute(
        "INSERT INTO menus (id, name, menu_type, parent_id) VALUES (%s, %s, 'project', %s)",
        (PROJECT_ID, '_t 根目录移动项目', WS_ID),
    )
    cur.execute(
        "INSERT INTO menus (id, name, menu_type, parent_id, page_id) "
        "VALUES (%s, %s, 'data', NULL, %s)",
        (DATA_ID, '_t 根目录数据菜单', f'page-{DATA_ID}'),
    )
    conn.close()
    yield
    _cleanup()


def test_move_root_data_menu_under_project(client):
    resp = client.put(
        f'/menus/{DATA_ID}',
        json={
            'name': '_t 根目录数据菜单',
            'icon': 'Document',
            'menuType': 'data',
            'pageId': f'page-{DATA_ID}',
            'parentId': PROJECT_ID,
            'order': 1,
            'path': f'/{PREFIX}',
            'roles': ['admin', 'developer', 'guest'],
        },
        headers=_admin_headers(),
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data['parentId'] == PROJECT_ID
    assert data['projectId'] == PROJECT_ID

    conn = psycopg2.connect(**DB_CONFIG)
    cur = conn.cursor()
    cur.execute(
        "SELECT parent_id, project_id, page_id FROM menus WHERE id = %s",
        (DATA_ID,),
    )
    parent_id, project_id, page_id = cur.fetchone()
    conn.close()
    assert parent_id == PROJECT_ID
    assert project_id == PROJECT_ID
    assert page_id == f'page-{DATA_ID}'
