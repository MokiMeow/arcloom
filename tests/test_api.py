import pytest
from fastapi.testclient import TestClient

from arcloom.api import create_app
from tests.conftest import ADMIN


@pytest.fixture
def client(runtime):
    with TestClient(create_app(runtime.settings, runtime)) as c:
        yield c


def test_audit_checkpoint_across_restore(client, runtime, owner):
    path = "/api/audit/verify"
    assert client.get(path).status_code == 401
    client.headers["Authorization"] = "Bearer " + ADMIN
    initial = client.get(path).json()["checkpoint"]
    with runtime.store.transaction() as conn:
        runtime.store.event(conn, "other", "audit.note", "operator", "other", {})
        event = runtime.store.event(conn, owner.tenant, "audit.note", owner.id, "demo", {})
    extended = client.post(path, json=initial).json()
    assert extended["valid"]
    latest = extended["checkpoint"]
    assert latest["event_count"] == initial["event_count"] + 1
    assert client.post(path, json=latest).json()["valid"]
    assert client.post(path, json={**latest, "tenant": "other"}).json()["reason"] == (
        "checkpoint_tenant_mismatch"
    )
    assert client.post(path, json={**latest, "head_hash": "f" * 64}).json()["reason"] == (
        "checkpoint_hash_mismatch"
    )
    assert client.post(path, json={**latest, "event_count": True}).status_code == 422
    assert client.post(path, json={**latest, "format": "unknown"}).status_code == 422
    with runtime.store.transaction() as conn:
        conn.execute("DELETE FROM events WHERE event_id=?", (event,))
    assert client.get(path).json()["valid"]
    restored = client.post(path, json=latest).json()
    assert restored == {
        "valid": False,
        "checked": initial["event_count"],
        "reason": "journal_shorter_than_checkpoint",
    }
    assert client.post(path, json=initial).json()["valid"]


def test_audit_checkpoint_checks_events_after_saved_head(client, runtime, owner):
    client.headers["Authorization"] = "Bearer " + ADMIN
    path = "/api/audit/verify"
    checkpoint = client.get(path).json()["checkpoint"]
    with runtime.store.transaction() as conn:
        event = runtime.store.event(conn, owner.tenant, "audit.note", owner.id, "demo", {})
        conn.execute("UPDATE events SET payload='incomplete' WHERE event_id=?", (event,))
    result = client.post(path, json=checkpoint).json()
    assert result["valid"] is False
    assert result["checked"] == checkpoint["event_count"] + 1
    assert "checkpoint" not in result


def test_authentication_and_csrf(client):
    assert client.get("/api/dashboard").status_code == 401
    response = client.post("/api/auth/login", json={"token": ADMIN})
    assert response.status_code == 200, response.text
    csrf = response.json()["csrf"]
    assert "HttpOnly" in response.headers["set-cookie"]
    assert client.get("/api/dashboard").status_code == 200
    assert client.get("/api/auth/session").json()["csrf"] == csrf
    assert client.post("/api/auth/logout").status_code == 403
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 204
    assert client.get("/api/dashboard").status_code == 401


def test_api_workflow(client, runtime):
    client.headers["Authorization"] = "Bearer " + ADMIN
    client.headers["Idempotency-Key"] = "api-test-0000001"
    response = client.post(
        "/api/reports",
        json={
            "title": "Synthetic gateway boundary",
            "description": "Controlled lab report; gateway boundary comparison.",
            "researcher": "Test researcher",
            "asset_id": "gateway",
            "test_id": "gateway-boundary",
        },
    )
    assert response.status_code == 201, response.text
    cid = response.json()["case_id"]
    assert client.get("/api/investigations").json()["total"] == 1
    assert client.get("/api/investigations/" + cid).json()["state"] == "awaiting_approval"
    response = client.post(
        f"/api/investigations/{cid}/approve",
        json={"decision": "approve", "reason": "Approved synthetic experiment."},
    )
    assert response.status_code == 200, response.text
    runtime.worker.tick()
    response = client.post(
        f"/api/investigations/{cid}/review",
        json={"decision": "accept", "reason": "Examined all signed assertions."},
    )
    assert response.status_code == 200, response.text
    assert response.json()["finding_id"]
    response = client.post("/api/agents/discover", json={})
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["test_id"] == "invoice-tenant-boundary"
    assert client.get("/api/memory").status_code == 200
    assert client.get("/api/audit/verify").json()["valid"]
    case = client.get(f"/api/investigations/{cid}").json()
    artifact = case["runs"][0]["evidence_hash"]
    assert client.get("/api/evidence/" + artifact).json()["integrity"] == "verified"
    assert client.get(f"/api/investigations/{cid}/export").status_code == 200


def test_request_security_headers(client):
    response = client.get("/health/live")
    for header in [
        "x-request-id",
        "x-content-type-options",
        "content-security-policy",
        "referrer-policy",
    ]:
        assert header in response.headers
    assert client.get("/health/live", headers={"Host": "evil.example"}).status_code == 400


def test_oversized_and_cross_origin(client):
    assert client.post("/api/auth/login", content=b"x" * 65537).status_code == 413
    assert (
        client.post(
            "/api/auth/login", json={"token": ADMIN}, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )


def test_validation_does_not_echo_token(client):
    response = client.post("/api/auth/login", json={"token": "secret-short"})
    assert response.status_code == 422
    assert "secret-short" not in response.text


def test_no_cors_wildcard(client):
    response = client.get("/api/auth/session", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers
