"""End-to-end автотест Core Demo Flow (сверка + CoT + HITL + API v3 + CRM sync)."""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from finops.agent import FinOpsAgent
from finops.config import PROJECT_ROOT, Settings
from finops.crm import JsonCRMRepository, NotificationGateway, crm_get_cashflow_forecast
from finops.domain import ActionStatus, BillingStatus
from finops.mcp import MockYooKassaMCPClient, MockYooKassaRESTClient

DEMO_CRM_PATH = PROJECT_ROOT / "tests" / "fixtures" / "mock_crm.json"
DEMO_EXPENSES_PATH = PROJECT_ROOT / "tests" / "fixtures" / "expenses.json"


def _make_llm_response(
    content: str | None = None,
    tool_calls: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> Any:
    formatted_calls = [
        SimpleNamespace(
            id=tc_id,
            function=SimpleNamespace(
                name=name,
                arguments=json.dumps(args, ensure_ascii=False),
            ),
        )
        for tc_id, name, args in (tool_calls or [])
    ]
    message = SimpleNamespace(content=content, tool_calls=formatted_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class ScriptedLLMClient:
    """Сценарный фейковый LLM-клиент для воспроизводимого E2E-теста Core Demo Flow."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **_kwargs: Any) -> Any:
        if not self._responses:
            return _make_llm_response(content="Сверка завершена.")
        return self._responses.pop(0)


@pytest.fixture
def isolated_crm(tmp_path: Path) -> JsonCRMRepository:
    copied = tmp_path / "mock_crm.json"
    shutil.copy2(DEMO_CRM_PATH, copied)
    return JsonCRMRepository(copied)


async def test_core_demo_flow_end_to_end(isolated_crm: JsonCRMRepository) -> None:
    """Полный сценарий из ТЗ: сверка, синхронизация PRJ-104, холд PRJ-113 и 3 счёта на 150k."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=isolated_crm.file_path,
        expenses_data_path=DEMO_EXPENSES_PATH,
    )
    mock_mcp = MockYooKassaMCPClient(env="test")
    mock_rest = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")
    gateway = NotificationGateway()

    fake_llm = ScriptedLLMClient(
        [
            # Шаг 1: Агент читает CRM и платежи ЮKassa MCP
            _make_llm_response(
                content="Сначала загружу завершённые проекты из CRM и список платежей из ЮKassa.",
                tool_calls=[
                    ("tc-1", "crm_list_projects", {"work_status": "completed"}),
                    ("tc-2", "get_payments_list", {}),
                ],
            ),
            # Шаг 2: Агент синхронизирует оплаченный PRJ-104 в CRM и готовит 4 write-операции
            _make_llm_response(
                content=(
                    "Найдено расхождение по PRJ-104 (оплачен в ЮKassa), активный холд по PRJ-113 "
                    "и 3 неоплаченных проекта PRJ-107, PRJ-108, PRJ-109 на 150 000 RUB."
                ),
                tool_calls=[
                    (
                        "tc-3",
                        "crm_update_billing_status",
                        {
                            "project_id": "PRJ-104",
                            "billing_status": "paid",
                            "yookassa_payment_id": "2eb90104-000f-5000-8000-18db35124104",
                        },
                    ),
                    (
                        "tc-4",
                        "create_payment",
                        {
                            "amount": {"value": "45000.00", "currency": "RUB"},
                            "description": "Оплата заказа ORD-2026-107 (PRJ-107)",
                            "metadata": {"order_id": "ORD-2026-107", "project_id": "PRJ-107"},
                        },
                    ),
                    (
                        "tc-5",
                        "create_payment",
                        {
                            "amount": {"value": "65000.00", "currency": "RUB"},
                            "description": "Оплата заказа ORD-2026-108 (PRJ-108)",
                            "metadata": {"order_id": "ORD-2026-108", "project_id": "PRJ-108"},
                        },
                    ),
                    (
                        "tc-6",
                        "create_payment",
                        {
                            "amount": {"value": "40000.00", "currency": "RUB"},
                            "description": "Оплата заказа ORD-2026-109 (PRJ-109)",
                            "metadata": {"order_id": "ORD-2026-109", "project_id": "PRJ-109"},
                        },
                    ),
                    (
                        "tc-7",
                        "yookassa_capture_payment",
                        {"payment_id": "2eb90113-000f-5000-8000-18db35124113"},
                    ),
                ],
            ),
            # Шаг 3: Агент останавливается и просит подтверждения пользователя
            _make_llm_response(
                content=(
                    "Я нашёл 3 завершённых проекта без оплаты (PRJ-107, PRJ-108, PRJ-109) на "
                    "сумму 150 000 RUB и 1 эскроу-холд (PRJ-113) на 90 000 RUB. "
                    "Подтвердить выполнение? (Да/Нет)"
                ),
            ),
        ]
    )

    agent = FinOpsAgent(
        settings=settings,
        crm_repo=isolated_crm,
        mcp_client=mock_mcp,
        rest_client=mock_rest,
        notification_gateway=gateway,
        llm_client=fake_llm,
    )

    # Ход 1: Запускаем Core Demo Flow промпт
    turn_1 = await agent.handle_message(
        "Сделай сверку за последнюю неделю. Найди все проекты, по которым работы завершены, "
        "но оплата ещё не поступила. Проверь счета в ЮKassa и спроси подтверждения."
    )

    assert len(turn_1.pending_actions) == 4
    assert {a.project_id for a in turn_1.pending_actions} == {
        "PRJ-107",
        "PRJ-108",
        "PRJ-109",
        "PRJ-113",
    }
    # PRJ-104 уже синхронизирован в CRM как paid
    prj_104 = isolated_crm.get_project("PRJ-104")
    assert prj_104 is not None
    assert prj_104.billing_status == BillingStatus.PAID

    # В CoT-логах зафиксированы мысли, вызовы инструментов, результаты и HITL-паузы
    step_types = {step.step_type for step in turn_1.steps}
    assert {"thought", "tool_call", "tool_result", "hitl_pause"}.issubset(step_types)

    # Ход 2: Пользователь подтверждает ("Да")
    turn_2 = await agent.handle_message("Да")

    assert len(turn_2.pending_actions) == 0
    assert len(turn_2.executed_actions) == 4
    assert all(a.status == ActionStatus.EXECUTED for a in turn_2.executed_actions)

    # Проверяем, что созданы 3 ссылки на оплату и обновлены статусы в CRM
    for pid in ("PRJ-107", "PRJ-108", "PRJ-109"):
        prj = isolated_crm.get_project(pid)
        assert prj is not None
        assert prj.billing_status == BillingStatus.INVOICE_SENT
        assert prj.payment_url is not None
        assert prj.payment_url in turn_2.reply

    # Проверяем, что холд PRJ-113 списан в ЮKassa и помечен PAID в CRM
    prj_113 = isolated_crm.get_project("PRJ-113")
    assert prj_113 is not None
    assert prj_113.billing_status == BillingStatus.PAID

    captured_payment = await mock_mcp.call_tool(
        "get_payment",
        {"payment_id": "2eb90113-000f-5000-8000-18db35124113"},
    )
    assert captured_payment["status"] == "succeeded"

    # Проверяем эффект на Cash Flow: подтверждённые поступления выросли с 290k до 465k!
    forecast = crm_get_cashflow_forecast(
        isolated_crm,
        DEMO_EXPENSES_PATH,
        horizon_days=14,
        reference_date=date(2026, 12, 3),
    )
    assert forecast["confirmed_cash_inflows"] == "465000.00"
    assert forecast["cash_gap_amount"] == "105000.00"
    assert forecast["gap_closable_by_collections"] is True
