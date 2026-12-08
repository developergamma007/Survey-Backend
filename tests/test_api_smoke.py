"""Live API smoke tests (requires DATABASE_URL in .env)."""

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app)


def test_health(client: TestClient):
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body.get("status") in ("ok", "healthy", True) or "ok" in str(body).lower()


def test_booth_template_download(client: TestClient):
    res = client.get("/docs/fixtures/booth_import_sample.xlsx")
    assert res.status_code == 200
    assert len(res.content) > 500
    assert "spreadsheet" in (res.headers.get("content-type") or "").lower() or res.content[:2] == b"PK"


def test_protected_routes_require_auth(client: TestClient):
    for path in ("/api/responses", "/api/my-survey-entry-summary", "/api/survey-admins"):
        res = client.get(path)
        assert res.status_code in (401, 403), f"{path} returned {res.status_code}"


def test_catalog_routes_are_public(client: TestClient):
    for path in ("/api/assemblies", "/api/wards"):
        res = client.get(path)
        assert res.status_code == 200, f"{path} returned {res.status_code}: {res.text[:200]}"
        assert isinstance(res.json(), list)