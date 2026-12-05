"""Юнит- и API-тесты FastAPI-бэкенда, импорта/экспорта CSV+JSON и ленты уведомлений."""

from __future__ import annotations

from fastapi.testclient import TestClient

from finops.api import (
    CORE_DEMO_PROMPT,
    QUICK_PROMPTS,
    WEBHOOK_DEMO_BUTTONS,
    ControlTowerSession,
    build_webhook_agent_prompt,
    create_app,
)
from finops.config import PROJECT_ROOT, Settings
from finops.crm import (
    build_expenses_csv_template,
    build_projects_csv_template,
    parse_expenses_bytes,
    parse_projects_bytes,
)
from finops.domain import BillingStatus
from finops.mcp import MCPConnectionError, build_demo_webhook_payload

FIXTURE_CRM_PATH = PROJECT_ROOT / "tests" / "fixtures" / "mock_crm.json"
FIXTURE_EXPENSES_PATH = PROJECT_ROOT / "tests" / "fixtures" / "expenses.json"


def _build_test_settings() -> Settings:
    return Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=FIXTURE_CRM_PATH,
        expenses_data_path=FIXTURE_EXPENSES_PATH,
    )


def _build_test_client() -> TestClient:
    session = ControlTowerSession(settings=_build_test_settings())
    app = create_app(session=session)
    return TestClient(app)


def test_presets_and_health_and_state_snapshot() -> None:
    """Проверяет пресеты сценариев, /api/health и полный снимок /api/state."""
    assert len(QUICK_PROMPTS) == 6
    assert QUICK_PROMPTS[0]["prompt"] == CORE_DEMO_PROMPT
    assert len(WEBHOOK_DEMO_BUTTONS) == 4

    with _build_test_client() as client:
        assert client.get("/api/health").json() == {"status": "ok"}

        resp = client.get("/api/state")
        assert resp.status_code == 200
        state = resp.json()
        assert state["meta"]["is_mock_mcp"] is True
        assert state["meta"]["is_hackathon_mcp"] is True
        assert len(state["meta"]["mcp_tools"]) == 9
        assert state["meta"]["init_error"] is None
        assert len(state["projects"]) == 13
        assert state["unread_count"] == 0
        assert len(state["forecast"]["upcoming_expenses"]) == 4


def test_bell_notification_feed_webhooks_and_clean_agent_prompt() -> None:
    """Проверяет симуляцию и реальный endpoint вебхука, теги, непрочитанные и чистый промпт."""
    with _build_test_client() as client:
        # 1. Симуляция waiting_for_capture по PRJ-113
        sim_resp = client.post("/api/webhooks/simulate/payment_hold_prj113")
        assert sim_resp.status_code == 200
        state = sim_resp.json()["state"]
        assert state["unread_count"] == 1
        event = state["events"][0]
        assert event["tag"] == "webhook"
        assert "PRJ-113" in event["agent_prompt"]
        assert "Выполни рекомендуемое действие" not in event["agent_prompt"]
        assert "Запросить у агента" not in event["agent_prompt"]
        assert build_webhook_agent_prompt(event) == event["agent_prompt"]

        # 2. Реальный HTTP-вебхук payment.succeeded по PRJ-104
        real_payload = build_demo_webhook_payload("payment_succeeded_prj104")
        wh_resp = client.post("/api/webhooks/yookassa", json=real_payload)
        assert wh_resp.status_code == 200
        assert wh_resp.json()["accepted"] is True

        state_after = client.get("/api/state").json()
        assert state_after["unread_count"] == 2
        prj104 = next(p for p in state_after["projects"] if p["project_id"] == "PRJ-104")
        assert prj104["billing_status"] == "paid"

        # 3. Пометка прочитанными сбрасывает счётчик колокольчика
        read_resp = client.post("/api/notifications/read")
        assert read_resp.status_code == 200
        assert read_resp.json()["unread_count"] == 0


def test_crm_and_expenses_import_export_templates_and_add_project() -> None:
    """Проверяет импорт/экспорт CSV+JSON, скачивание шаблонов, добавление проекта и сброс."""
    with _build_test_client() as client:
        # Шаблоны скачиваются и валидируются парсерами без ошибок
        crm_tpl_resp = client.get("/api/data/crm/template")
        assert crm_tpl_resp.status_code == 200
        parsed_projects = parse_projects_bytes(crm_tpl_resp.content, "template.csv")
        assert len(parsed_projects) == 2

        exp_tpl_resp = client.get("/api/data/expenses/template")
        assert exp_tpl_resp.status_code == 200
        parsed_expenses = parse_expenses_bytes(exp_tpl_resp.content, "expenses.csv")
        assert len(parsed_expenses) == 2

        # Импорт пользовательского CSV проектов
        import_crm = client.post(
            "/api/data/crm/import",
            files={"file": ("company_crm.csv", build_projects_csv_template().encode("utf-8"))},
        )
        assert import_crm.status_code == 200
        crm_state = import_crm.json()
        assert crm_state["meta"]["is_custom_crm"] is True
        assert len(crm_state["projects"]) == 2

        # Ручное добавление нового проекта через форму «+ Проект»
        add_resp = client.post(
            "/api/data/projects",
            json={
                "project_id": "PRJ-203",
                "order_id": "ORD-2026-203",
                "title": "Аудит платежного шлюза",
                "client_name": "ООО «Гамма»",
                "client_email": "fin@gamma.ru",
                "amount": "55000.00",
                "currency": "RUB",
                "work_status": "completed",
                "billing_status": "unbilled",
                "completed_at": "2026-12-04",
                "notes": "Готово к биллингу",
            },
        )
        assert add_resp.status_code == 200
        assert len(add_resp.json()["projects"]) == 3

        # Экспорт CRM в CSV и JSON содержит новый проект
        csv_export = client.get("/api/data/crm/export?format=csv")
        assert csv_export.status_code == 200
        assert "PRJ-203" in csv_export.text
        json_export = client.get("/api/data/crm/export?format=json")
        assert json_export.status_code == 200
        assert len(json_export.json()) == 3

        # Импорт и экспорт расходов
        import_exp = client.post(
            "/api/data/expenses/import",
            files={"file": ("plan.csv", build_expenses_csv_template().encode("utf-8"))},
        )
        assert import_exp.status_code == 200
        assert import_exp.json()["meta"]["is_custom_expenses"] is True

        exp_export = client.get("/api/data/expenses/export?format=json")
        assert exp_export.status_code == 200
        assert len(exp_export.json()) == 2

        # Сброс возвращает демо-данные (13 проектов, 4 расхода)
        reset_resp = client.post("/api/session/reset", json={"force_mock": True})
        assert reset_resp.status_code == 200
        reset_state = reset_resp.json()
        assert reset_state["meta"]["is_custom_crm"] is False
        assert len(reset_state["projects"]) == 13
        assert len(reset_state["forecast"]["upcoming_expenses"]) == 4


def test_sync_yookassa_endpoint_reconciles_discrepancies() -> None:
    """POST /api/sync/yookassa подтягивает статусы из ЮKassa и устраняет расхождение PRJ-104."""
    with _build_test_client() as client:
        before = client.get("/api/state").json()
        prj104_before = next(p for p in before["projects"] if p["project_id"] == "PRJ-104")
        assert prj104_before["billing_status"] == "invoice_sent"
        assert prj104_before["yookassa_status"] == "succeeded"
        assert prj104_before["yookassa_mismatch"] is True

        sync_resp = client.post("/api/sync/yookassa")
        assert sync_resp.status_code == 200
        payload = sync_resp.json()
        assert payload["updated_count"] >= 1
        prj104_after = next(
            p for p in payload["state"]["projects"] if p["project_id"] == "PRJ-104"
        )
        assert prj104_after["billing_status"] == "paid"
        assert prj104_after["yookassa_mismatch"] is False


def test_sync_yookassa_prioritizes_paid_or_pending_invoice_over_old_canceled_payment() -> None:
    """Синхронизация проверяет get_invoice и не откатывает счёт из-за старой отмены."""
    session = ControlTowerSession(settings=_build_test_settings())
    app = create_app(session=session)
    with TestClient(app) as client:
        # Привязываем активный pending счёт к PRJ-107 (у него есть старый canceled платёж)
        inv_pending_id = "inv-2eb90105-000f-5000-8000-18db35124105"
        session.crm_repo.update_billing_status(
            project_id="PRJ-107",
            billing_status=BillingStatus.UNBILLED,
            yookassa_invoice_id=inv_pending_id,
            yookassa_payment_id="2eb90107-000f-5000-8000-18db35124107",
        )
        sync_resp = client.post("/api/sync/yookassa")
        assert sync_resp.status_code == 200
        prj107 = next(
            p for p in sync_resp.json()["state"]["projects"] if p["project_id"] == "PRJ-107"
        )
        assert prj107["billing_status"] == "invoice_sent"
        assert prj107["yookassa_status"] == "pending"
        assert prj107["yookassa_payment_id"] is None

        # Теперь привязываем оплаченный счёт (status=succeeded + payment_details.id) к PRJ-108
        inv_paid_id = "inv-2eb90104-000f-5000-8000-18db35124104"
        session.crm_repo.update_billing_status(
            project_id="PRJ-108",
            billing_status=BillingStatus.UNBILLED,
            yookassa_invoice_id=inv_paid_id,
        )
        sync_resp2 = client.post("/api/sync/yookassa")
        assert sync_resp2.status_code == 200
        prj108 = next(
            p for p in sync_resp2.json()["state"]["projects"] if p["project_id"] == "PRJ-108"
        )
        assert prj108["billing_status"] == "paid"
        assert prj108["yookassa_status"] == "succeeded"
        assert prj108["yookassa_payment_id"] == "2eb90104-000f-5000-8000-18db35124104"

        # Имитируем временную ошибку get_invoice — PRJ-107 НЕ должен откатываться в unbilled!
        orig_batch = session.mcp_client.call_tools_batch

        async def _flaky_batch(
            calls: list[tuple[str, dict[str, object] | None]],
        ) -> list[dict[str, object] | Exception]:
            raw = await orig_batch(calls)
            return [
                MCPConnectionError("transient") if name == "get_invoice" else item
                for (name, _), item in zip(calls, raw, strict=True)
            ]

        session.mcp_client.call_tools_batch = _flaky_batch  # type: ignore[method-assign]
        sync_resp3 = client.post("/api/sync/yookassa")
        assert sync_resp3.status_code == 200
        prj107_after_err = next(
            p for p in sync_resp3.json()["state"]["projects"] if p["project_id"] == "PRJ-107"
        )
        assert prj107_after_err["billing_status"] == "invoice_sent"
        assert prj107_after_err["yookassa_status"] == "pending"
