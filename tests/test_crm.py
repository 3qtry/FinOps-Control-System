"""Юнит-тесты для Mock CRM репозитория и инструментов агента (Этап 1)."""

from __future__ import annotations

import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from finops.config import PROJECT_ROOT
from finops.crm import (
    CRM_TOOL_NAMES,
    JsonCRMRepository,
    ProjectNotFoundError,
    execute_crm_tool,
    get_crm_tool_definitions,
)
from finops.domain.models import BillingStatus, ProjectStatus

DEMO_CRM_PATH = PROJECT_ROOT / "tests" / "fixtures" / "mock_crm.json"


@pytest.fixture
def temp_crm_repo(tmp_path: Path) -> JsonCRMRepository:
    """Создаёт временную копию демо-датасета CRM для изолированных тестов записи."""
    copied_path = tmp_path / "mock_crm.json"
    shutil.copy2(DEMO_CRM_PATH, copied_path)
    return JsonCRMRepository(copied_path)


def test_demo_dataset_contains_all_required_scenarios(temp_crm_repo: JsonCRMRepository) -> None:
    """Проверяет, что демо-датасет содержит 13 проектов и все сценарии (включая холд PRJ-113)."""
    all_projects = temp_crm_repo.list_projects()
    assert len(all_projects) == 13

    # 1. Завершены и уже оплачены в CRM
    paid = temp_crm_repo.list_projects(
        work_status=ProjectStatus.COMPLETED,
        billing_status=BillingStatus.PAID,
    )
    assert len(paid) == 3

    # 2. Завершены, оплаты в CRM нет, счёт не выставлен — ровно 3 проекта на 150 000 руб.
    unbilled_completed = temp_crm_repo.list_projects(
        work_status=ProjectStatus.COMPLETED,
        billing_status=BillingStatus.UNBILLED,
    )
    assert [p.project_id for p in unbilled_completed] == ["PRJ-107", "PRJ-108", "PRJ-109"]
    total_unbilled = sum((p.amount for p in unbilled_completed), Decimal("0.00"))
    assert total_unbilled == Decimal("150000.00")

    # 3. Завершены, счёт/холд уже оформлены (PRJ-104 сверка, PRJ-105/106 дубли, PRJ-113 холд)
    invoice_sent = temp_crm_repo.list_projects(
        work_status=ProjectStatus.COMPLETED,
        billing_status=BillingStatus.INVOICE_SENT,
    )
    assert [p.project_id for p in invoice_sent] == ["PRJ-104", "PRJ-105", "PRJ-106", "PRJ-113"]

    # 4. В работе или на паузе (не должны попадать в завершённые)
    in_progress = temp_crm_repo.list_projects(work_status=ProjectStatus.IN_PROGRESS)
    on_hold = temp_crm_repo.list_projects(work_status=ProjectStatus.ON_HOLD)
    assert len(in_progress) == 2
    assert len(on_hold) == 1


def test_list_projects_filters_by_completed_since(temp_crm_repo: JsonCRMRepository) -> None:
    """Проверяет фильтрацию завершённых проектов по дате завершения."""
    recent = temp_crm_repo.list_projects(
        work_status=ProjectStatus.COMPLETED,
        completed_since=date(2026, 12, 1),
    )
    assert [p.project_id for p in recent] == [
        "PRJ-105",
        "PRJ-106",
        "PRJ-107",
        "PRJ-108",
        "PRJ-109",
        "PRJ-113",
    ]


def test_get_project_by_id_and_order_id_case_insensitive(
    temp_crm_repo: JsonCRMRepository,
) -> None:
    """Проверяет регистронезависимый поиск по project_id и order_id."""
    by_id = temp_crm_repo.get_project("prj-107")
    assert by_id is not None
    assert by_id.client_name == "ООО «МаркетФлоу»"

    by_order = temp_crm_repo.get_project_by_order_id("ord-2026-108")
    assert by_order is not None
    assert by_order.project_id == "PRJ-108"

    assert temp_crm_repo.get_project("PRJ-999") is None


def test_update_billing_status_persists_to_disk(temp_crm_repo: JsonCRMRepository) -> None:
    """Проверяет обновление статуса проекта и сохранение изменений в JSON-файл."""
    updated = temp_crm_repo.update_billing_status(
        project_id="PRJ-107",
        billing_status=BillingStatus.INVOICE_SENT,
        yookassa_invoice_id="inv-2026-107",
        payment_url="https://yoomoney.ru/checkout/payments/v2/contract?orderId=inv-2026-107",
    )
    assert updated.billing_status == BillingStatus.INVOICE_SENT
    assert updated.yookassa_invoice_id == "inv-2026-107"

    # Перечитываем с диска через новый экземпляр репозитория
    reloaded_repo = JsonCRMRepository(temp_crm_repo.file_path)
    reloaded = reloaded_repo.get_project("PRJ-107")
    assert reloaded is not None
    assert reloaded.billing_status == BillingStatus.INVOICE_SENT
    assert reloaded.yookassa_invoice_id == "inv-2026-107"
    assert (
        reloaded.payment_url
        == "https://yoomoney.ru/checkout/payments/v2/contract?orderId=inv-2026-107"
    )


def test_update_billing_status_raises_for_unknown_project(
    temp_crm_repo: JsonCRMRepository,
) -> None:
    """Проверяет выброс ProjectNotFoundError при попытке обновить несуществующий проект."""
    with pytest.raises(ProjectNotFoundError):
        temp_crm_repo.update_billing_status(
            project_id="PRJ-404",
            billing_status=BillingStatus.PAID,
        )


def test_crm_tools_definitions_and_dispatcher(temp_crm_repo: JsonCRMRepository) -> None:
    """Проверяет схемы OpenAI Function Calling и выполнение всех инструментов CRM."""
    definitions = get_crm_tool_definitions()
    defined_names = {item["function"]["name"] for item in definitions}
    assert defined_names == CRM_TOOL_NAMES

    list_result = execute_crm_tool(
        temp_crm_repo,
        "crm_list_projects",
        {"work_status": "completed", "billing_status": "unbilled"},
    )
    assert list_result["count"] == 3
    assert list_result["total_amount"] == "150000.00"

    get_result = execute_crm_tool(
        temp_crm_repo,
        "crm_get_project",
        {"identifier": "ORD-2026-109"},
    )
    assert get_result["found"] is True
    assert get_result["project"]["project_id"] == "PRJ-109"

    update_result = execute_crm_tool(
        temp_crm_repo,
        "crm_update_billing_status",
        {
            "project_id": "PRJ-104",
            "billing_status": "paid",
            "yookassa_payment_id": "2eb90104-000f-5000-8000-18db35124104",
        },
    )
    assert update_result["updated"] is True
    assert update_result["project"]["billing_status"] == "paid"

    summary = execute_crm_tool(temp_crm_repo, "crm_get_finops_summary", {})
    assert summary["total_projects_count"] == 13
    assert summary["paid_count"] == 4
    assert summary["unbilled_completed_count"] == 3
    assert summary["unbilled_completed_total_amount"] == "150000.00"
