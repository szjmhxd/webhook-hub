from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.web import app_version


class HealthStore:
    def __init__(self):
        self.closed = False

    def ensure_schema(self):
        pass

    def close(self):
        self.closed = True

    def ping(self):
        return True


def test_health_endpoints_report_build_version():
    settings = Settings(admin_password="x", session_secret="s" * 32, build_version="b518c05")
    app = create_app(settings, HealthStore())
    client = TestClient(app)
    for path in ("/healthz", "/api/health"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "version": "b518c05", "db": True}


def test_health_falls_back_to_package_version():
    settings = Settings(admin_password="x", session_secret="s" * 32, build_version="")
    client = TestClient(create_app(settings, HealthStore()))
    data = client.get("/api/health").json()
    assert data["ok"] is True
    assert data["version"] and data["version"] != ""


def test_admin_login_page_shows_version_footer():
    settings = Settings(admin_password="pass-123", admin_username="admin", session_secret="s" * 32, build_version="abc1234")
    client = TestClient(create_app(settings, HealthStore()))
    page = client.get("/admin/login")
    assert page.status_code == 200
    assert "Webhook Hub vabc1234" in page.text


def test_app_version_prefers_build_version_then_falls_back():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(build_version="abc1234"))))
    assert app_version(request) == "abc1234"

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(build_version=""))))
    assert app_version(request) not in ("", "abc1234")