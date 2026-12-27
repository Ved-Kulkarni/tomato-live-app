from fastapi import Depends

from app.main import app
from app.models.user import User
from app.services.auth import register_user, require_role


def register_user_helper(client, email: str, password: str, role: str):
    return client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "role": role},
    )


def test_health(client):
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_register_and_me(client):
    res = register_user_helper(client, "alice@example.com", "secret123", "customer")
    assert res.status_code == 201
    data = res.json()
    assert data["token_type"] == "bearer"
    assert data["user"]["email"] == "alice@example.com"
    assert data["user"]["role"] == "customer"
    assert "password_hash" not in data["user"]

    me = client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {data['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json()["id"] == data["user"]["id"]


def test_duplicate_email_returns_409(client):
    assert register_user_helper(client, "dup@example.com", "secret123", "customer").status_code == 201
    res = register_user_helper(client, "DUP@example.com", "secret123", "rider")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "EMAIL_EXISTS"


def test_login_valid_and_invalid_credentials(client):
    register_user_helper(client, "bob@example.com", "rightpass", "rider")

    ok = client.post("/api/auth/login", json={"email": "bob@example.com", "password": "rightpass"})
    assert ok.status_code == 200
    assert "access_token" in ok.json()

    bad = client.post("/api/auth/login", json={"email": "bob@example.com", "password": "wrongpass"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "INVALID_CREDENTIALS"


def test_unauthorized_and_invalid_token(client):
    missing = client.get("/api/auth/me")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "UNAUTHORIZED"

    invalid = client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert invalid.status_code == 401
    assert invalid.json()["error"]["code"] == "INVALID_TOKEN"


def test_validation_error_uses_consistent_format(client):
    res = register_user_helper(client, "bad@example.com", "123", "superadmin")
    assert res.status_code == 422
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "message" in body["error"]


def test_public_registration_cannot_create_admin(client):
    res = register_user_helper(client, "public-admin@example.com", "secret123", "admin")
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


def test_require_role_blocks_wrong_role(client, db_session):
    route_path = "/api/_test/admin-only"

    @app.get(route_path)
    def admin_only(_user: User = Depends(require_role("admin"))):
        return {"ok": True}

    try:
        customer = register_user_helper(client, "c@example.com", "secret123", "customer").json()
        _, admin_token = register_user(
            db_session, "a@example.com", "secret123", "admin"
        )

        denied = client.get(
            route_path, headers={"Authorization": f"Bearer {customer['access_token']}"}
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "FORBIDDEN"

        allowed = client.get(
            route_path, headers={"Authorization": f"Bearer {admin_token}"}
        )
        assert allowed.status_code == 200
        assert allowed.json() == {"ok": True}
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]
