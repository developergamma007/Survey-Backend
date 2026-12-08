"""Optional integration tests (set PULSE_TEST_ADMIN_USER + PULSE_TEST_ADMIN_PASSWORD)."""

import os

import pytest
from fastapi.testclient import TestClient

import main

pytestmark = pytest.mark.skipif(
    not os.getenv("PULSE_TEST_ADMIN_USER") or not os.getenv("PULSE_TEST_ADMIN_PASSWORD"),
    reason="Set PULSE_TEST_ADMIN_USER and PULSE_TEST_ADMIN_PASSWORD for integration tests",
)


@pytest.fixture(scope="module")
def admin_client():
    client = TestClient(main.app)
    user = os.environ["PULSE_TEST_ADMIN_USER"]
    password = os.environ["PULSE_TEST_ADMIN_PASSWORD"]
    res = client.post(
        "/api/token",
        data={"username": user, "password": password},
    )
    assert res.status_code == 200, res.text
    token = res.json()["access_token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


def test_me_returns_admin_profile(admin_client: TestClient):
    res = admin_client.get("/api/me")
    assert res.status_code == 200
    body = res.json()
    assert body.get("is_admin") is True


def test_responses_list_shape(admin_client: TestClient):
    res = admin_client.get("/api/responses?limit=5&offset=0")
    assert res.status_code == 200
    data = res.json()
    assert isinstance(data, dict)
    assert "items" in data
    assert "total" in data
    items = data["items"]
    assert isinstance(items, list)
    if items:
        sample = items[0]
        assert "id" in sample
        assert "review_status" in sample