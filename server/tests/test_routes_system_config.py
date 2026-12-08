"""
系统配置 API 测试

测试 GET/PUT /system-config 路由的权限控制和功能。
"""

import sys
import os
import io
import json
import pytest
from unittest.mock import MagicMock, patch
from contextlib import contextmanager
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from auth import create_token


def _make_mock_db(mock_conn):
    @contextmanager
    def fake_get_db():
        yield mock_conn
    return fake_get_db


@pytest.fixture
def setup(mock_conn, mock_cursor):
    fake_db = _make_mock_db(mock_conn)
    patches = [
        patch('db.get_db', fake_db),
        patch('routes.system_config.get_db', fake_db),
        patch('db.pool', MagicMock()),
    ]
    for p in patches:
        p.start()

    from app import app
    app.config['TESTING'] = True
    admin = create_token({'id': 'user-admin', 'username': 'admin', 'role': 'admin'})
    dev = create_token({'id': 'user-dev', 'username': 'dev', 'role': 'developer'})

    yield (
        app.test_client(),
        mock_cursor,
        {'Authorization': f'Bearer {admin}'},
        {'Authorization': f'Bearer {dev}'},
    )

    for p in patches:
        p.stop()


class TestGetSystemConfig:
    def test_get_system_config(self, setup):
        """测试获取系统配置"""
        client, mock_cursor, admin_h, _ = setup
        # Mock must mirror the route's SELECT column list (RealDictCursor returns
        # every selected column, including the login_* fields added with the
        # login-page customization feature). Omitting them no longer matches reality.
        mock_cursor.fetchone.return_value = {
            'system_name': '测试系统',
            'system_short_name': '测试',
            'logo_url': None,
            'login_title': '欢迎登录',
            'login_subtitle': None,
            'login_footer': None,
        }
        resp = client.get('/system-config', headers=admin_h)
        assert resp.status_code == 200
        data = resp.get_json()
        assert 'systemName' in data
        assert 'systemShortName' in data
        assert data['systemName'] == '测试系统'
        assert data['systemShortName'] == '测试'
        # login-customization fields are passed through
        assert data['loginTitle'] == '欢迎登录'
        assert data['loginSubtitle'] is None
        assert data['loginFooter'] is None

    def test_get_system_config_not_found(self, setup):
        """测试系统配置不存在返回404"""
        client, mock_cursor, admin_h, _ = setup
        mock_cursor.fetchone.return_value = None
        resp = client.get('/system-config', headers=admin_h)
        assert resp.status_code == 404


class TestUpdateSystemConfig:
    def test_update_system_config_admin(self, setup):
        """测试管理员更新系统配置"""
        client, mock_cursor, admin_h, _ = setup
        # 模拟配置存在检查
        mock_cursor.fetchone.return_value = (1,)  # SELECT id FROM system_config WHERE id = 1
        resp = client.put('/system-config',
            data=json.dumps({'systemName': '新系统名称', 'systemShortName': '新简称'}),
            content_type='application/json',
            headers=admin_h
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['systemName'] == '新系统名称'
        assert data['systemShortName'] == '新简称'

    def test_update_system_config_non_admin(self, setup):
        """测试非管理员无法更新系统配置"""
        client, _, _, dev_h = setup
        resp = client.put('/system-config',
            data=json.dumps({'systemName': '测试', 'systemShortName': '测试'}),
            content_type='application/json',
            headers=dev_h
        )
        assert resp.status_code == 403

    def test_update_system_config_empty_name(self, setup):
        """测试空名称返回错误"""
        client, mock_cursor, admin_h, _ = setup
        resp = client.put('/system-config',
            data=json.dumps({'systemName': '', 'systemShortName': '简称'}),
            content_type='application/json',
            headers=admin_h
        )
        assert resp.status_code == 400

    def test_update_system_config_empty_short_name(self, setup):
        """测试空简称返回错误"""
        client, mock_cursor, admin_h, _ = setup
        resp = client.put('/system-config',
            data=json.dumps({'systemName': '系统名称', 'systemShortName': ''}),
            content_type='application/json',
            headers=admin_h
        )
        assert resp.status_code == 400

    def test_update_system_config_not_found(self, setup):
        """测试更新时配置不存在返回404"""
        client, mock_cursor, admin_h, _ = setup
        mock_cursor.fetchone.return_value = None  # 配置不存在
        resp = client.put('/system-config',
            data=json.dumps({'systemName': '新系统', 'systemShortName': '新简称'}),
            content_type='application/json',
            headers=admin_h
        )
        assert resp.status_code == 404

class TestEasterEggMusic:
    """彩蛋音乐端点：磁盘即状态，测试用 tmp_path 隔离音乐目录。"""

    @pytest.fixture
    def music_dir(self, tmp_path):
        d = tmp_path / 'theme' / 'music'
        with patch('routes.system_config._MUSIC_DIR', d), \
             patch('routes.system_config._MUSIC_MAX_MB', 1):
            yield d

    def _upload(self, client, headers, name='song.mp3', content=b'ID3fakeaudio'):
        return client.post('/system-config/music',
                           data={'file': (io.BytesIO(content), name)},
                           content_type='multipart/form-data', headers=headers)

    def test_upload_list_serve_delete_roundtrip(self, setup, music_dir):
        client, _, admin_h, _ = setup
        resp = self._upload(client, admin_h)
        assert resp.status_code == 200, resp.get_json()
        track = resp.get_json()['track']
        assert track['name'] == 'song.mp3'
        assert (music_dir / 'song.mp3').read_bytes() == b'ID3fakeaudio'

        # 列表（登录可见）
        lst = client.get('/system-config/music', headers=admin_h)
        assert lst.status_code == 200
        assert [t['name'] for t in lst.get_json()['tracks']] == ['song.mp3']

        # 播放：整文件 + Range（拖动进度依赖 206）
        full = client.get('/system-config/music/song.mp3', headers=admin_h)
        assert full.status_code == 200
        assert full.data == b'ID3fakeaudio'
        part = client.get('/system-config/music/song.mp3',
                          headers={**admin_h, 'Range': 'bytes=0-3'})
        assert part.status_code == 206
        assert part.data == b'ID3f'
        # Windows 上 send_file 的文件句柄随响应关闭才释放；不关则 DELETE 会
        # 撞上 PermissionError（测试假象，真实浏览器端按请求收尾）
        full.close()
        part.close()

        # 删除
        assert client.delete('/system-config/music/song.mp3',
                             headers=admin_h).status_code == 200
        assert not (music_dir / 'song.mp3').exists()
        assert client.get('/system-config/music/song.mp3',
                          headers=admin_h).status_code == 404

    def test_upload_requires_admin(self, setup, music_dir):
        client, _, _, dev_h = setup
        assert self._upload(client, dev_h).status_code == 403
        assert not music_dir.exists() or not list(music_dir.iterdir())

    def test_list_requires_login(self, setup, music_dir):
        client, _, _, _ = setup
        assert client.get('/system-config/music').status_code == 401
        music_dir.mkdir(parents=True)
        (music_dir / 'song.mp3').write_bytes(b'x')
        assert client.get('/system-config/music/song.mp3').status_code == 401

    def test_reject_non_audio_extension(self, setup, music_dir):
        client, _, admin_h, _ = setup
        resp = self._upload(client, admin_h, name='evil.exe')
        assert resp.status_code == 400
        assert 'mp3' in resp.get_json()['error']

    def test_reject_empty_and_oversized(self, setup, music_dir):
        client, _, admin_h, _ = setup
        assert self._upload(client, admin_h, content=b'').status_code == 400
        big = self._upload(client, admin_h, content=b'x' * (1024 * 1024 + 1))
        assert big.status_code == 413
        # 失败上传不残留文件
        assert not music_dir.exists() or not list(music_dir.iterdir())

    def test_same_name_gets_suffix(self, setup, music_dir):
        client, _, admin_h, _ = setup
        assert self._upload(client, admin_h).status_code == 200
        second = self._upload(client, admin_h)
        assert second.get_json()['track']['name'] == 'song (2).mp3'
        names = [t['name'] for t in
                 client.get('/system-config/music', headers=admin_h).get_json()['tracks']]
        assert len(names) == 2

    def test_path_traversal_rejected(self, setup, music_dir):
        client, _, admin_h, _ = setup
        music_dir.mkdir(parents=True)
        (music_dir.parent / 'secret.mp3').write_bytes(b'secret')
        assert client.get('/system-config/music/..%2Fsecret.mp3',
                          headers=admin_h).status_code == 404
        assert client.delete('/system-config/music/..%2Fsecret.mp3',
                             headers=admin_h).status_code == 404
        assert (music_dir.parent / 'secret.mp3').exists()

    def test_non_audio_file_on_disk_is_ignored(self, setup, music_dir):
        client, _, admin_h, _ = setup
        music_dir.mkdir(parents=True)
        (music_dir / 'note.txt').write_text('x')
        lst = client.get('/system-config/music', headers=admin_h)
        assert lst.get_json()['tracks'] == []
