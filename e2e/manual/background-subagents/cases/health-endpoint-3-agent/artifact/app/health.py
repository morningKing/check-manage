import json


def health():
    return {"status": "ok", "version": "1.0"}


def render_health_json():
    return json.dumps(health())
