from fastapi.testclient import TestClient

from backend.app.core import config


def test_health_endpoint_reports_ok(tmp_path, monkeypatch):

    from backend.app.main import app

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body == {"status": "ok", "database": "ok", "redis": "ok"}


def test_health_reports_degraded_when_a_store_is_down(monkeypatch):
    from backend.app.database import mongo, redis_store
    from backend.app.main import app

    with TestClient(app) as client:
        monkeypatch.setattr(redis_store, "ping", lambda: False)
        assert client.get("/health").json() == {"status": "degraded", "database": "ok", "redis": "unreachable"}
        monkeypatch.setattr(mongo, "ping", lambda: False)
        assert client.get("/health").json()["database"] == "unreachable"


def test_health_endpoint_supports_head(tmp_path, monkeypatch):
    # Uptime monitors (e.g. UptimeRobot) default to HEAD requests. A plain
    # @router.get(...) doesn't guarantee HEAD support depends on the
    # framework version — confirmed live that it didn't here, which made
    # the monitor report the service as down every single check even
    # though GET worked fine. api_route with explicit methods fixes it.

    from backend.app.main import app

    with TestClient(app) as client:
        response = client.head("/health")

    assert response.status_code == 200


def test_cors_headers_present_when_allowed_origins_configured(tmp_path, monkeypatch):
    # CORSMiddleware is only added at app-construction time based on
    # config.ALLOWED_ORIGINS, so exercising both branches means reloading
    # main after patching the config value, then reloading again afterward
    # so later tests see the default (no CORS) app.
    import importlib

    monkeypatch.setattr(config, "ALLOWED_ORIGINS", ["https://frontend.example.com"])

    main_module = importlib.import_module("backend.app.main")
    importlib.reload(main_module)
    try:
        with TestClient(main_module.app) as client:
            response = client.get("/health", headers={"Origin": "https://frontend.example.com"})
        assert response.headers.get("access-control-allow-origin") == "https://frontend.example.com"
    finally:
        monkeypatch.setattr(config, "ALLOWED_ORIGINS", [])
        importlib.reload(main_module)


def test_no_cors_headers_when_allowed_origins_unset(tmp_path, monkeypatch):

    from backend.app.main import app

    with TestClient(app) as client:
        response = client.get("/health", headers={"Origin": "https://frontend.example.com"})

    assert "access-control-allow-origin" not in response.headers
