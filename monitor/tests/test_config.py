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
    assert tuple(cfg.stack.log_files) == LOG_FILE_ORDER
    assert cfg.stack.log_labels['serve'] == 'oc-serve.log'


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
