from pathlib import Path
from monitor.config import LOG_FILE_ORDER, load_config


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def test_load_defaults_and_log_paths(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env', 'PROXY_PORT=18080\nBACKEND_URL=http://127.0.0.1:13001\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'T' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.host == '127.0.0.1'
    assert cfg.port == 8090
    assert cfg.sample_interval == 3.0
    assert cfg.persist_interval == 15.0
    assert cfg.db_interval == 10.0
    assert cfg.retention_days == 7.0
    assert cfg.stack.proxy_port == 18080
    assert cfg.stack.backend_port == 13001
    assert cfg.stack.log_files['chat'] == str(server / 'ai-chat.log')
    assert cfg.stack.log_files['proxy'] == str(server / 'proxy.log')
    assert tuple(cfg.stack.log_files) == LOG_FILE_ORDER
    assert cfg.stack.log_labels['serve'] == 'oc-serve.log'
    assert cfg.stack.log_labels['proxy'] == 'proxy.log'
    assert cfg.stack.crash_events_file == str(server / 'crash-events.jsonl')


def test_monitor_env_overrides_stack_and_chat_log(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    custom = tmp_path / 'custom-chat.log'
    _write(server / '.env', 'AI_CHAT_LOG_FILE=' + str(custom) + '\nPROXY_PORT=18080\n')
    _write(mon / '.env', 'MONITOR_PORT=18091\nPROXY_PORT=19090\nALERT_CPU_PCT=70\n')
    # 模拟环境变量优先级高于 monitor/.env（与 config.py load_dotenv(override=False) 同口径）
    cfg = load_config(env={'MONITOR_TOKEN': 'X' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.port == 18091
    assert cfg.stack.proxy_port == 19090
    assert cfg.thresholds.cpu_pct == 70.0
    assert cfg.stack.chat_log_path == str(custom)
    assert cfg.stack.log_files['chat'] == str(custom)


def test_missing_or_weak_token_rejected(tmp_path):
    import pytest
    root = tmp_path / 'repo'
    for token in (None, '', 'short', 'change-me-change-me'):
        env = {'MONITOR_DEPLOY_ROOT': str(root)}
        if token is not None:
            env['MONITOR_TOKEN'] = token
        with pytest.raises(ValueError, match='MONITOR_TOKEN'):
            load_config(env=env, monitor_dir=root / 'monitor')


def test_outbox_alert_threshold_defaults_and_overrides(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    _write(mon / '.env', 'ALERT_DISK_FREE_CRIT_PCT=8\nALERT_BATCH_FAILED_WARN=2\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'Y' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.thresholds.disk_free_crit_pct == 8.0
    assert cfg.thresholds.batch_failed_warn == 2.0
    assert cfg.thresholds.backend_threads_warn == 128.0


def test_openapi_threads_alert_threshold_default_and_override(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env', 'OPENAPI_SPLIT=1\nOPENAPI_THREADS=20\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'O' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.stack.openapi_split is True
    assert cfg.thresholds.openapi_threads_warn == 84.0
    assert cfg.thresholds.backend_threads_warn == 128.0
    _write(mon / '.env', 'ALERT_OPENAPI_THREADS_WARN=50\n')
    cfg2 = load_config(env={'MONITOR_TOKEN': 'O' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                       monitor_dir=mon)
    assert cfg2.thresholds.openapi_threads_warn == 50.0


def test_token_rejects_padding_and_whitespace_only(tmp_path):
    import pytest
    root = tmp_path / 'repo'
    bad_tokens = [' ' * 20, '\t' * 20, ' ' + 'A' * 32, 'A' * 32 + '\n', '  ' + 'B' * 16 + '  ']
    for token in bad_tokens:
        with pytest.raises(ValueError, match='MONITOR_TOKEN'):
            load_config(env={'MONITOR_TOKEN': token, 'MONITOR_DEPLOY_ROOT': str(root)},
                        monitor_dir=root / 'monitor')


def test_secret_fields_redacted_in_repr(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env', 'DB_PASSWORD=super-secret-db-pass\nPROXY_PORT=18080\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'TopSecretTokenValue1234567890',
                           'MONITOR_DEPLOY_ROOT': str(root)}, monitor_dir=mon)
    assert cfg.stack.db_password == 'super-secret-db-pass'
    assert 'super-secret-db-pass' not in repr(cfg.stack)
    assert 'super-secret-db-pass' not in repr(cfg)
    assert 'TopSecretTokenValue1234567890' not in repr(cfg)
    assert 'TopSecretTokenValue1234567890' not in repr(cfg.stack)


def test_relative_stack_env_file_resolves_against_monitor_dir(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env', 'PROXY_PORT=18081\nBACKEND_URL=http://127.0.0.1:13011\n')
    _write(mon / '.env', 'MONITOR_STACK_ENV_FILE=../server/.env\n')
    # 模拟从仓库根启动（cwd 不是 monitor/），相对路径仍应生效
    monkeypatch.chdir(root)
    cfg = load_config(env={'MONITOR_TOKEN': 'R' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.stack_env_file == (server / '.env').resolve()
    assert cfg.stack.proxy_port == 18081
    assert cfg.stack.backend_port == 13011


def test_relative_stack_env_file_server_path_resolves_against_deploy_root(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env', 'PROXY_PORT=18082\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'S' * 32, 'MONITOR_DEPLOY_ROOT': str(root),
                           'MONITOR_STACK_ENV_FILE': 'server/.env'}, monitor_dir=mon)
    assert cfg.stack_env_file == (server / '.env').resolve()
    assert cfg.stack.proxy_port == 18082


def test_monitor_env_file_override_and_deploy_flags(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    alt = mon / 'alt.env'
    _write(alt, 'MONITOR_PORT=18099\nDEPLOY_ENABLED=0\nDEPLOY_UPLOAD_MAX_MB=50\n'
                'DEPLOY_DIST_MAX_UNCOMPRESSED_MB=80\nDEPLOY_DIST_MAX_FILES=120\n'
                'DEPLOY_GIT_TIMEOUT_SEC=45\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'M' * 32, 'MONITOR_DEPLOY_ROOT': str(root),
                           'MONITOR_ENV_FILE': str(alt)}, monitor_dir=mon)
    assert cfg.monitor_env_file == alt.resolve()
    assert cfg.port == 18099
    assert cfg.deploy_enabled is False
    assert cfg.deploy_upload_max_mb == 50
    assert cfg.deploy_dist_max_uncompressed_mb == 80
    assert cfg.deploy_dist_max_files == 120
    assert cfg.deploy_git_timeout_sec == 45

    # 默认值：功能默认开启/上限默认 200/500/5000/120；非法数值回退/钳制
    cfg2 = load_config(env={'MONITOR_TOKEN': 'N' * 32, 'MONITOR_DEPLOY_ROOT': str(root),
                            'DEPLOY_UPLOAD_MAX_MB': 'abc', 'DEPLOY_DIST_MAX_FILES': '-5',
                            'DEPLOY_GIT_TIMEOUT_SEC': '1'}, monitor_dir=mon)
    assert cfg2.monitor_env_file == (mon / '.env').resolve()
    assert cfg2.deploy_enabled is True
    assert cfg2.deploy_upload_max_mb == 200
    assert cfg2.deploy_dist_max_uncompressed_mb == 500
    assert cfg2.deploy_dist_max_files == 1
    assert cfg2.deploy_git_timeout_sec == 5


def test_opencode_probe_url_follows_opencode_port(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env',
           'OPENCODE_BASE_URL=http://127.0.0.1:4096\nOPENCODE_PORT=4599\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'P' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.stack.opencode_base_url == 'http://127.0.0.1:4599'
    # 未设 OPENCODE_PORT 时沿用 URL 端口
    _write(server / '.env', 'OPENCODE_BASE_URL=http://127.0.0.1:4601\n')
    cfg2 = load_config(env={'MONITOR_TOKEN': 'Q' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                       monitor_dir=mon)
    assert cfg2.stack.opencode_base_url == 'http://127.0.0.1:4601'
    # 非法 OPENCODE_PORT 忽略，不回退到错误端口
    _write(server / '.env',
           'OPENCODE_BASE_URL=http://127.0.0.1:4602\nOPENCODE_PORT=bad\n')
    cfg3 = load_config(env={'MONITOR_TOKEN': 'R' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                       monitor_dir=mon)
    assert cfg3.stack.opencode_base_url == 'http://127.0.0.1:4602'


def test_autoheal_defaults_and_env_overrides(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env', 'BACKEND_WATCHDOG_INTERVAL_SEC=3\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'A' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.autoheal_enabled is True
    assert cfg.autoheal_missing_threshold == 3
    assert cfg.autoheal_cooldown_sec == 30.0
    assert cfg.autoheal_max_backoff_sec == 300.0
    assert cfg.autoheal_stable_sec == 60.0
    assert cfg.autoheal_action_timeout_sec == 120.0
    assert cfg.autoheal_roles == ('proxy', 'backend', 'openapi', 'mcp', 'opencode')
    assert cfg.stack.backend_watchdog_enabled is True

    _write(server / '.env', 'BACKEND_WATCHDOG_INTERVAL_SEC=0\n')
    cfg_wd_off = load_config(env={'MONITOR_TOKEN': 'A' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                             monitor_dir=mon)
    assert cfg_wd_off.stack.backend_watchdog_enabled is False

    _write(mon / '.env',
           'AUTOHEAL_ENABLED=0\n'
           'AUTOHEAL_MISSING_THRESHOLD=5\n'
           'AUTOHEAL_COOLDOWN_SEC=12\n'
           'AUTOHEAL_MAX_BACKOFF_SEC=90\n'
           'AUTOHEAL_STABLE_SEC=15\n'
           'AUTOHEAL_ACTION_TIMEOUT_SEC=45\n')
    cfg2 = load_config(env={'MONITOR_TOKEN': 'A' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                       monitor_dir=mon)
    assert cfg2.autoheal_enabled is False
    assert cfg2.autoheal_missing_threshold == 5
    assert cfg2.autoheal_cooldown_sec == 12.0
    assert cfg2.autoheal_max_backoff_sec == 90.0
    assert cfg2.autoheal_stable_sec == 15.0
    assert cfg2.autoheal_action_timeout_sec == 45.0

    # 非法阈值钳制：threshold 至少 1，max_backoff 不得小于 cooldown，timeout 至少 5
    _write(mon / '.env',
           'AUTOHEAL_MISSING_THRESHOLD=0\n'
           'AUTOHEAL_COOLDOWN_SEC=100\n'
           'AUTOHEAL_MAX_BACKOFF_SEC=10\n'
           'AUTOHEAL_ACTION_TIMEOUT_SEC=1\n')
    cfg3 = load_config(env={'MONITOR_TOKEN': 'A' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                       monitor_dir=mon)
    assert cfg3.autoheal_missing_threshold == 1
    assert cfg3.autoheal_cooldown_sec == 100.0
    assert cfg3.autoheal_max_backoff_sec == 100.0
    assert cfg3.autoheal_action_timeout_sec == 5.0

    # AUTOHEAL_ROLES：白名单按默认顺序保序，未知项忽略
    _write(mon / '.env', 'AUTOHEAL_ROLES=mcp,backend,bogus\n')
    cfg4 = load_config(env={'MONITOR_TOKEN': 'A' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                       monitor_dir=mon)
    assert cfg4.autoheal_roles == ('backend', 'mcp')
    _write(mon / '.env', 'AUTOHEAL_ROLES=bogus\n')
    cfg5 = load_config(env={'MONITOR_TOKEN': 'A' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                       monitor_dir=mon)
    assert cfg5.autoheal_roles == ()
