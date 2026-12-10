from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health_returns_exact_body() -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["content-type"].startswith("application/json")


def test_health_ignores_query_string() -> None:
    response = client.get("/health", params={"probe": "grader"})

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_route_is_not_health() -> None:
    response = client.get("/nope")

    assert response.status_code == 404
