"""Слой работы с Mock CRM, прогнозом кассового разрыва и уведомлениями."""

from finops.crm.io import (
    DataImportError,
    build_expenses_csv_template,
    build_projects_csv_template,
    parse_expenses_bytes,
    parse_projects_bytes,
    save_expenses_file,
    serialize_expenses_csv,
    serialize_expenses_json,
    serialize_projects_csv,
    serialize_projects_json,
)
from finops.crm.notifications import NotificationGateway
from finops.crm.repository import CRMRepository, JsonCRMRepository, ProjectNotFoundError
from finops.crm.tools import (
    CRM_TOOL_NAMES,
    crm_get_cashflow_forecast,
    crm_get_finops_summary,
    crm_get_project,
    crm_list_projects,
    crm_update_billing_status,
    execute_crm_tool,
    get_crm_tool_definitions,
    load_expenses,
    send_client_notification_tool,
)

__all__ = [
    "CRMRepository",
    "CRM_TOOL_NAMES",
    "DataImportError",
    "JsonCRMRepository",
    "NotificationGateway",
    "ProjectNotFoundError",
    "build_expenses_csv_template",
    "build_projects_csv_template",
    "crm_get_cashflow_forecast",
    "crm_get_finops_summary",
    "crm_get_project",
    "crm_list_projects",
    "crm_update_billing_status",
    "execute_crm_tool",
    "get_crm_tool_definitions",
    "load_expenses",
    "parse_expenses_bytes",
    "parse_projects_bytes",
    "save_expenses_file",
    "send_client_notification_tool",
    "serialize_expenses_csv",
    "serialize_expenses_json",
    "serialize_projects_csv",
    "serialize_projects_json",
]
