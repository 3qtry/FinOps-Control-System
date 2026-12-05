"""Юнит- и API-тесты Google OAuth 2.0 и встроенного MCP-сервера Google Drive / Sheets."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from finops.api import ControlTowerSession, create_app
from finops.config import PROJECT_ROOT, Settings
from finops.mcp import (
    GOOGLE_DRIVE_TOOL_NAMES,
    GoogleAuthManager,
    GoogleDriveMCPError,
)

FIXTURE_CRM_PATH = PROJECT_ROOT / "tests" / "fixtures" / "mock_crm.json"
FIXTURE_EXPENSES_PATH = PROJECT_ROOT / "tests" / "fixtures" / "expenses.json"


async def test_google_auth_manager_oauth_flow_and_persistence(tmp_path: Path) -> None:
    """Проверяет генерацию OAuth URL, CSRF state, обмен code -> tokens и сохранение."""
    tokens_file = tmp_path / ".google_auth.json"
    settings = Settings(
        _env_file=None,
        google_client_id="client-id-123.apps.googleusercontent.com",
        google_client_secret="secret-xyz",
        google_redirect_uri="http://127.0.0.1:8000/api/auth/google/callback",
        google_tokens_path=tokens_file,
    )
    manager = GoogleAuthManager(settings, persist=True)
    assert manager.is_configured is True
    assert manager.is_connected is False

    auth_url = manager.build_authorization_url()
    parsed = urlparse(auth_url)
    qs = parse_qs(parsed.query)
    assert parsed.netloc == "accounts.google.com"
    assert qs["client_id"] == ["client-id-123.apps.googleusercontent.com"]
    assert "state" in qs
    state = qs["state"][0]

    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com/token" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.test-access-token",
                    "refresh_token": "1//test-refresh-token",
                    "expires_in": 3600,
                },
            )
        if "googleapis.com/oauth2/v2/userinfo" in str(request.url):
            return httpx.Response(
                200,
                json={"email": "cfo@company.ru", "name": "Анна Петрова"},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def patched_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    # Неверный state должен отклоняться
    with pytest.raises(GoogleDriveMCPError):
        await manager.exchange_code("code-1", "bad-state")

    with patch("finops.mcp.google_drive.httpx.AsyncClient", side_effect=patched_client):
        account = await manager.exchange_code("auth-code-ok", state)

    assert account.email == "cfo@company.ru"
    assert account.name == "Анна Петрова"
    assert manager.is_connected is True
    assert tokens_file.exists()

    # Повторная загрузка с диска восстанавливает сессию
    reloaded = GoogleAuthManager(settings, persist=True)
    assert reloaded.is_connected is True
    assert reloaded.account is not None
    assert reloaded.account.email == "cfo@company.ru"

    reloaded.logout()
    assert reloaded.is_connected is False
    assert not tokens_file.exists()


async def test_google_drive_mcp_bridge_search_preview_and_import() -> None:
    """MCPServer Google Drive ищет, просматривает и загружает таблицы в Control System."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=FIXTURE_CRM_PATH,
        expenses_data_path=FIXTURE_EXPENSES_PATH,
    )
    session = ControlTowerSession(settings=settings)
    await session.initialize()

    # До входа инструменты Google Drive MCP скрыты
    assert session.agent.google_drive_tools == []
    assert await session.google_drive_mcp.list_tools() == []

    # После входа появляются все 3 инструмента Google Drive MCP
    await session.login_google_demo()
    assert set(session.agent.google_drive_tools) == GOOGLE_DRIVE_TOOL_NAMES

    search = await session.google_drive_mcp.call_tool(
        "gdrive_search_files",
        {"query": "Projects"},
    )
    assert search["count"] == 1
    file_id = search["files"][0]["file_id"]
    file_name = search["files"][0]["name"]

    preview = await session.google_drive_mcp.call_tool(
        "gdrive_preview_file",
        {"file_id": file_id},
    )
    assert preview["detected_target"] == "crm"
    assert preview["total_rows"] == 2

    imported = await session.google_drive_mcp.call_tool(
        "gdrive_import_file",
        {"file_id": file_id, "file_name": file_name},
    )
    assert imported["imported"] is True
    assert imported["target"] == "crm"
    assert imported["records_count"] == 2
    assert len(session.crm_repo.list_projects()) == 2
    assert "Google Disk:" in session.crm_source_label

    # Выход из Google-аккаунта сбрасывает загруженную таблицу и возвращает локальные данные (13 шт.)
    await session.logout_google()
    assert len(session.crm_repo.list_projects()) == 13
    assert session.is_custom_crm is False
    assert session.agent.google_drive_tools == []


def test_google_auth_api_endpoints_in_mock_mode() -> None:
    """Проверяет REST API входа/выхода Google и появление Google Drive MCP в /api/state."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=FIXTURE_CRM_PATH,
        expenses_data_path=FIXTURE_EXPENSES_PATH,
    )
    session = ControlTowerSession(settings=settings)
    app = create_app(session=session)
    with TestClient(app) as client:
        before = client.get("/api/state").json()
        assert before["meta"]["google_auth"]["connected"] is False
        assert before["meta"]["google_drive_tools"] == []

        # Без GOOGLE_CLIENT_ID /api/auth/google/login возвращает понятную 400 ошибку
        login_err = client.get("/api/auth/google/login", follow_redirects=False)
        assert login_err.status_code == 400

        # Демо-вход подключает Google Drive MCP (3 инструмента)
        demo_resp = client.post("/api/auth/google/demo")
        assert demo_resp.status_code == 200
        after_login = demo_resp.json()
        assert after_login["meta"]["google_auth"]["connected"] is True
        assert set(after_login["meta"]["google_drive_tools"]) == GOOGLE_DRIVE_TOOL_NAMES

        # Выход отключает Google Drive MCP
        logout_resp = client.post("/api/auth/google/logout")
        assert logout_resp.status_code == 200
        after_logout = logout_resp.json()
        assert after_logout["meta"]["google_auth"]["connected"] is False
        assert after_logout["meta"]["google_drive_tools"] == []
