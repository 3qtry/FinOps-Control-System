"""Доменные модели для механизма Human-in-the-loop (HITL)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field


class ActionStatus(StrEnum):
    """Жизненный цикл критического финансового действия."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
    FAILED = "failed"


class PendingAction(BaseModel):
    """Критическое действие (например, ``create_invoice``), ожидающее подтверждения человека."""

    action_id: str = Field(
        default_factory=lambda: uuid4().hex[:8],
        description="Короткий идентификатор действия для UI и логов.",
    )
    tool_name: str = Field(..., description="Имя MCP-инструмента, который запросил агент.")
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="Аргументы, подготовленные агентом для вызова инструмента.",
    )
    project_id: str | None = Field(default=None, description="Связанный ID проекта в CRM.")
    client_name: str | None = Field(default=None, description="Название клиента.")
    amount: Decimal | None = Field(default=None, description="Сумма финансовой операции.")
    currency: str = Field(default="RUB", description="Валюта операции.")
    summary: str = Field(..., description="Человекочитаемое описание действия для подтверждения.")
    status: ActionStatus = Field(
        default=ActionStatus.PENDING,
        description="Текущий статус подтверждения и исполнения.",
    )
    result_url: str | None = Field(
        default=None,
        description="Ссылка на оплату, полученная после выполнения действия.",
    )
    error_message: str | None = Field(
        default=None,
        description="Текст ошибки, если выполнение в MCP завершилось сбоем.",
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="Время постановки действия в очередь подтверждения (UTC).",
    )
