"""Auth role helpers (no database)."""

import auth


def test_platform_admin_is_not_field_supervisor(monkeypatch):
    monkeypatch.setattr(auth, "platform_admin_usernames", lambda: {"admin@test.io"})
    monkeypatch.setattr(auth, "is_platform_responses_admin", lambda u: u == "admin@test.io")
    monkeypatch.setattr(auth, "get_survey_user_row", lambda u: None)
    assert auth.get_admin_role("admin@test.io") == "platform"
    assert not auth.is_field_supervisor("admin@test.io")
    assert auth.is_responses_admin("admin@test.io")
    assert auth.can_download_csv("admin@test.io")


def test_field_supervisor_permissions(monkeypatch):
    class Row:
        is_responses_admin = True
        admin_role = "field_supervisor"

    monkeypatch.setattr(auth, "is_platform_responses_admin", lambda u: False)
    monkeypatch.setattr(auth, "get_survey_user_row", lambda u: Row() if u == "sup@test.io" else None)

    assert auth.get_admin_role("sup@test.io") == "field_supervisor"
    assert auth.field_record_view_mode("sup@test.io") == "supervisor"
    assert not auth.can_delete_responses("sup@test.io")
    assert not auth.can_download_csv("sup@test.io")


def test_access_token_expiry_by_role_and_client(monkeypatch):
    monkeypatch.setattr(auth, "is_platform_responses_admin", lambda u: u == "admin@test.io")
    assert auth.access_token_expire_minutes("admin@test.io") == 60 * 24 * 30
    assert auth.access_token_expire_minutes("sup@test.io", "mobile") == 60 * 24 * 30
    assert auth.access_token_expire_minutes("admin@test.io", "web") == 60 * 24 * 10
    assert auth.access_token_expire_minutes("sup@test.io", "web") == 60 * 24
    assert auth.access_token_expire_minutes("surveyor_ravi_9999999999", "web") == 60 * 24