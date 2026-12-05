import json
import unittest

from app.health import health, render_health_json


class TestHealth(unittest.TestCase):
    def test_health_returns_expected_fields(self):
        result = health()
        self.assertEqual(result, {"status": "ok", "version": "1.0"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["version"], "1.0")

    def test_render_health_json_is_parseable(self):
        parsed = json.loads(render_health_json())
        self.assertEqual(parsed, {"status": "ok", "version": "1.0"})

    def test_render_health_json_matches_health(self):
        self.assertEqual(json.loads(render_health_json()), health())


if __name__ == "__main__":
    unittest.main()
