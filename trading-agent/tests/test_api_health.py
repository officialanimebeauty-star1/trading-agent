from __future__ import annotations

import unittest

try:
    from fastapi.testclient import TestClient

    from olamyad_agent.api.app import app

    _HAVE_API = True
except Exception:  # pragma: no cover - optional in minimal environments
    _HAVE_API = False


@unittest.skipUnless(_HAVE_API, "fastapi/httpx not installed")
class TestHealth(unittest.TestCase):
    def test_health_endpoint(self) -> None:
        client = TestClient(app)
        response = client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertIn(body["mode"], {"analysis_only", "signal", "autonomous"})
        self.assertIn("version", body)


if __name__ == "__main__":
    unittest.main()
