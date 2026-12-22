import sys
import os
import threading
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def test_metrics_runtime_shape(client, monkeypatch):
    import routes.metrics as m
    import utils.sse_guard as sg
    import utils.opencode_event_hub as hub
    import utils.chat_persist as cp
    monkeypatch.setattr(sg, 'active_sse_count', lambda: 2)
    monkeypatch.setattr(sg, 'max_concurrent_sse', lambda: 48)
    monkeypatch.setattr(hub, 'active_hub_count', lambda: 1)
    monkeypatch.setattr(cp, 'live_listener_sids', lambda: {'s1'})
    resp = client.get('/metrics/runtime')
    assert resp.status_code == 200
    data = resp.get_json()
    assert set(data) == {'ts', 'threads', 'sse', 'opencodeHubs', 'listeners'}
    assert data['sse'] == {'active': 2, 'max': 48}
    assert data['opencodeHubs'] == 1 and data['listeners'] == 1
    assert data['threads']['total'] >= 1
    assert isinstance(data['threads']['byPrefix'], dict)
