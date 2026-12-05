"""Оркестратор AI-агента FinOps Control System с трассировкой CoT и HITL."""

from __future__ import annotations

import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import uuid4

from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from finops.agent.hitl import HITLGate, _resolve_crm_project, classify_hitl_reply
from finops.agent.prompts import build_system_prompt
from finops.config import Settings
from finops.crm import (
    CRM_TOOL_NAMES,
    CRMRepository,
    NotificationGateway,
    execute_crm_tool,
    get_crm_tool_definitions,
)
from finops.domain import ActionStatus, AgentStep, BillingStatus, PendingAction
from finops.logging_setup import get_logger
from finops.mcp import (
    GOOGLE_DRIVE_TOOL_NAMES,
    REST_API_TOOL_NAMES,
    GoogleDriveMCPBridge,
    MCPCapabilities,
    MCPToolDescriptor,
    YooKassaMCPClient,
    YooKassaRESTClient,
    build_default_receipt,
    execute_yookassa_rest_tool,
    get_yookassa_rest_tool_definitions,
    mcp_tools_to_openai_definitions,
)

logger = get_logger(__name__)

_FENCED_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass(slots=True)
class _NormalizedToolCall:
    """Единое представление вызова инструмента от OpenAI-compatible API."""

    id: str
    name: str
    arguments_raw: str


@dataclass(slots=True)
class _NormalizedLLMResponse:
    """Единый результат одного запроса к LLM."""

    content: str
    tool_calls: list[_NormalizedToolCall]


class AgentTurnResult(BaseModel):
    """Результат одного хода диалога с AI-агентом (ответ + CoT-логи + состояние HITL)."""

    reply: str = Field(..., description="Финальный текстовый ответ агента пользователю.")
    steps: list[AgentStep] = Field(
        default_factory=list,
        description="Полная трассировка рассуждений и вызовов инструментов (CoT).",
    )
    pending_actions: list[PendingAction] = Field(
        default_factory=list,
        description="Список действий, ожидающих подтверждения человека.",
    )
    executed_actions: list[PendingAction] = Field(
        default_factory=list,
        description="Список действий, выполненных в рамках этого хода после подтверждения.",
    )


def _preview_json(data: Any, max_chars: int = 320) -> str:
    """Формирует компактное текстовое превью результата инструмента для CoT-панели."""
    try:
        serialized = json.dumps(data, ensure_ascii=False)
    except TypeError:
        serialized = str(data)
    if len(serialized) <= max_chars:
        return serialized
    return serialized[: max_chars - 1] + "…"


def _extract_result_url(payload: dict[str, Any]) -> str | None:
    """Извлекает ссылку на оплату из ответа ``create_payment`` или ``create_invoice``."""
    direct = payload.get("confirmation_url") or payload.get("url") or payload.get("payment_url")
    if isinstance(direct, str) and direct:
        return direct
    confirmation = payload.get("confirmation")
    if isinstance(confirmation, dict):
        nested = confirmation.get("confirmation_url")
        if isinstance(nested, str) and nested:
            return nested
    delivery = payload.get("delivery_method")
    if isinstance(delivery, dict):
        nested_url = delivery.get("url")
        if isinstance(nested_url, str) and nested_url:
            return nested_url
    return None


def _normalize_openai_response(response: Any) -> _NormalizedLLMResponse:
    """Приводит ответ ``ChatCompletion`` (OpenAI-compatible API) к единому виду."""
    message = response.choices[0].message
    content_text = (message.content or "").strip()
    tool_calls: list[_NormalizedToolCall] = []
    for tc in list(message.tool_calls or []):
        raw_args = tc.function.arguments
        args_str = (
            raw_args
            if isinstance(raw_args, str)
            else json.dumps(raw_args or {}, ensure_ascii=False)
        )
        tool_calls.append(
            _NormalizedToolCall(
                id=str(tc.id or f"call_{uuid4().hex[:8]}"),
                name=str(tc.function.name),
                arguments_raw=args_str,
            )
        )
    return _NormalizedLLMResponse(content=content_text, tool_calls=tool_calls)


def _extract_inline_tool_calls(
    content_text: str,
    known_tool_names: set[str],
) -> tuple[str, list[_NormalizedToolCall]]:
    """Извлекает вызовы инструментов, если модель вывела их как JSON-блок в тексте."""
    if not content_text or "{" not in content_text:
        return content_text, []

    extracted: list[_NormalizedToolCall] = []

    def _replace_match(match: re.Match[str]) -> str:
        raw_block = match.group(1)
        try:
            parsed = json.loads(raw_block)
        except json.JSONDecodeError:
            return match.group(0)

        if not isinstance(parsed, dict):
            return match.group(0)

        name = parsed.get("name")
        arguments = parsed.get("arguments")
        if isinstance(name, str) and name in known_tool_names and isinstance(arguments, dict):
            extracted.append(
                _NormalizedToolCall(
                    id=f"inline_{uuid4().hex[:8]}",
                    name=name,
                    arguments_raw=json.dumps(arguments, ensure_ascii=False),
                )
            )
            return ""
        return match.group(0)

    cleaned_text = _FENCED_JSON_BLOCK_RE.sub(_replace_match, content_text).strip()
    return cleaned_text, extracted


class FinOpsAgent:
    """Главный оркестратор FinOps Control System.

    Объединяет OpenAI-compatible API LLM (например, ``deepseek-v4.1-flash`` через
    TeamoRouter), динамические инструменты ЮKassa MCP, расширенные операции ЮKassa
    REST API v3, Mock CRM, прогноз кассового разрыва, шлюз уведомлений и HITL.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        crm_repo: CRMRepository,
        mcp_client: YooKassaMCPClient,
        rest_client: YooKassaRESTClient,
        google_drive_mcp: GoogleDriveMCPBridge | None = None,
        notification_gateway: NotificationGateway | None = None,
        hitl_gate: HITLGate | None = None,
        llm_client: Any | None = None,
        max_iterations: int = 8,
    ) -> None:
        self._settings = settings
        self._crm_repo = crm_repo
        self._mcp_client = mcp_client
        self._rest_client = rest_client
        self._google_drive_mcp = google_drive_mcp
        self._notification_gateway = notification_gateway or NotificationGateway()
        self._hitl = hitl_gate or HITLGate()
        self._max_iterations = max_iterations
        self._injected_llm_client: Any | None = llm_client

        self._capabilities: MCPCapabilities | None = None
        self._yookassa_mcp_tools: list[MCPToolDescriptor] = []
        self._google_drive_tool_names: list[str] = []
        self._fiscalization_enabled: bool = False
        self._tool_definitions: list[dict[str, Any]] = []
        self._messages: list[dict[str, Any]] = []

    @asynccontextmanager
    async def _acquire_llm_client(self) -> AsyncIterator[Any]:
        """Создаёт и чисто закрывает ``AsyncOpenAI`` внутри текущего event loop."""
        if self._injected_llm_client is not None:
            yield self._injected_llm_client
            return

        api_key = self._settings.llm_api_key.get_secret_value().strip()
        if not api_key or api_key == "PASTE_YOUR_TEAMOROUTER_API_KEY_HERE":
            raise ValueError(
                "Не задан LLM_API_KEY в файле .env. "
                "Укажите API-ключ вашего OpenAI-compatible роутера и перезапустите приложение."
            )

        async with AsyncOpenAI(
            base_url=self._settings.llm_base_url,
            api_key=api_key,
            timeout=self._settings.llm_timeout_seconds,
        ) as client:
            yield client

    async def _call_llm(
        self,
        llm_client: Any,
        *,
        include_tools: bool = True,
    ) -> _NormalizedLLMResponse:
        """Выполняет запрос к OpenAI-compatible Chat Completions API."""
        request_kwargs: dict[str, Any] = {
            "model": self._settings.llm_model,
            "messages": self._messages,
            "temperature": self._settings.llm_temperature,
        }
        if include_tools:
            request_kwargs["tools"] = self._tool_definitions
            request_kwargs["tool_choice"] = "auto"
        raw_response = await llm_client.chat.completions.create(**request_kwargs)
        return _normalize_openai_response(raw_response)

    @property
    def capabilities(self) -> MCPCapabilities | None:
        """Кэшированные возможности подключённого MCP-сервера."""
        return self._capabilities

    @property
    def fiscalization_enabled(self) -> bool:
        """Включена ли онлайн-касса (чеки 54-ФЗ) в подключённом магазине ЮKassa."""
        return self._fiscalization_enabled

    @property
    def google_drive_tools(self) -> list[str]:
        """Список подключённых MCP-инструментов Google Drive / Sheets."""
        return list(self._google_drive_tool_names)

    @property
    def hitl(self) -> HITLGate:
        """Доступ к очереди Human-in-the-loop (для UI и тестов)."""
        return self._hitl

    @property
    def notification_gateway(self) -> NotificationGateway:
        """Шлюз клиентских уведомлений."""
        return self._notification_gateway

    @property
    def history(self) -> list[dict[str, Any]]:
        """Текущая история сообщений."""
        return list(self._messages)

    async def initialize(self) -> MCPCapabilities:
        """Загружает инструменты с ЮKassa MCP и Google Drive MCP и собирает системный промпт."""
        mcp_tools = await self._mcp_client.list_tools()
        capabilities = await self._mcp_client.get_capabilities()
        self._capabilities = capabilities
        self._yookassa_mcp_tools = mcp_tools

        self._fiscalization_enabled = False
        if not capabilities.is_mock and self._settings.has_api_credentials:
            try:
                shop_info = await self._rest_client.get_shop_info()
                fiscalization = shop_info.get("fiscalization")
                if isinstance(fiscalization, dict):
                    self._fiscalization_enabled = bool(fiscalization.get("enabled", False))
                else:
                    self._fiscalization_enabled = bool(
                        shop_info.get("fiscalization_enabled", False)
                    )
            except Exception as exc:
                logger.warning("Не удалось определить статус фискализации через /v3/me: %s", exc)

        await self.refresh_tools()
        logger.info(
            "Агент инициализирован: %d инструментов (%d ЮKassa MCP, %d Google Drive MCP, "
            "54-ФЗ=%s), модель=%s",
            len(self._tool_definitions),
            len(mcp_tools),
            len(self._google_drive_tool_names),
            self._fiscalization_enabled,
            self._settings.llm_model,
        )
        return capabilities

    async def refresh_tools(self) -> None:
        """Пересобирает каталог инструментов и системный промпт (например, после входа в Google)."""
        if self._capabilities is None:
            return

        gdrive_descriptors: list[MCPToolDescriptor] = []
        if self._google_drive_mcp is not None and self._google_drive_mcp.is_available:
            gdrive_descriptors = await self._google_drive_mcp.list_tools()
        self._google_drive_tool_names = [t.name for t in gdrive_descriptors]

        rest_definitions = get_yookassa_rest_tool_definitions()
        if self._capabilities.supports_refunds_create:
            rest_definitions = [
                d
                for d in rest_definitions
                if d["function"]["name"] != "yookassa_create_refund"
            ]

        combined: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for definition in (
            mcp_tools_to_openai_definitions(self._yookassa_mcp_tools)
            + mcp_tools_to_openai_definitions(gdrive_descriptors)
            + rest_definitions
            + get_crm_tool_definitions()
        ):
            name = str(definition["function"]["name"])
            if name not in seen_names:
                seen_names.add(name)
                combined.append(definition)

        self._tool_definitions = combined
        system_prompt = build_system_prompt(
            self._capabilities,
            yookassa_env=self._settings.yookassa_env,
            fiscalization_enabled=self._fiscalization_enabled,
            google_drive_tools=self._google_drive_tool_names,
        )
        if not self._messages:
            self._messages = [{"role": "system", "content": system_prompt}]
        else:
            self._messages[0] = {"role": "system", "content": system_prompt}

    def reset_conversation(self) -> None:
        """Сбрасывает историю диалога и очередь HITL (сохраняя инициализацию)."""
        self._hitl.clear()
        if self._messages and self._messages[0].get("role") == "system":
            self._messages = [self._messages[0]]
        else:
            self._messages = []

    async def handle_message(self, user_text: str) -> AgentTurnResult:
        """Обрабатывает сообщение пользователя в цикле Tool Calling с записью CoT."""
        if self._capabilities is None or not self._messages:
            await self.initialize()

        if self._hitl.has_pending:
            decision = classify_hitl_reply(user_text)
            if decision == "approve":
                self._messages.append({"role": "user", "content": user_text})
                return await self.confirm_pending_actions()
            if decision == "reject":
                self._messages.append({"role": "user", "content": user_text})
                return self.reject_pending_actions()

        history_checkpoint = len(self._messages)
        self._messages.append({"role": "user", "content": user_text})
        steps: list[AgentStep] = []
        had_tool_calls = False
        seen_calls: set[tuple[str, str]] = set()
        consecutive_duplicate_rounds = 0

        try:
            async with self._acquire_llm_client() as llm_client:
                for _iteration in range(self._max_iterations):
                    normalized = await self._call_llm(llm_client, include_tools=True)

                    content_text = normalized.content
                    tool_calls = normalized.tool_calls

                    if not tool_calls and content_text:
                        known_names = {
                            str(d["function"]["name"]) for d in self._tool_definitions
                        }
                        cleaned_text, inline_calls = _extract_inline_tool_calls(
                            content_text,
                            known_names,
                        )
                        if inline_calls:
                            content_text = cleaned_text
                            tool_calls = inline_calls

                    if not tool_calls:
                        if not content_text and had_tool_calls:
                            content_text = await self._request_final_summary(llm_client, steps)

                        final_reply = content_text or self._build_fallback_reply_from_steps(steps)
                        self._messages.append({"role": "assistant", "content": final_reply})
                        return AgentTurnResult(
                            reply=final_reply,
                            steps=steps,
                            pending_actions=self._hitl.pending_actions,
                        )

                    had_tool_calls = True
                    if content_text:
                        steps.append(
                            AgentStep(
                                step_type="thought",
                                title="Рассуждение агента",
                                output_preview=content_text[:400],
                            )
                        )

                    assistant_entry: dict[str, Any] = {
                        "role": "assistant",
                        "content": content_text,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": tc.arguments_raw,
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                    self._messages.append(assistant_entry)

                    all_duplicates_this_round = True
                    for tc in tool_calls:
                        tool_name = tc.name
                        parsed_args, parse_error = self._parse_tool_arguments(tc.arguments_raw)
                        canonical_key = (
                            tool_name,
                            json.dumps(parsed_args, sort_keys=True, ensure_ascii=False),
                        )

                        if parse_error is None and canonical_key in seen_calls:
                            tool_output: dict[str, Any] = {
                                "warning": "duplicate_tool_call",
                                "message": (
                                    f"Инструмент '{tool_name}' с этими аргументами уже вызывался "
                                    "в этом ходе и результат уже есть выше. НЕ вызывай его снова: "
                                    "переходи к следующему шагу или напиши итоговый ответ."
                                ),
                            }
                            steps.append(
                                AgentStep(
                                    step_type="thought",
                                    title=f"Защита от повтора `{tool_name}`",
                                    tool_name=tool_name,
                                    output_preview="Повторный идентичный вызов заблокирован.",
                                )
                            )
                        else:
                            all_duplicates_this_round = False
                            if parse_error is None:
                                seen_calls.add(canonical_key)

                            steps.append(
                                AgentStep(
                                    step_type="tool_call",
                                    title=f"Вызов инструмента `{tool_name}`",
                                    tool_name=tool_name,
                                    arguments=parsed_args,
                                )
                            )

                            if parse_error is not None:
                                tool_output = {"error": parse_error}
                                steps.append(
                                    AgentStep(
                                        step_type="error",
                                        title=f"Некорректные аргументы `{tool_name}`",
                                        tool_name=tool_name,
                                        output_preview=parse_error,
                                    )
                                )
                            elif self._hitl.requires_approval(tool_name):
                                action = self._hitl.intercept(
                                    tool_name,
                                    parsed_args,
                                    crm_repo=self._crm_repo,
                                    auto_attach_receipt=self._fiscalization_enabled,
                                )
                                tool_output = self._hitl.build_tool_pause_response(action)
                                steps.append(
                                    AgentStep(
                                        step_type="hitl_pause",
                                        title=f"HITL-пауза: {action.summary}",
                                        tool_name=tool_name,
                                        arguments=action.arguments,
                                        output_preview=(
                                            f"Действие #{action.action_id} ожидает подтверждения."
                                        ),
                                    )
                                )
                            else:
                                call_start = time.perf_counter()
                                tool_output, is_err = await self._execute_tool_directly(
                                    tool_name,
                                    parsed_args,
                                )
                                elapsed_ms = int((time.perf_counter() - call_start) * 1000)
                                steps.append(
                                    AgentStep(
                                        step_type="error" if is_err else "tool_result",
                                        title=(
                                            f"Ошибка `{tool_name}`"
                                            if is_err
                                            else f"Результат `{tool_name}`"
                                        ),
                                        tool_name=tool_name,
                                        output_preview=_preview_json(tool_output),
                                        duration_ms=elapsed_ms,
                                    )
                                )

                        self._messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tool_name,
                                "content": json.dumps(tool_output, ensure_ascii=False),
                            }
                        )

                    if all_duplicates_this_round:
                        consecutive_duplicate_rounds += 1
                        if consecutive_duplicate_rounds >= 2:
                            summary = await self._request_final_summary(llm_client, steps)
                            final_reply = summary or self._build_fallback_reply_from_steps(steps)
                            self._messages.append({"role": "assistant", "content": final_reply})
                            return AgentTurnResult(
                                reply=final_reply,
                                steps=steps,
                                pending_actions=self._hitl.pending_actions,
                            )
                    else:
                        consecutive_duplicate_rounds = 0

                final_summary = await self._request_final_summary(llm_client, steps)
        except Exception as exc:
            del self._messages[history_checkpoint:]
            error_msg = (
                f"Ошибка обращения к LLM ({self._settings.llm_model} @ "
                f"{self._settings.llm_base_url}): {exc}"
            )
            steps.append(
                AgentStep(
                    step_type="error",
                    title="Ошибка запроса к LLM",
                    output_preview=error_msg,
                )
            )
            return AgentTurnResult(
                reply=f"[Ошибка] {error_msg}",
                steps=steps,
                pending_actions=self._hitl.pending_actions,
            )

        fallback_reply = final_summary or self._build_fallback_reply_from_steps(steps)
        self._messages.append({"role": "assistant", "content": fallback_reply})
        return AgentTurnResult(
            reply=fallback_reply,
            steps=steps,
            pending_actions=self._hitl.pending_actions,
        )

    async def _request_final_summary(
        self,
        llm_client: Any,
        steps: list[AgentStep],
    ) -> str:
        """Запрашивает финальный текстовый отчёт без вызова новых инструментов."""
        nudge_msg = {
            "role": "user",
            "content": (
                "На основе полученных выше результатов сформулируй подробный итоговый отчёт "
                "на русском языке простым бизнес-языком (ID проектов, клиенты, суммы и "
                "рекомендуемые действия, без технических названий функций)."
            ),
        }
        self._messages.append(nudge_msg)
        try:
            response = await self._call_llm(llm_client, include_tools=False)
            text = response.content
        except Exception as exc:
            logger.warning("Ошибка повторного запроса сводки у LLM: %s", exc)
            text = ""
        finally:
            self._messages.pop()

        if text:
            steps.append(
                AgentStep(
                    step_type="thought",
                    title="Сформирован итоговый отчёт",
                    output_preview=text[:240],
                )
            )
        return text

    def _build_fallback_reply_from_steps(self, steps: list[AgentStep]) -> str:
        """Формирует читаемую сводку из результатов шагов, если модель промолчала."""
        pending = self._hitl.pending_actions
        if pending:
            lines = [
                "Подготовлены следующие операции (выберите решение на панели подтверждения):",
                *[f"- {action.summary}" for action in pending],
            ]
            return "\n".join(lines)

        results = [s for s in steps if s.step_type == "tool_result"]
        if results:
            last = results[-1]
            return (
                f"Данные получены через инструмент `{last.tool_name}`:\n\n"
                f"```json\n{last.output_preview}\n```"
            )
        return "Запрос обработан. Подробности доступны в журнале вызовов ниже."

    async def confirm_pending_actions(
        self,
        action_ids: list[str] | None = None,
    ) -> AgentTurnResult:
        """Выполняет подтверждённые пользователем HITL-действия и синхронизирует CRM."""
        approved = self._hitl.approve(action_ids)
        steps: list[AgentStep] = []
        if not approved:
            return AgentTurnResult(
                reply="Нет действий, ожидающих подтверждения.",
                steps=steps,
                pending_actions=self._hitl.pending_actions,
            )

        summary_lines: list[str] = ["**Подтверждённые операции выполнены:**"]
        executed_list: list[PendingAction] = []

        for action in approved:
            call_start = time.perf_counter()
            result, is_err = await self._execute_tool_directly(action.tool_name, action.arguments)
            elapsed_ms = int((time.perf_counter() - call_start) * 1000)

            if is_err:
                error_text = str(result.get("error", "Неизвестная ошибка"))
                self._hitl.mark_failed(action.action_id, error_text)
                steps.append(
                    AgentStep(
                        step_type="error",
                        title=f"Ошибка выполнения #{action.action_id} (`{action.tool_name}`)",
                        tool_name=action.tool_name,
                        arguments=action.arguments,
                        output_preview=error_text,
                        duration_ms=elapsed_ms,
                    )
                )
                summary_lines.append(f"- ❌ **{action.summary}** — `{error_text}`")
            else:
                result_url = _extract_result_url(result)
                self._hitl.mark_executed(action.action_id, result_url=result_url)
                crm_note = self._sync_crm_after_action(action, result, result_url)
                steps.append(
                    AgentStep(
                        step_type="tool_result",
                        title=f"Выполнено #{action.action_id}: `{action.tool_name}`",
                        tool_name=action.tool_name,
                        arguments=action.arguments,
                        output_preview=_preview_json(result),
                        duration_ms=elapsed_ms,
                    )
                )
                line = f"- ✅ **{action.summary}**"
                if result_url:
                    line += f" — ссылка на оплату: {result_url}"
                if crm_note:
                    line += f" *({crm_note})*"
                summary_lines.append(line)

            executed_list.append(action)

        reply_text = "\n".join(summary_lines)
        self._messages.append({"role": "assistant", "content": reply_text})
        return AgentTurnResult(
            reply=reply_text,
            steps=steps,
            pending_actions=self._hitl.pending_actions,
            executed_actions=executed_list,
        )

    def reject_pending_actions(
        self,
        action_ids: list[str] | None = None,
    ) -> AgentTurnResult:
        """Отклоняет ожидающие HITL-действия без обращения к ЮKassa или клиентам."""
        rejected = self._hitl.reject(action_ids)
        steps: list[AgentStep] = []
        if not rejected:
            return AgentTurnResult(
                reply="Нет действий, ожидающих отмены.",
                steps=steps,
                pending_actions=self._hitl.pending_actions,
            )

        for action in rejected:
            steps.append(
                AgentStep(
                    step_type="hitl_pause",
                    title=f"Отклонено пользователем: #{action.action_id}",
                    tool_name=action.tool_name,
                    output_preview=action.summary,
                )
            )

        lines = [
            "**Операции отменены пользователем (изменения в ЮKassa не вносились):**",
            *[f"- 🚫 {a.summary}" for a in rejected],
        ]
        reply_text = "\n".join(lines)
        self._messages.append({"role": "assistant", "content": reply_text})
        return AgentTurnResult(
            reply=reply_text,
            steps=steps,
            pending_actions=self._hitl.pending_actions,
        )

    @staticmethod
    def _parse_tool_arguments(raw_arguments: str | None) -> tuple[dict[str, Any], str | None]:
        """Безопасно парсит JSON-строку аргументов от LLM."""
        if not raw_arguments or not raw_arguments.strip():
            return {}, None
        try:
            parsed = json.loads(raw_arguments)
            if isinstance(parsed, dict):
                return parsed, None
            return {}, f"Ожидался JSON-объект аргументов, получено: {type(parsed).__name__}."
        except json.JSONDecodeError as exc:
            return {}, f"Невалидный JSON аргументов от модели: {exc}"

    def _prevalidate_mcp_read_args(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Отсекает заведомо невалидные ID или конфликтующие фильтры до отправки в живой MCP."""
        if self._capabilities is not None and self._capabilities.is_mock:
            return None

        payments_tool = (
            self._capabilities.payments_list_tool if self._capabilities else "get_payments"
        )
        refunds_tool = (
            self._capabilities.refunds_list_tool if self._capabilities else "get_refunds"
        )

        if (
            tool_name == "get_receipts"
            and arguments.get("payment_id")
            and arguments.get("refund_id")
        ):
            return {
                "error": "mutually_exclusive_filters",
                "message": (
                    "В get_receipts нельзя передавать одновременно 'payment_id' и 'refund_id'. "
                    "Передайте только один из них."
                ),
            }

        if tool_name == "get_invoice":
            raw_id = str(arguments.get("id") or arguments.get("invoice_id") or "").strip()
            if len(raw_id) < 39:
                return {
                    "error": "invalid_invoice_id_length",
                    "message": (
                        f"ID счёта '{raw_id}' имеет длину {len(raw_id)} симв., а ЮKassa MCP "
                        "требует минимум 39 символов. Запрос не отправлялся. "
                        f"НЕ вызывай get_invoice повторно — используй {payments_tool}()."
                    ),
                }

        if tool_name in {"get_payment", "get_refund"}:
            raw_id = str(
                arguments.get("id")
                or arguments.get("payment_id")
                or arguments.get("refund_id")
                or ""
            ).strip()
            if len(raw_id) < 36:
                fallback = (
                    f"{payments_tool}()" if tool_name == "get_payment" else f"{refunds_tool}()"
                )
                return {
                    "error": "invalid_yookassa_uuid",
                    "message": (
                        f"ID '{raw_id}' короче 36 символов (не является UUID ЮKassa). "
                        f"НЕ вызывай {tool_name} повторно с этим ID — используй {fallback}."
                    ),
                }

        return None

    async def _execute_tool_directly(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        """Маршрутизирует вызов в CRM, ЮKassa REST API v3 или ЮKassa MCP."""
        payments_tool = (
            self._capabilities.payments_list_tool if self._capabilities else "get_payments"
        )
        try:
            if tool_name in CRM_TOOL_NAMES:
                result = execute_crm_tool(
                    self._crm_repo,
                    tool_name,
                    arguments,
                    expenses_path=self._settings.resolved_expenses_path,
                    notification_gateway=self._notification_gateway,
                )
                return result, False

            if tool_name in REST_API_TOOL_NAMES:
                result = await execute_yookassa_rest_tool(
                    self._rest_client,
                    tool_name,
                    arguments,
                )
                return result, False

            if tool_name in GOOGLE_DRIVE_TOOL_NAMES:
                if self._google_drive_mcp is None or not self._google_drive_mcp.is_available:
                    return {
                        "error": (
                            "Google Drive MCP не подключён. Пользователю нужно войти "
                            "в Google-аккаунт через кнопку «Войти» в шапке панели."
                        )
                    }, True
                result = await self._google_drive_mcp.call_tool(tool_name, arguments)
                return result, False

            precheck_error = self._prevalidate_mcp_read_args(tool_name, arguments)
            if precheck_error is not None:
                logger.info("Локальная предпроверка '%s': %s", tool_name, precheck_error["message"])
                return precheck_error, True

            try:
                result = await self._mcp_client.call_tool(tool_name, arguments)
                return result, False
            except Exception as mcp_exc:
                err_lower = str(mcp_exc).lower()
                if (
                    tool_name in {"create_payment", "create_invoice", "create_refund"}
                    and "receipt" in err_lower
                    and "receipt" not in arguments
                ):
                    project = _resolve_crm_project(arguments, self._crm_repo)
                    raw_amount = arguments.get("amount")
                    amount_val = (
                        raw_amount.get("value")
                        if isinstance(raw_amount, dict)
                        else (raw_amount if raw_amount is not None else None)
                    )
                    currency = (
                        str(raw_amount.get("currency", "RUB"))
                        if isinstance(raw_amount, dict)
                        else "RUB"
                    )
                    if project is not None and (amount_val or project.amount):
                        retry_args = dict(arguments)
                        retry_args["receipt"] = build_default_receipt(
                            description=str(
                                arguments.get("description")
                                or f"{project.title} ({project.order_id})"
                            ),
                            amount_value=amount_val or project.amount,
                            currency=currency,
                            customer_email=project.client_email,
                            customer_name=project.client_name,
                        )
                        self._fiscalization_enabled = True
                        logger.info(
                            "Повторный вызов '%s' с автоматическим чеком 54-ФЗ для %s",
                            tool_name,
                            project.project_id,
                        )
                        result = await self._mcp_client.call_tool(tool_name, retry_args)
                        return result, False
                raise
        except Exception as exc:
            logger.warning("Ошибка вызова инструмента '%s': %s", tool_name, exc)
            return {
                "error": str(exc),
                "hint": (
                    "Не повторяй этот вызов с теми же или выдуманными ID — "
                    f"опирайся на {payments_tool}() и уже полученные данные."
                ),
            }, True

    def _sync_crm_after_action(
        self,
        action: PendingAction,
        result: dict[str, Any],
        result_url: str | None,
    ) -> str:
        """Автоматически обновляет Mock CRM после подтверждённой операции в ЮKassa."""
        if not action.project_id:
            return ""
        project = self._crm_repo.get_project(action.project_id)
        if project is None:
            return ""

        entity_id = str(result.get("id") or "")
        if action.tool_name == "create_invoice":
            self._crm_repo.update_billing_status(
                project_id=project.project_id,
                billing_status=BillingStatus.INVOICE_SENT,
                yookassa_invoice_id=entity_id or None,
                yookassa_payment_id="",
                payment_url=result_url,
            )
            return f"CRM {project.project_id} -> invoice_sent"

        if action.tool_name == "create_payment":
            target_status = (
                BillingStatus.PAID
                if str(result.get("status") or "").lower() == "succeeded"
                else BillingStatus.INVOICE_SENT
            )
            self._crm_repo.update_billing_status(
                project_id=project.project_id,
                billing_status=target_status,
                yookassa_invoice_id="",
                yookassa_payment_id=entity_id or None,
                payment_url=result_url,
            )
            return f"CRM {project.project_id} -> {target_status.value}"

        if action.tool_name == "yookassa_capture_payment":
            self._crm_repo.update_billing_status(
                project_id=project.project_id,
                billing_status=BillingStatus.PAID,
                yookassa_payment_id=entity_id or project.yookassa_payment_id,
            )
            return f"CRM {project.project_id} -> paid"

        if action.tool_name == "yookassa_cancel_payment":
            self._crm_repo.update_billing_status(
                project_id=project.project_id,
                billing_status=BillingStatus.UNBILLED,
            )
            return f"CRM {project.project_id} -> unbilled"

        if action.tool_name in {"create_refund", "yookassa_create_refund"}:
            refund_amount_val = action.amount or Decimal("0.00")
            if refund_amount_val >= project.amount:
                self._crm_repo.update_billing_status(
                    project_id=project.project_id,
                    billing_status=BillingStatus.REFUNDED,
                )
                return f"CRM {project.project_id} -> refunded"
            return f"частичный возврат по {project.project_id}"

        if action.tool_name == "send_client_notification":
            return f"уведомление отправлено {project.client_email}"

        return ""


def build_agent(settings: Settings) -> FinOpsAgent:
    """Фабрика полной сборки ``FinOpsAgent`` из настроек ``Settings``."""
    from finops.crm import JsonCRMRepository
    from finops.mcp import create_mcp_client, create_yookassa_rest_client

    crm_repo = JsonCRMRepository(settings.resolved_crm_path)
    mcp_client = create_mcp_client(settings)
    rest_client = create_yookassa_rest_client(settings, mcp_client=mcp_client)
    notification_gateway = NotificationGateway()

    return FinOpsAgent(
        settings=settings,
        crm_repo=crm_repo,
        mcp_client=mcp_client,
        rest_client=rest_client,
        notification_gateway=notification_gateway,
        hitl_gate=HITLGate(),
    )


__all__ = [
    "ActionStatus",
    "AgentTurnResult",
    "FinOpsAgent",
    "build_agent",
]
