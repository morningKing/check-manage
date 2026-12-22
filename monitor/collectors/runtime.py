"""可选读取主后端 /metrics/runtime（旧后端 404/不可达时返回 None）。"""
from __future__ import annotations

import requests


def fetch_runtime(backend_url: str, timeout: float = 2.0, http_get=None) -> dict | None:
    get = http_get or requests.get
    try:
        resp = get(f'{backend_url.rstrip("/")}/metrics/runtime',
                   timeout=timeout, headers={'Accept': 'application/json'})
        if getattr(resp, 'status_code', 0) != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or 'threads' not in data:
            return None
        return data
    except Exception:  # noqa: BLE001
        return None
