"""Google OAuth 2.0 и встроенный MCP-сервер Google Drive / Google Sheets.

Реализует настоящий MCP-сервер на базе официального ``mcp.server.mcpserver.MCPServer``
(``mcp`` SDK 2.x), который подключается к ``FinOpsAgent`` после авторизации пользователя
через Google OAuth 2.0 и позволяет AI-агенту находить, просматривать и загружать
Google Таблицы (а также CSV/JSON-файлы) с Google Диска напрямую в панель FinOps Control System.
"""

from __future__ import annotations

import csv
import io
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, Field

from finops.config import Settings
from finops.crm.io import (
    DataImportError,
    build_expenses_csv_template,
    build_projects_csv_template,
    parse_expenses_bytes,
    parse_projects_bytes,
)
from finops.domain.models import ExpenseItem, Project
from finops.logging_setup import get_logger
from finops.mcp.tools import MCPToolDescriptor

logger = get_logger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"

GOOGLE_OAUTH_SCOPES: tuple[str, ...] = (
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
)

GOOGLE_SHEETS_MIME = "application/vnd.google-apps.spreadsheet"

GOOGLE_DRIVE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "gdrive_search_files",
        "gdrive_preview_file",
        "gdrive_import_file",
    }
)


class GoogleDriveMCPError(RuntimeError):
    """Ошибка авторизации или чтения данных через Google Drive / Sheets MCP."""


class GoogleAccountSession(BaseModel):
    """Сохранённая сессия авторизованного Google-аккаунта."""

    email: str = Field(..., description="Email Google-аккаунта пользователя.")
    name: str = Field(default="", description="Имя пользователя из профиля Google.")
    picture: str | None = Field(default=None, description="URL аватара (если доступен).")
    access_token: str = Field(..., description="Текущий OAuth 2.0 access_token.")
    refresh_token: str | None = Field(default=None, description="OAuth 2.0 refresh_token.")
    expires_at: float = Field(default=0.0, description="Unix timestamp истечения access_token.")
    is_demo: bool = Field(
        default=False,
        description="Признак демо-аккаунта Google Drive (для MOCK_MCP / автотестов).",
    )


class GoogleAuthManager:
    """Управляет Google OAuth 2.0 (login/callback, refresh, logout) и хранением токенов."""

    def __init__(self, settings: Settings, *, persist: bool = True) -> None:
        self._settings = settings
        self._persist = persist
        self._tokens_path: Path = settings.resolved_google_tokens_path
        self._pending_states: dict[str, float] = {}
        self._account: GoogleAccountSession | None = None
        if self._persist:
            self._load_from_disk()

    @property
    def is_configured(self) -> bool:
        """Возвращает ``True``, если в ``.env`` заданы ``GOOGLE_CLIENT_ID`` и ``SECRET``."""
        return self._settings.has_google_oauth_config

    @property
    def is_connected(self) -> bool:
        """Возвращает ``True``, если пользователь вошёл в Google-аккаунт."""
        return self._account is not None

    @property
    def account(self) -> GoogleAccountSession | None:
        """Текущая сессия Google-аккаунта (или ``None``)."""
        return self._account

    @property
    def redirect_uri(self) -> str:
        """Настроенный Callback URI для Google OAuth 2.0."""
        return self._settings.google_redirect_uri

    def status_payload(self) -> dict[str, Any]:
        """Возвращает безопасную сводку авторизации Google для фронтенда (без токенов)."""
        acc = self._account
        return {
            "configured": self.is_configured,
            "connected": acc is not None,
            "is_demo": bool(acc.is_demo) if acc is not None else False,
            "email": acc.email if acc is not None else None,
            "name": acc.name if acc is not None else None,
            "picture": acc.picture if acc is not None else None,
            "redirect_uri": self.redirect_uri,
        }

    def build_authorization_url(self) -> str:
        """Генерирует URL согласия Google OAuth 2.0 с CSRF-токеном ``state``."""
        if not self.is_configured:
            raise GoogleDriveMCPError(
                "Не заданы GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET в файле .env."
            )
        self._prune_states()
        state = secrets.token_urlsafe(24)
        self._pending_states[state] = time.time() + 600.0
        params = {
            "client_id": self._settings.google_client_id.strip(),
            "redirect_uri": self._settings.google_redirect_uri.strip(),
            "response_type": "code",
            "scope": " ".join(GOOGLE_OAUTH_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"

    async def exchange_code(self, code: str, state: str) -> GoogleAccountSession:
        """Обменивает OAuth ``code`` на токены и загружает профиль пользователя Google."""
        self._prune_states()
        if not state or state not in self._pending_states:
            raise GoogleDriveMCPError("Недействительный или истёкший параметр state OAuth 2.0.")
        self._pending_states.pop(state, None)

        if not self.is_configured:
            raise GoogleDriveMCPError("Google OAuth 2.0 не сконфигурирован в .env.")

        token_payload = {
            "code": code.strip(),
            "client_id": self._settings.google_client_id.strip(),
            "client_secret": self._settings.google_client_secret.get_secret_value().strip(),
            "redirect_uri": self._settings.google_redirect_uri.strip(),
            "grant_type": "authorization_code",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            token_resp = await client.post(GOOGLE_TOKEN_URL, data=token_payload)
            if token_resp.status_code >= 400:
                raise GoogleDriveMCPError(
                    f"Ошибка обмена OAuth-кода Google (HTTP {token_resp.status_code}): "
                    f"{token_resp.text[:240]}"
                )
            token_data: dict[str, Any] = token_resp.json()
            access_token = str(token_data.get("access_token") or "").strip()
            if not access_token:
                raise GoogleDriveMCPError("Google не вернул access_token.")

            refresh_token = (
                str(token_data["refresh_token"]).strip()
                if token_data.get("refresh_token")
                else (self._account.refresh_token if self._account else None)
            )
            expires_in = float(token_data.get("expires_in", 3600))
            expires_at = time.time() + max(expires_in - 60.0, 60.0)

            user_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            email = "google-user@gmail.com"
            name = "Google User"
            picture: str | None = None
            if user_resp.status_code == 200:
                info: dict[str, Any] = user_resp.json()
                email = str(info.get("email") or email)
                name = str(info.get("name") or email.split("@")[0])
                picture = str(info["picture"]) if info.get("picture") else None

        self._account = GoogleAccountSession(
            email=email,
            name=name,
            picture=picture,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            is_demo=False,
        )
        self._save_to_disk()
        logger.info("Выполнен вход через Google OAuth 2.0: %s", email)
        return self._account

    def login_demo(self, email: str = "finops.demo@gmail.com") -> GoogleAccountSession:
        """Активирует демо-сессию Google Drive MCP (используется при ``MOCK_MCP=true``)."""
        self._account = GoogleAccountSession(
            email=email,
            name="FinOps Demo (Google Drive)",
            picture=None,
            access_token="demo-google-access-token",
            refresh_token=None,
            expires_at=time.time() + 86400.0,
            is_demo=True,
        )
        return self._account

    def logout(self) -> None:
        """Выходит из Google-аккаунта и удаляет локальный файл токенов."""
        self._account = None
        if self._persist and self._tokens_path.exists():
            try:
                self._tokens_path.unlink()
            except OSError as exc:
                logger.warning("Не удалось удалить %s: %s", self._tokens_path, exc)

    async def get_valid_access_token(self) -> str:
        """Возвращает актуальный ``access_token``, автоматически обновляя его по refresh_token."""
        if self._account is None:
            raise GoogleDriveMCPError(
                "Не выполнен вход в Google-аккаунт. Нажмите кнопку «Войти» в шапке панели."
            )
        if self._account.is_demo:
            return self._account.access_token

        if time.time() < self._account.expires_at:
            return self._account.access_token

        if not self._account.refresh_token or not self.is_configured:
            raise GoogleDriveMCPError(
                "Срок действия токена Google истёк. Выполните повторный вход через «Войти»."
            )

        payload = {
            "client_id": self._settings.google_client_id.strip(),
            "client_secret": self._settings.google_client_secret.get_secret_value().strip(),
            "refresh_token": self._account.refresh_token,
            "grant_type": "refresh_token",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(GOOGLE_TOKEN_URL, data=payload)
            if resp.status_code >= 400:
                raise GoogleDriveMCPError(
                    f"Не удалось обновить токен Google (HTTP {resp.status_code}). "
                    "Выполните повторный вход через «Войти»."
                )
            data: dict[str, Any] = resp.json()
            new_token = str(data.get("access_token") or "").strip()
            if not new_token:
                raise GoogleDriveMCPError("Google не вернул обновлённый access_token.")
            expires_in = float(data.get("expires_in", 3600))
            self._account = self._account.model_copy(
                update={
                    "access_token": new_token,
                    "expires_at": time.time() + max(expires_in - 60.0, 60.0),
                }
            )
            self._save_to_disk()
            return new_token

    def _prune_states(self) -> None:
        now = time.time()
        expired = [k for k, exp in self._pending_states.items() if exp < now]
        for key in expired:
            self._pending_states.pop(key, None)

    def _load_from_disk(self) -> None:
        if not self._tokens_path.exists():
            return
        try:
            raw = self._tokens_path.read_text(encoding="utf-8")
            self._account = GoogleAccountSession.model_validate_json(raw)
        except Exception as exc:
            logger.warning("Не удалось загрузить %s: %s", self._tokens_path, exc)
            self._account = None

    def _save_to_disk(self) -> None:
        if not self._persist or self._account is None:
            return
        self._tokens_path.write_text(
            self._account.model_dump_json(indent=2) + "\n",
            encoding="utf-8",
        )


@dataclass(slots=True)
class _DemoDriveFile:
    file_id: str
    name: str
    mime_type: str
    content_csv: str
    modified_time: str = "2026-12-05T12:00:00.000Z"


def _build_demo_drive_files() -> list[_DemoDriveFile]:
    """Демо-набор Google Таблиц для автономного тестирования MCP при ``MOCK_MCP=true``."""
    return [
        _DemoDriveFile(
            file_id="demo-sheet-projects-2026",
            name="FinOps_Projects_2026",
            mime_type=GOOGLE_SHEETS_MIME,
            content_csv=build_projects_csv_template(),
        ),
        _DemoDriveFile(
            file_id="demo-sheet-expenses-2026",
            name="FinOps_Expenses_2026",
            mime_type=GOOGLE_SHEETS_MIME,
            content_csv=build_expenses_csv_template(),
        ),
    ]


def _detect_dataset_kind(raw_bytes: bytes, filename: str) -> Literal["crm", "expenses"]:
    """Определяет по заголовкам CSV или ключам JSON, содержит ли файл проекты CRM или расходы."""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    lower_name = filename.lower()
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
            rows = parsed if isinstance(parsed, list) else parsed.get("items", [])
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                keys = {str(k).strip().lower() for k in rows[0]}
                if "expense_id" in keys or "due_date" in keys:
                    return "expenses"
                if "project_id" in keys or "order_id" in keys:
                    return "crm"
        except json.JSONDecodeError:
            pass

    first_line = text.splitlines()[0].lower() if text else ""
    if "expense_id" in first_line or "due_date" in first_line:
        return "expenses"
    if "project_id" in first_line or "order_id" in first_line:
        return "crm"
    if "расход" in lower_name or "expense" in lower_name:
        return "expenses"
    return "crm"


def _extract_csv_preview(raw_bytes: bytes, max_rows: int = 8) -> dict[str, Any]:
    """Возвращает заголовки, число строк и превью таблицы из CSV/JSON."""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return {"columns": [], "total_rows": 0, "preview_rows": []}

    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
            rows = parsed if isinstance(parsed, list) else parsed.get("items", [])
            if isinstance(rows, list):
                dict_rows = [r for r in rows if isinstance(r, dict)]
                cols = list(dict_rows[0].keys()) if dict_rows else []
                return {
                    "columns": cols,
                    "total_rows": len(dict_rows),
                    "preview_rows": dict_rows[:max_rows],
                }
        except json.JSONDecodeError:
            pass

    first_line = text.splitlines()[0]
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    all_rows = [dict(row) for row in reader]
    return {
        "columns": list(reader.fieldnames or []),
        "total_rows": len(all_rows),
        "preview_rows": all_rows[:max_rows],
    }


class GoogleDriveMCPBridge:
    """Встроенный MCP-сервер Google Drive / Google Sheets на базе ``mcp.server.mcpserver``.

    Предоставляет агенту 3 MCP-инструмента (динамически через ``list_tools()``):
    - ``gdrive_search_files`` — поиск Google Таблиц, CSV и JSON на Google Диске по названию;
    - ``gdrive_preview_file`` — предпросмотр колонок и строк файла;
    - ``gdrive_import_file`` — экспорт/скачивание, валидация и загрузка данных прямо в панель.
    """

    def __init__(
        self,
        *,
        auth_manager: GoogleAuthManager,
        on_import_projects: Callable[[list[Project], str], list[Project]],
        on_import_expenses: Callable[[list[ExpenseItem], str], list[ExpenseItem]],
    ) -> None:
        self._auth = auth_manager
        self._on_import_projects = on_import_projects
        self._on_import_expenses = on_import_expenses
        self._demo_files = _build_demo_drive_files()
        self._server = self._build_mcp_server()

    @property
    def is_available(self) -> bool:
        """Инструменты Google Drive MCP доступны агенту, когда пользователь вошёл в Google."""
        return self._auth.is_connected

    async def list_tools(self) -> list[MCPToolDescriptor]:
        """Возвращает динамический каталог инструментов Google Drive MCP через ``MCPServer``."""
        if not self.is_available:
            return []
        mcp_tools = await self._server.list_tools()
        return [
            MCPToolDescriptor(
                name=tool.name,
                description=tool.description or "",
                input_schema=dict(tool.input_schema),
            )
            for tool in mcp_tools
        ]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Вызывает инструмент встроенного ``MCPServer`` и распаковывает ``CallToolResult``."""
        raw_result = await self._server.call_tool(name, dict(arguments or {}))
        if not isinstance(raw_result, CallToolResult):
            return {"raw": str(raw_result)}

        chunks = [b.text for b in raw_result.content if isinstance(b, TextContent)]
        combined = "\n".join(c.strip() for c in chunks if c.strip())
        if raw_result.is_error:
            raise GoogleDriveMCPError(combined or f"Ошибка Google Drive MCP tool '{name}'")
        if isinstance(raw_result.structured_content, dict):
            return dict(raw_result.structured_content)
        if combined:
            try:
                parsed = json.loads(combined)
                if isinstance(parsed, dict):
                    return parsed
                return {"items": parsed}
            except json.JSONDecodeError:
                return {"text": combined}
        return {"ok": True}

    def _build_mcp_server(self) -> MCPServer:
        server = MCPServer("google-drive-sheets-mcp")

        @server.tool(
            name="gdrive_search_files",
            description=(
                "Найти Google Таблицы, CSV или JSON файлы на Google Диске пользователя "
                "по названию (или части названия). Возвращает список файлов с file_id и name."
            ),
        )
        async def gdrive_search_files(query: str, limit: int = 10) -> dict[str, Any]:
            return await self._search_files(query=query, limit=limit)

        @server.tool(
            name="gdrive_preview_file",
            description=(
                "Прочитать заголовки и первые строки Google Таблицы / CSV / JSON файла "
                "с Google Диска по file_id без загрузки в панель."
            ),
        )
        async def gdrive_preview_file(file_id: str, max_rows: int = 8) -> dict[str, Any]:
            return await self._preview_file(file_id=file_id, max_rows=max_rows)

        @server.tool(
            name="gdrive_import_file",
            description=(
                "Выгрузить Google Таблицу (или CSV/JSON) с Google Диска по file_id, "
                "провалидировать данные и сразу загрузить их в панель FinOps Control System "
                "(в таблицу проектов CRM или плановых расходов Cash Flow)."
            ),
        )
        async def gdrive_import_file(
            file_id: str,
            file_name: str = "",
            target: Literal["auto", "crm", "expenses"] = "auto",
        ) -> dict[str, Any]:
            return await self._import_file(
                file_id=file_id,
                file_name=file_name,
                target=target,
            )

        return server

    async def _search_files(self, *, query: str, limit: int = 10) -> dict[str, Any]:
        token = await self._auth.get_valid_access_token()
        clean_query = query.strip()
        safe_limit = max(1, min(int(limit), 25))

        if self._auth.account and self._auth.account.is_demo:
            q_lower = clean_query.lower()
            matched = [
                {
                    "file_id": f.file_id,
                    "name": f.name,
                    "mime_type": f.mime_type,
                    "modified_time": f.modified_time,
                    "web_view_link": f"https://docs.google.com/spreadsheets/d/{f.file_id}/edit",
                }
                for f in self._demo_files
                if not q_lower or q_lower in f.name.lower()
            ]
            return {"count": len(matched[:safe_limit]), "files": matched[:safe_limit]}

        escaped = clean_query.replace("\\", "\\\\").replace("'", "\\'")
        mime_clause = (
            "(mimeType = 'application/vnd.google-apps.spreadsheet' "
            "or mimeType = 'text/csv' "
            "or mimeType = 'application/json' "
            "or name contains '.csv' "
            "or name contains '.json')"
        )
        q_expr = f"trashed = false and {mime_clause}"
        if escaped:
            q_expr = f"name contains '{escaped}' and {q_expr}"

        params: dict[str, Any] = {
            "q": q_expr,
            "pageSize": safe_limit,
            "orderBy": "modifiedTime desc",
            "fields": "files(id,name,mimeType,modifiedTime,webViewLink)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                GOOGLE_DRIVE_FILES_URL,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                raise GoogleDriveMCPError(
                    "Google Drive отклонил токен авторизации (HTTP 401). "
                    "Переавторизуйтесь через кнопку «Войти»."
                )
            if resp.status_code >= 400:
                raise GoogleDriveMCPError(
                    f"Ошибка поиска файлов в Google Drive (HTTP {resp.status_code}): "
                    f"{resp.text[:260]}"
                )
            data: dict[str, Any] = resp.json()

        files = [
            {
                "file_id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "mime_type": str(item.get("mimeType") or ""),
                "modified_time": str(item.get("modifiedTime") or ""),
                "web_view_link": str(item.get("webViewLink") or ""),
            }
            for item in data.get("files", [])
            if isinstance(item, dict)
        ]
        return {"count": len(files), "files": files}

    async def _download_file_bytes(self, file_id: str) -> tuple[bytes, str, str]:
        """Возвращает ``(raw_bytes, resolved_name, virtual_filename_for_parser)``."""
        token = await self._auth.get_valid_access_token()
        clean_id = file_id.strip()
        if not clean_id:
            raise GoogleDriveMCPError("Параметр 'file_id' обязателен.")

        if self._auth.account and self._auth.account.is_demo:
            demo = next((f for f in self._demo_files if f.file_id == clean_id), None)
            if demo is None:
                raise GoogleDriveMCPError(f"Демо-файл '{clean_id}' не найден на Google Диске.")
            return demo.content_csv.encode("utf-8"), demo.name, f"{demo.name}.csv"

        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(timeout=30.0) as client:
            meta_resp = await client.get(
                f"{GOOGLE_DRIVE_FILES_URL}/{clean_id}",
                params={"fields": "id,name,mimeType", "supportsAllDrives": "true"},
                headers=headers,
            )
            if meta_resp.status_code >= 400:
                raise GoogleDriveMCPError(
                    f"Не удалось получить метаданные файла '{clean_id}' "
                    f"(HTTP {meta_resp.status_code}): {meta_resp.text[:220]}"
                )
            meta: dict[str, Any] = meta_resp.json()
            name = str(meta.get("name") or clean_id)
            mime_type = str(meta.get("mimeType") or "")

            if mime_type == GOOGLE_SHEETS_MIME:
                dl_resp = await client.get(
                    f"{GOOGLE_DRIVE_FILES_URL}/{clean_id}/export",
                    params={"mimeType": "text/csv"},
                    headers=headers,
                )
                parser_name = f"{name}.csv"
            else:
                dl_resp = await client.get(
                    f"{GOOGLE_DRIVE_FILES_URL}/{clean_id}",
                    params={"alt": "media", "supportsAllDrives": "true"},
                    headers=headers,
                )
                parser_name = name if name.lower().endswith((".csv", ".json")) else f"{name}.csv"

            if dl_resp.status_code >= 400:
                raise GoogleDriveMCPError(
                    f"Ошибка скачивания файла '{name}' (HTTP {dl_resp.status_code}): "
                    f"{dl_resp.text[:220]}"
                )
            return dl_resp.content, name, parser_name

    async def _preview_file(self, *, file_id: str, max_rows: int = 8) -> dict[str, Any]:
        raw_bytes, name, parser_name = await self._download_file_bytes(file_id)
        detected_kind = _detect_dataset_kind(raw_bytes, parser_name)
        preview = _extract_csv_preview(raw_bytes, max_rows=max(1, min(int(max_rows), 20)))
        return {
            "file_id": file_id,
            "file_name": name,
            "detected_target": detected_kind,
            **preview,
        }

    async def _import_file(
        self,
        *,
        file_id: str,
        file_name: str = "",
        target: Literal["auto", "crm", "expenses"] = "auto",
    ) -> dict[str, Any]:
        raw_bytes, resolved_name, parser_name = await self._download_file_bytes(file_id)
        display_name = file_name.strip() or resolved_name
        resolved_target = (
            _detect_dataset_kind(raw_bytes, parser_name) if target == "auto" else target
        )
        source_label = f"Google Disk: {display_name}"

        try:
            if resolved_target == "expenses":
                expenses = parse_expenses_bytes(raw_bytes, parser_name)
                saved_exp = self._on_import_expenses(expenses, source_label)
                total = sum((e.amount for e in saved_exp), start=0)
                return {
                    "imported": True,
                    "target": "expenses",
                    "file_id": file_id,
                    "file_name": display_name,
                    "records_count": len(saved_exp),
                    "total_amount": f"{total:.2f}",
                    "message": (
                        f"Загружено {len(saved_exp)} статей расходов из «{display_name}» "
                        "в календарь кассового разрыва."
                    ),
                }

            projects = parse_projects_bytes(raw_bytes, parser_name)
            saved_projects = self._on_import_projects(projects, source_label)
            total_prj = sum((p.amount for p in saved_projects), start=0)
            return {
                "imported": True,
                "target": "crm",
                "file_id": file_id,
                "file_name": display_name,
                "records_count": len(saved_projects),
                "total_amount": f"{total_prj:.2f}",
                "project_ids": [p.project_id for p in saved_projects],
                "message": (
                    f"Загружено {len(saved_projects)} проектов из «{display_name}» "
                    "в таблицу CRM панели управления."
                ),
            }
        except (DataImportError, ValueError) as exc:
            raise GoogleDriveMCPError(
                f"Файл «{display_name}» скачан с Google Диска, но не прошёл валидацию "
                f"формата ({resolved_target}): {exc}"
            ) from exc
