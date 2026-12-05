"""Код-уровень Human-in-the-loop (HITL): физическая блокировка write-операций."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from finops.crm.repository import CRMRepository
from finops.domain.actions import ActionStatus, PendingAction
from finops.domain.models import Project
from finops.mcp.tools import (
    build_default_receipt,
    extract_order_id,
    is_write_mcp_tool,
    sanitize_mcp_write_arguments,
)

_APPROVE_TOKENS: frozenset[str] = frozenset(
    {
        "да",
        "давай",
        "подтверждаю",
        "подтвердить",
        "ок",
        "окей",
        "ok",
        "yes",
        "approve",
        "confirm",
        "выставляй",
        "выставить",
        "согласен",
        "выполняй",
        "отправляй",
        "спиши",
    }
)

_REJECT_TOKENS: frozenset[str] = frozenset(
    {
        "нет",
        "отмена",
        "отменить",
        "отклонить",
        "отклоняю",
        "не надо",
        "стоп",
        "no",
        "cancel",
        "reject",
        "stop",
    }
)

_PROJECT_ID_RE = re.compile(r"\bPRJ-\d+\b", re.IGNORECASE)


def classify_hitl_reply(user_text: str) -> Literal["approve", "reject", "none"]:
    """Распознаёт явное текстовое подтверждение («Да») или отказ («Нет») пользователя."""
    cleaned = re.sub(r"[^\w\s-]", " ", user_text.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "none"

    if cleaned in _APPROVE_TOKENS:
        return "approve"
    if cleaned in _REJECT_TOKENS:
        return "reject"

    words = cleaned.split()
    if len(words) <= 4:
        first_word = words[0]
        if first_word in {"да", "подтверждаю", "yes", "ok", "ок", "давай"}:
            return "approve"
        if first_word in {"нет", "отмена", "отклонить", "no", "cancel", "стоп"}:
            return "reject"
        if "не надо" in cleaned or "не выставляй" in cleaned:
            return "reject"

    return "none"


def _extract_amount_and_currency(arguments: dict[str, Any]) -> tuple[Decimal | None, str]:
    """Извлекает денежную сумму и валюту из аргументов write-инструмента."""
    currency = str(arguments.get("currency") or "RUB").upper()
    raw_amount = arguments.get("amount")

    if isinstance(raw_amount, dict):
        currency = str(raw_amount.get("currency") or currency).upper()
        raw_value = raw_amount.get("value")
    else:
        raw_value = raw_amount

    if raw_value is None:
        return None, currency
    try:
        return Decimal(str(raw_value).strip().replace(",", ".")), currency
    except (InvalidOperation, ValueError):
        return None, currency


def _resolve_crm_project(
    arguments: dict[str, Any],
    crm_repo: CRMRepository | None,
) -> Project | None:
    """Находит связанный проект в CRM по аргументам write-инструмента."""
    if crm_repo is None:
        return None

    project: Project | None = None
    explicit_project_id = arguments.get("project_id")
    if isinstance(explicit_project_id, str) and explicit_project_id.strip():
        project = crm_repo.get_project(explicit_project_id)

    if project is None:
        metadata = arguments.get("metadata")
        desc = str(arguments.get("description") or "")
        order_id = extract_order_id(desc, metadata if isinstance(metadata, dict) else None)
        if order_id:
            project = crm_repo.get_project_by_order_id(order_id) or crm_repo.get_project(order_id)
        if project is None:
            prj_match = _PROJECT_ID_RE.search(desc)
            if prj_match:
                project = crm_repo.get_project(prj_match.group(0))

    if project is None:
        payment_id = arguments.get("payment_id")
        if isinstance(payment_id, str) and payment_id.strip():
            for candidate in crm_repo.list_projects():
                if candidate.yookassa_payment_id == payment_id.strip():
                    project = candidate
                    break

    return project


def _resolve_crm_context(
    arguments: dict[str, Any],
    crm_repo: CRMRepository | None,
) -> tuple[str | None, str | None, Decimal | None]:
    """Пытается сопоставить аргументы write-вызова с проектом в CRM для наглядной карточки."""
    project = _resolve_crm_project(arguments, crm_repo)
    if project is None:
        return None, None, None
    return project.project_id, project.client_name, project.amount


def _build_human_summary(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    project_id: str | None,
    client_name: str | None,
    amount: Decimal | None,
    currency: str,
) -> str:
    """Формирует понятное менеджеру описание финансового действия для карточки HITL."""
    target_parts: list[str] = []
    if project_id:
        target_parts.append(project_id)
    if client_name:
        target_parts.append(client_name)
    target_label = " — ".join(target_parts) if target_parts else "без привязки к проекту"
    amount_label = f"{amount:,.2f} {currency}".replace(",", " ") if amount is not None else ""
    receipt_suffix = " (с чеком 54-ФЗ)" if isinstance(arguments.get("receipt"), dict) else ""

    if tool_name == "create_invoice":
        return (
            f"Выставить счёт в ЮKassa ({target_label}) на сумму {amount_label}{receipt_suffix}"
        ).strip()
    if tool_name == "create_payment":
        if arguments.get("payment_method_id"):
            return (
                f"Списать автоплатёж в ЮKassa ({target_label}) на сумму "
                f"{amount_label}{receipt_suffix}"
            ).strip()
        save_hint = (
            ", с сохранением способа оплаты"
            if str(arguments.get("save_payment_method") or "").lower() in {"required", "optional"}
            else ""
        )
        return (
            f"Создать ссылку на оплату в ЮKassa ({target_label}{save_hint}) на сумму "
            f"{amount_label}{receipt_suffix}"
        ).strip()
    if tool_name == "yookassa_capture_payment":
        pid = arguments.get("payment_id", "")
        return (
            f"Списать двухстадийный холд ({pid}, {target_label})"
            + (f" на сумму {amount_label}" if amount_label else "")
        )
    if tool_name == "yookassa_cancel_payment":
        pid = arguments.get("payment_id", "")
        return f"Отменить (разморозить) холд {pid} ({target_label})"
    if tool_name in {"create_refund", "yookassa_create_refund"}:
        pid = arguments.get("payment_id", "")
        return (
            f"Провести возврат по платежу {pid} ({target_label}) на сумму "
            f"{amount_label}{receipt_suffix}"
        ).strip()
    if tool_name == "send_client_notification":
        channel = str(arguments.get("channel", "email")).upper()
        subject = str(arguments.get("subject", "уведомление"))
        return f"Отправить {channel} клиенту ({target_label}): «{subject}»"

    return f"Выполнить операцию {tool_name} ({target_label})"


class HITLGate:
    """Механизм Human-in-the-loop для принудительного перехвата write-операций.

    Гарантирует на уровне Python-кода, что ни одна финансовая или клиентская
    write-операция не выполнится без явного одобрения пользователя.
    """

    def __init__(self) -> None:
        self._actions: list[PendingAction] = []

    @staticmethod
    def requires_approval(tool_name: str) -> bool:
        """Возвращает ``True``, если инструмент обязан пройти через подтверждение человека."""
        return is_write_mcp_tool(tool_name)

    @property
    def pending_actions(self) -> list[PendingAction]:
        """Возвращает список действий, ожидающих решения пользователя."""
        return [a for a in self._actions if a.status == ActionStatus.PENDING]

    @property
    def all_actions(self) -> list[PendingAction]:
        """Возвращает полный журнал всех перехваченных действий в сессии."""
        return list(self._actions)

    @property
    def has_pending(self) -> bool:
        """Проверяет, есть ли хотя бы одно неподтверждённое действие."""
        return any(a.status == ActionStatus.PENDING for a in self._actions)

    def get_action(self, action_id: str) -> PendingAction | None:
        """Находит действие по короткому ``action_id``."""
        for action in self._actions:
            if action.action_id == action_id:
                return action
        return None

    def intercept(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        crm_repo: CRMRepository | None = None,
        auto_attach_receipt: bool = False,
    ) -> PendingAction:
        """Перехватывает write-инструмент и помещает его в очередь подтверждения."""
        mcp_receipt_tools = {"create_payment", "create_invoice", "create_refund"}
        prepared_args = (
            sanitize_mcp_write_arguments(tool_name, arguments)
            if tool_name in mcp_receipt_tools
            else dict(arguments)
        )

        amount, currency = _extract_amount_and_currency(prepared_args)
        project = _resolve_crm_project(prepared_args, crm_repo)
        project_id = project.project_id if project is not None else None
        client_name = project.client_name if project is not None else None
        crm_amount = project.amount if project is not None else None
        resolved_amount = amount if amount is not None else crm_amount

        if tool_name in mcp_receipt_tools and project is not None and resolved_amount is not None:
            existing_receipt = prepared_args.get("receipt")
            if isinstance(existing_receipt, dict):
                customer = existing_receipt.get("customer")
                if isinstance(customer, dict) and not (
                    customer.get("email") or customer.get("phone")
                ):
                    customer["email"] = project.client_email
            elif auto_attach_receipt:
                desc = str(
                    prepared_args.get("description")
                    or f"{project.title} ({project.order_id})"
                )
                prepared_args["receipt"] = build_default_receipt(
                    description=desc,
                    amount_value=resolved_amount,
                    currency=currency,
                    customer_email=project.client_email,
                    customer_name=project.client_name,
                )

        # Защита от дублей в рамках одного диалога
        canonical_new = json.dumps(prepared_args, sort_keys=True, ensure_ascii=False)
        for existing in self.pending_actions:
            if existing.tool_name == tool_name:
                canonical_existing = json.dumps(
                    existing.arguments, sort_keys=True, ensure_ascii=False
                )
                if canonical_existing == canonical_new:
                    return existing

        summary = _build_human_summary(
            tool_name,
            prepared_args,
            project_id=project_id,
            client_name=client_name,
            amount=resolved_amount,
            currency=currency,
        )

        action = PendingAction(
            tool_name=tool_name,
            arguments=prepared_args,
            project_id=project_id,
            client_name=client_name,
            amount=resolved_amount,
            currency=currency,
            summary=summary,
            status=ActionStatus.PENDING,
        )
        self._actions.append(action)
        return action

    @staticmethod
    def build_tool_pause_response(action: PendingAction) -> dict[str, Any]:
        """Формирует системный ответ для LLM, сообщающий о блокировке HITL."""
        return {
            "status": "pending_approval",
            "action_id": action.action_id,
            "tool_name": action.tool_name,
            "project_id": action.project_id,
            "amount": str(action.amount) if action.amount is not None else None,
            "currency": action.currency,
            "summary": action.summary,
            "message": (
                "Операция перехвачена механизмом Human-in-the-loop и НЕ выполнена. "
                "Запроси явное подтверждение у пользователя (Да/Нет) перед продолжением."
            ),
        }

    def approve(self, action_ids: list[str] | None = None) -> list[PendingAction]:
        """Помечает выбранные (или все ожидающие) действия как ``APPROVED``."""
        targets = self._select_pending(action_ids)
        for action in targets:
            action.status = ActionStatus.APPROVED
        return targets

    def reject(self, action_ids: list[str] | None = None) -> list[PendingAction]:
        """Помечает выбранные (или все ожидающие) действия как ``REJECTED``."""
        targets = self._select_pending(action_ids)
        for action in targets:
            action.status = ActionStatus.REJECTED
        return targets

    def mark_executed(
        self,
        action_id: str,
        *,
        result_url: str | None = None,
    ) -> PendingAction | None:
        """Фиксирует успешное выполнение подтверждённого действия."""
        action = self.get_action(action_id)
        if action is not None:
            action.status = ActionStatus.EXECUTED
            if result_url:
                action.result_url = result_url
        return action

    def mark_failed(self, action_id: str, error_message: str) -> PendingAction | None:
        """Фиксирует ошибку выполнения подтверждённого действия."""
        action = self.get_action(action_id)
        if action is not None:
            action.status = ActionStatus.FAILED
            action.error_message = error_message
        return action

    def clear(self) -> None:
        """Очищает очередь действий (при сбросе сессии)."""
        self._actions.clear()

    def _select_pending(self, action_ids: list[str] | None) -> list[PendingAction]:
        if action_ids is None:
            return self.pending_actions
        id_set = set(action_ids)
        return [a for a in self.pending_actions if a.action_id in id_set]
