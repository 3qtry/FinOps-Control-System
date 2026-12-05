"""FastAPI-сервер FinOps Control System (REST API + Webhooks + раздача TS-фронтенда).

Запуск из корня проекта:
    uvicorn finops.api.server:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

import uvicorn
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from finops.api.runtime import ControlTowerSession
from finops.config import PROJECT_ROOT
from finops.crm import (
    DataImportError,
    build_expenses_csv_template,
    build_projects_csv_template,
    parse_expenses_bytes,
    parse_projects_bytes,
    serialize_expenses_csv,
    serialize_expenses_json,
    serialize_projects_csv,
    serialize_projects_json,
)
from finops.domain import BillingStatus, Project, ProjectStatus
from finops.mcp import DemoWebhookScenario, GoogleDriveMCPError

FRONTEND_DIST_DIR: Path = PROJECT_ROOT / "frontend" / "dist"


class ChatRequest(BaseModel):
    """Запрос на отправку сообщения FinOps-агенту."""

    message: str = Field(..., min_length=1, max_length=8000)


class HITLDecisionRequest(BaseModel):
    """Решение пользователя в Harness-панели Human-in-the-loop."""

    mode: Literal["execute", "execute_and_followup", "reject", "reject_and_custom"]
    note: str = Field(default="", max_length=4000)


class ResetSessionRequest(BaseModel):
    """Параметры полного сброса демо-сессии."""

    force_mock: bool = False


class CreateProjectRequest(BaseModel):
    """Поля формы «+ Добавить проект» из пользовательского интерфейса."""

    project_id: str = Field(..., min_length=2, max_length=40)
    order_id: str = Field(..., min_length=2, max_length=64)
    title: str = Field(..., min_length=2, max_length=180)
    client_name: str = Field(..., min_length=2, max_length=140)
    client_email: str = Field(..., min_length=3, max_length=140)
    amount: Decimal = Field(..., gt=Decimal("0"))
    currency: str = Field(default="RUB", min_length=3, max_length=3)
    work_status: ProjectStatus = ProjectStatus.COMPLETED
    billing_status: BillingStatus = BillingStatus.UNBILLED
    completed_at: date | None = None
    notes: str = Field(default="", max_length=500)


def create_app(session: ControlTowerSession | None = None) -> FastAPI:
    """Создаёт и конфигурирует FastAPI-приложение FinOps Control System."""
    active_session = session or ControlTowerSession()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await active_session.initialize()
        yield

    application = FastAPI(
        title="FinOps Control System API",
        description="AI-агент финансового контроля и платёжных операций на базе ЮKassa MCP",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.state.session = active_session

    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/api/state")
    async def get_state() -> dict[str, Any]:
        await active_session.ensure_fresh_sync()
        return active_session.snapshot()

    @application.post("/api/chat")
    async def post_chat(req: ChatRequest) -> dict[str, Any]:
        text = req.message.strip()
        if not text:
            raise HTTPException(status_code=400, detail="Сообщение не может быть пустым.")
        await active_session.send_chat(text)
        return active_session.snapshot()

    @application.post("/api/chat/clear")
    async def post_chat_clear() -> dict[str, Any]:
        active_session.clear_chat()
        return active_session.snapshot()

    @application.post("/api/hitl/apply")
    async def post_hitl_apply(req: HITLDecisionRequest) -> dict[str, Any]:
        await active_session.apply_hitl(req.mode, req.note)
        return active_session.snapshot()

    @application.post("/api/webhooks/simulate/{scenario}")
    async def post_simulate_webhook(scenario: DemoWebhookScenario) -> dict[str, Any]:
        alert = active_session.simulate_webhook(scenario)
        return {
            "alert": alert.model_dump(mode="json"),
            "state": active_session.snapshot(),
        }

    @application.post("/api/webhooks/yookassa")
    async def post_yookassa_webhook(payload: dict[str, Any]) -> dict[str, Any]:
        """Продакшн-эндпоинт для входящих HTTP-уведомлений ЮKassa (type: notification)."""
        alert = active_session.ingest_webhook_payload(payload)
        return {
            "accepted": True,
            "alert": alert.model_dump(mode="json"),
        }

    @application.post("/api/notifications/read")
    async def post_notifications_read() -> dict[str, Any]:
        active_session.mark_all_events_read()
        return active_session.snapshot()

    @application.post("/api/sync/yookassa")
    async def post_sync_yookassa() -> dict[str, Any]:
        """Принудительная синхронизация CRM с фактическими статусами платежей/возвратов ЮKassa."""
        sync_info = await active_session.sync_with_yookassa(full_sync=True)
        return {
            **sync_info,
            "state": active_session.snapshot(),
        }

    @application.get("/api/auth/google/login")
    async def get_google_login() -> RedirectResponse:
        """Перенаправляет пользователя на страницу авторизации Google OAuth 2.0."""
        try:
            auth_url = active_session.google_auth.build_authorization_url()
        except GoogleDriveMCPError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(url=auth_url, status_code=302)

    @application.get("/api/auth/google/callback")
    async def get_google_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> RedirectResponse:
        """Обрабатывает ответ Google OAuth 2.0 и возвращает пользователя в FinOps Control System."""
        if error:
            qs = urlencode({"google_auth": "error", "reason": error})
            return RedirectResponse(url=f"/?{qs}", status_code=302)
        if not code or not state:
            qs = urlencode({"google_auth": "error", "reason": "missing_code_or_state"})
            return RedirectResponse(url=f"/?{qs}", status_code=302)
        try:
            await active_session.complete_google_oauth(code=code, state=state)
        except GoogleDriveMCPError as exc:
            qs = urlencode({"google_auth": "error", "reason": str(exc)[:180]})
            return RedirectResponse(url=f"/?{qs}", status_code=302)
        return RedirectResponse(url="/?google_auth=ok", status_code=302)

    @application.post("/api/auth/google/demo")
    async def post_google_demo_login() -> dict[str, Any]:
        """Демо-вход в Google Drive MCP (доступен только в режиме MOCK_MCP=true)."""
        if not active_session.settings.mock_mcp:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Демо-вход Google отключён в LIVE-режиме. "
                    "Укажите GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET в .env для реального OAuth."
                ),
            )
        await active_session.login_google_demo()
        return active_session.snapshot()

    @application.post("/api/auth/google/logout")
    async def post_google_logout() -> dict[str, Any]:
        """Выход из Google-аккаунта и отключение инструментов Google Drive MCP."""
        await active_session.logout_google()
        return active_session.snapshot()

    @application.post("/api/data/crm/import")
    async def post_import_crm(file: Annotated[UploadFile, File(...)]) -> dict[str, Any]:
        raw = await file.read()
        filename = file.filename or "projects.csv"
        try:
            projects = parse_projects_bytes(raw, filename)
            active_session.import_projects(projects, filename)
            await active_session.sync_with_yookassa(full_sync=False)
        except (DataImportError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return active_session.snapshot()

    @application.get("/api/data/crm/export")
    async def get_export_crm(
        fmt: Literal["csv", "json"] = Query(default="csv", alias="format"),
    ) -> Response:
        projects = active_session.crm_repo.list_projects()
        if fmt == "json":
            return Response(
                content=serialize_projects_json(projects),
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="finops_crm.json"'},
            )
        return Response(
            content=serialize_projects_csv(projects),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="finops_crm.csv"'},
        )

    @application.get("/api/data/crm/template")
    async def get_crm_template() -> Response:
        return Response(
            content=build_projects_csv_template(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="finops_crm_template.csv"'},
        )

    @application.post("/api/data/projects")
    async def post_create_project(req: CreateProjectRequest) -> dict[str, Any]:
        try:
            project = Project(
                project_id=req.project_id.strip().upper(),
                order_id=req.order_id.strip().upper(),
                title=req.title.strip(),
                client_name=req.client_name.strip(),
                client_email=req.client_email.strip(),
                amount=req.amount,
                currency=req.currency.strip().upper(),
                work_status=req.work_status,
                billing_status=req.billing_status,
                completed_at=req.completed_at,
                notes=req.notes.strip(),
            )
            active_session.add_project(project)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return active_session.snapshot()

    @application.post("/api/data/expenses/import")
    async def post_import_expenses(file: Annotated[UploadFile, File(...)]) -> dict[str, Any]:
        raw = await file.read()
        filename = file.filename or "expenses.csv"
        try:
            expenses = parse_expenses_bytes(raw, filename)
            active_session.import_expenses(expenses, filename)
        except (DataImportError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return active_session.snapshot()

    @application.get("/api/data/expenses/export")
    async def get_export_expenses(
        fmt: Literal["csv", "json"] = Query(default="csv", alias="format"),
    ) -> Response:
        expenses = active_session.list_expenses()
        if fmt == "json":
            return Response(
                content=serialize_expenses_json(expenses),
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="finops_expenses.json"'},
            )
        return Response(
            content=serialize_expenses_csv(expenses),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="finops_expenses.csv"'},
        )

    @application.get("/api/data/expenses/template")
    async def get_expenses_template() -> Response:
        return Response(
            content=build_expenses_csv_template(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="finops_expenses_template.csv"'},
        )

    @application.post("/api/session/reset")
    async def post_session_reset(req: ResetSessionRequest | None = None) -> dict[str, Any]:
        force_mock = req.force_mock if req is not None else False
        await active_session.reset(force_mock=force_mock)
        return active_session.snapshot()

    # Раздача собранного TypeScript-фронтенда с того же порта
    assets_dir = FRONTEND_DIST_DIR / "assets"
    if assets_dir.exists():
        application.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @application.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> Response:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        if full_path and FRONTEND_DIST_DIR.exists():
            candidate = (FRONTEND_DIST_DIR / full_path).resolve()
            if (
                candidate.is_file()
                and FRONTEND_DIST_DIR.resolve() in candidate.parents
            ):
                return FileResponse(str(candidate))
        index_html = FRONTEND_DIST_DIR / "index.html"
        if index_html.exists():
            return FileResponse(
                str(index_html),
                headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
            )
        return Response(
            content=(
                "<!doctype html><html><body style='background:#0d0f12;color:#e6edf3;"
                "font-family:monospace;padding:2rem'>"
                "<h2>FinOps Control System API запущен</h2>"
                "<p>Соберите фронтенд: <code>cd frontend && npm install && npm run build</code>"
                " или откройте <a href='/docs' style='color:#58a6ff'>/docs</a>.</p>"
                "</body></html>"
            ),
            media_type="text/html; charset=utf-8",
        )

    return application


app = create_app()


def main() -> None:
    """Точка входа для локального запуска ``python -m finops.api.server``."""
    uvicorn.run(
        "finops.api.server:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
    )


if __name__ == "__main__":
    main()
