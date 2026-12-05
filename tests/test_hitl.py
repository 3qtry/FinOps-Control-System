"""Автотесты код-уровня Human-in-the-loop (HITL) — Этап 4."""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from finops.agent import FinOpsAgent, HITLGate, classify_hitl_reply
from finops.config import PROJECT_ROOT, Settings
from finops.crm import JsonCRMRepository, NotificationGateway
from finops.domain import ActionStatus, BillingStatus
from finops.mcp import MockYooKassaMCPClient, MockYooKassaRESTClient

DEMO_CRM_PATH = PROJECT_ROOT / "tests" / "fixtures" / "mock_crm.json"
DEMO_EXPENSES_PATH = PROJECT_ROOT / "tests" / "fixtures" / "expenses.json"


def _make_llm_response(
    content: str | None = None,
    tool_calls: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> Any:
    """Создаёт минимальный объект ответа, совместимый с ``openai.types.chat.ChatCompletion``."""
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
    """Детерминированный фейковый OpenAI-клиент, возвращающий ответы по очереди."""

    def __init__(self, responses: list[Any], *, fail_on_call: int | None = None) -> None:
        self._responses = list(responses)
        self._fail_on_call = fail_on_call
        self.calls: int = 0
        self.captured_kwargs: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls += 1
        self.captured_kwargs.append(kwargs)
        if self._fail_on_call == self.calls:
            raise RuntimeError("Simulated LLM failure")
        if not self._responses:
            return _make_llm_response(content="Готово.")
        return self._responses.pop(0)


@pytest.fixture
def isolated_crm(tmp_path: Path) -> JsonCRMRepository:
    """Изолированная копия Mock CRM для тестов HITL."""
    copied = tmp_path / "mock_crm.json"
    shutil.copy2(DEMO_CRM_PATH, copied)
    return JsonCRMRepository(copied)


def test_classify_hitl_reply_handles_confirmations_and_rejections() -> None:
    """Классификатор корректно отличает подтверждения, отказы и обычные вопросы."""
    assert classify_hitl_reply("Да") == "approve"
    assert classify_hitl_reply("Да, выставляй счета!") == "approve"
    assert classify_hitl_reply("Подтверждаю") == "approve"
    assert classify_hitl_reply("yes") == "approve"

    assert classify_hitl_reply("Нет") == "reject"
    assert classify_hitl_reply("Отмена") == "reject"
    assert classify_hitl_reply("Не надо выставлять") == "reject"

    assert classify_hitl_reply("Покажи прогноз кассового разрыва") == "none"


def test_hitl_gate_deduplicates_and_resolves_crm_context(
    isolated_crm: JsonCRMRepository,
) -> None:
    """HITLGate подтягивает данные проекта из CRM и защищает очередь от дублей."""
    gate = HITLGate()
    first = gate.intercept(
        "create_payment",
        {
            "amount": {"value": "45000.00", "currency": "RUB"},
            "description": "Оплата по заказу ORD-2026-107",
        },
        crm_repo=isolated_crm,
    )
    duplicate = gate.intercept(
        "create_payment",
        {
            "amount": {"value": "45000.00", "currency": "RUB"},
            "description": "Оплата по заказу ORD-2026-107",
        },
        crm_repo=isolated_crm,
    )

    assert first.action_id == duplicate.action_id
    assert len(gate.pending_actions) == 1
    assert first.project_id == "PRJ-107"
    assert first.client_name == "ООО «МаркетФлоу»"
    assert first.amount == Decimal("45000.00")


async def test_write_tools_are_physically_blocked_without_approval(
    isolated_crm: JsonCRMRepository,
) -> None:
    """Гарантирует, что агент НЕ может создать платёж, списать холд или отправить письмо без Да."""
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

    initial_payments_count = len((await mock_mcp.call_tool("get_payments_list", {}))["items"])

    fake_llm = ScriptedLLMClient(
        [
            _make_llm_response(
                content="Пробую создать платёж, списать холд и отправить письмо клиенту.",
                tool_calls=[
                    (
                        "call-1",
                        "create_payment",
                        {
                            "amount": {"value": "45000.00", "currency": "RUB"},
                            "description": "Оплата заказа ORD-2026-107",
                        },
                    ),
                    (
                        "call-2",
                        "yookassa_capture_payment",
                        {"payment_id": "2eb90113-000f-5000-8000-18db35124113"},
                    ),
                    (
                        "call-3",
                        "send_client_notification",
                        {
                            "project_id": "PRJ-107",
                            "subject": "Повторная ссылка на оплату",
                            "body": "Направляем обновлённую ссылку.",
                        },
                    ),
                ],
            ),
            _make_llm_response(
                content="Подготовил 3 действия. Подтвердить выполнение? (Да/Нет)",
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

    turn = await agent.handle_message("Выставь счёт по PRJ-107 и спиши холд PRJ-113")

    # Все 3 операции перехвачены и ожидают подтверждения
    assert len(turn.pending_actions) == 3
    assert all(a.status == ActionStatus.PENDING for a in turn.pending_actions)
    assert any(step.step_type == "hitl_pause" for step in turn.steps)

    # НИ ОДНА реальная мутация не произошла!
    after_payments = (await mock_mcp.call_tool("get_payments_list", {}))["items"]
    assert len(after_payments) == initial_payments_count
    hold_payment = await mock_mcp.call_tool(
        "get_payment",
        {"payment_id": "2eb90113-000f-5000-8000-18db35124113"},
    )
    assert hold_payment["status"] == "waiting_for_capture"
    assert len(gateway.list_sent()) == 0

    # Отклоняем через текстовый ответ "Нет"
    reject_turn = await agent.handle_message("Нет, отмена")
    assert len(reject_turn.pending_actions) == 0
    assert "отменены" in reject_turn.reply.lower()

    # Убеждаемся, что после отклонения CRM и ЮKassa не изменились
    prj_107 = isolated_crm.get_project("PRJ-107")
    assert prj_107 is not None
    assert prj_107.billing_status == BillingStatus.UNBILLED
    assert len(gateway.list_sent()) == 0


async def test_empty_reply_after_tool_call_triggers_summary_nudge(
    isolated_crm: JsonCRMRepository,
) -> None:
    """При пустом ответе после вызова инструментов агент запрашивает итоговую сводку."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        llm_base_url="http://localhost:11434/v1",
        llm_api_key="ollama",
        crm_data_path=isolated_crm.file_path,
        expenses_data_path=DEMO_EXPENSES_PATH,
    )
    mock_mcp = MockYooKassaMCPClient(env="test")
    mock_rest = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")

    fake_llm = ScriptedLLMClient(
        [
            _make_llm_response(
                content="",
                tool_calls=[("c-1", "crm_list_projects", {"work_status": "completed"})],
            ),
            # Модель вернула пустой ответ после tool_result (как бывает у 7B)
            _make_llm_response(content=""),
            # Повторный запрос без tools возвращает нормальный отчёт
            _make_llm_response(content="Найдено 3 неоплаченных проекта на сумму 150 000 RUB."),
        ]
    )

    agent = FinOpsAgent(
        settings=settings,
        crm_repo=isolated_crm,
        mcp_client=mock_mcp,
        rest_client=mock_rest,
        llm_client=fake_llm,
    )
    turn = await agent.handle_message("Покажи завершённые проекты")

    assert "150 000 RUB" in turn.reply
    assert turn.reply != "Готово."
    assert "tools" not in fake_llm.captured_kwargs[2]


async def test_duplicate_tool_call_loop_is_stopped_cleanly(
    isolated_crm: JsonCRMRepository,
) -> None:
    """Повторный вызов одного и того же инструмента блокируется и не зацикливает агента."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=isolated_crm.file_path,
        expenses_data_path=DEMO_EXPENSES_PATH,
    )
    mock_mcp = MockYooKassaMCPClient(env="test")
    mock_rest = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")

    # Имитируем зацикленную модель, трижды подряд вызывающую одинаковый crm_list_projects
    fake_llm = ScriptedLLMClient(
        [
            _make_llm_response(
                tool_calls=[("c-1", "crm_list_projects", {"work_status": "completed"})],
            ),
            _make_llm_response(
                tool_calls=[("c-2", "crm_list_projects", {"work_status": "completed"})],
            ),
            _make_llm_response(
                tool_calls=[("c-3", "crm_list_projects", {"work_status": "completed"})],
            ),
            _make_llm_response(content="Итоговый отчёт после выхода из цикла."),
        ]
    )

    agent = FinOpsAgent(
        settings=settings,
        crm_repo=isolated_crm,
        mcp_client=mock_mcp,
        rest_client=mock_rest,
        llm_client=fake_llm,
    )
    turn = await agent.handle_message("Сделай сверку")

    assert turn.reply == "Итоговый отчёт после выхода из цикла."
    # Инструмент реально вызвался ровно 1 раз, а не 8–10!
    actual_calls = [s for s in turn.steps if s.step_type == "tool_call"]
    assert len(actual_calls) == 1
    assert fake_llm.calls == 4


async def test_missing_api_key_returns_clear_error_message(
    isolated_crm: JsonCRMRepository,
) -> None:
    """Если LLM_API_KEY пустой, агент возвращает понятную ошибку и не портит историю."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        llm_base_url="https://api.teamorouter.com/v1",
        llm_api_key="",
        llm_model="deepseek-v4.1-flash",
        crm_data_path=isolated_crm.file_path,
        expenses_data_path=DEMO_EXPENSES_PATH,
    )
    mock_mcp = MockYooKassaMCPClient(env="test")
    mock_rest = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")

    agent = FinOpsAgent(
        settings=settings,
        crm_repo=isolated_crm,
        mcp_client=mock_mcp,
        rest_client=mock_rest,
    )
    turn = await agent.handle_message("Привет")

    assert "[Ошибка]" in turn.reply
    assert "LLM_API_KEY" in turn.reply


async def test_llm_error_rolls_back_history_cleanly(
    isolated_crm: JsonCRMRepository,
) -> None:
    """При ошибке LLM незавершённый ход откатывается из истории, не ломая следующий запрос."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=isolated_crm.file_path,
        expenses_data_path=DEMO_EXPENSES_PATH,
    )
    mock_mcp = MockYooKassaMCPClient(env="test")
    mock_rest = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")

    fake_llm = ScriptedLLMClient(
        [_make_llm_response(content="Успешный ответ после сбоя.")],
        fail_on_call=1,
    )
    agent = FinOpsAgent(
        settings=settings,
        crm_repo=isolated_crm,
        mcp_client=mock_mcp,
        rest_client=mock_rest,
        llm_client=fake_llm,
    )
    await agent.initialize()
    initial_history_len = len(agent.history)

    failed_turn = await agent.handle_message("Первый запрос с ошибкой")
    assert "[Ошибка]" in failed_turn.reply
    assert len(agent.history) == initial_history_len

    ok_turn = await agent.handle_message("Второй запрос")
    assert ok_turn.reply == "Успешный ответ после сбоя."


async def test_inline_json_tool_call_in_markdown_is_captured_by_hitl(
    isolated_crm: JsonCRMRepository,
) -> None:
    """Если модель вывела write-инструмент как JSON-блок в тексте, HITL всё равно его ловит."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=isolated_crm.file_path,
        expenses_data_path=DEMO_EXPENSES_PATH,
    )
    mock_mcp = MockYooKassaMCPClient(env="test")
    mock_rest = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")

    inline_markdown = (
        "Подготовил списание холда по PRJ-113:\n\n"
        "```json\n"
        '{"name": "yookassa_capture_payment", '
        '"arguments": {"payment_id": "2eb90113-000f-5000-8000-18db35124113"}}\n'
        "```"
    )
    fake_llm = ScriptedLLMClient(
        [
            _make_llm_response(content=inline_markdown),
            _make_llm_response(
                content="Подготовил списание холда 90 000 RUB по PRJ-113. Подтвердите ниже."
            ),
        ]
    )
    agent = FinOpsAgent(
        settings=settings,
        crm_repo=isolated_crm,
        mcp_client=mock_mcp,
        rest_client=mock_rest,
        llm_client=fake_llm,
    )

    turn = await agent.handle_message("Спиши холд по PRJ-113")
    assert len(turn.pending_actions) == 1
    assert turn.pending_actions[0].tool_name == "yookassa_capture_payment"
    assert turn.pending_actions[0].project_id == "PRJ-113"
    assert "```json" not in turn.reply


async def test_hackathon_mcp_deduplicates_refund_tool_and_attaches_54fz_receipt(
    isolated_crm: JsonCRMRepository,
) -> None:
    """На Хакатон MCP используется нативный create_refund, а при 54-ФЗ чек добавляется сам."""
    settings = Settings(
        _env_file=None,
        mock_mcp=True,
        yookassa_env="test",
        crm_data_path=isolated_crm.file_path,
        expenses_data_path=DEMO_EXPENSES_PATH,
    )
    mock_mcp = MockYooKassaMCPClient(env="test", hackathon=True)
    mock_rest = MockYooKassaRESTClient(mock_mcp=mock_mcp, env="test")
    agent = FinOpsAgent(
        settings=settings,
        crm_repo=isolated_crm,
        mcp_client=mock_mcp,
        rest_client=mock_rest,
        llm_client=ScriptedLLMClient([]),
    )
    await agent.initialize()
    tool_names = {str(d["function"]["name"]) for d in agent._tool_definitions}
    assert "create_refund" in tool_names
    assert "get_receipts" in tool_names
    assert "yookassa_create_refund" not in tool_names

    gate = HITLGate()
    action = gate.intercept(
        "create_refund",
        {
            "payment_id": "2eb90102-000f-5000-8000-18db35124102",
            "amount": {"value": "15000.00", "currency": "RUB"},
            "description": "Частичный возврат PRJ-102",
        },
        crm_repo=isolated_crm,
        auto_attach_receipt=True,
    )
    assert action.project_id == "PRJ-102"
    assert "receipt" in action.arguments
    assert action.arguments["receipt"]["customer"]["email"] == "ap@fintrack-invest.ru"
    assert action.arguments["receipt"]["internet"] is True
    assert action.arguments["receipt"]["items"][0]["measure"] == "piece"
    assert "(с чеком 54-ФЗ)" in action.summary
