"""Конфигурация приложения с валидацией через Pydantic Settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Глобальные настройки FinOps Control System.

    Значения загружаются из переменных окружения и файла ``.env`` в корне проекта.
    Все чувствительные данные (API-ключи и токен ЮKassa MCP) хранятся как ``SecretStr``,
    чтобы исключить их случайную утечку в логи.
    """

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- LLM (OpenAI-compatible API, например TeamoRouter / OpenRouter / OpenAI) ---
    llm_base_url: str = Field(
        default="https://api.teamorouter.com/v1",
        description="Базовый URL OpenAI-compatible API для LLM.",
    )
    llm_api_key: SecretStr = Field(
        default=SecretStr(""),
        description="API-ключ для OpenAI-compatible роутера LLM.",
    )
    llm_model: str = Field(
        default="deepseek-v4.1-flash",
        description="Идентификатор модели с поддержкой Function Calling.",
    )
    llm_temperature: float = Field(
        default=0.1,
        ge=0.0,
        le=2.0,
        description="Температура генерации (низкое значение повышает стабильность Tool Calling).",
    )
    llm_timeout_seconds: float = Field(
        default=60.0,
        gt=0.0,
        description="Таймаут одного запроса к LLM в секундах.",
    )

    # --- ЮKassa MCP Server (Streamable HTTP) ---
    yookassa_mcp_url: str = Field(
        default="https://mcp.yookassa.ru/hackathon",
        description=(
            "URL MCP-сервера ЮKassa (для хакатона: https://mcp.yookassa.ru/hackathon; "
            "стандартный: https://mcp.yookassa.ru)."
        ),
    )
    yookassa_mcp_token: SecretStr = Field(
        default=SecretStr(""),
        description="Bearer-токен для ЮKassa MCP (из @yookassa_hack_dev_bot или ЛК ЮKassa).",
    )
    yookassa_mcp_gateway_id: str = Field(
        default="",
        description="Опциональный ID субаккаунта для заголовка Mcp-Param-Gateway-Id.",
    )
    yookassa_env: Literal["test", "prod"] = Field(
        default="test",
        description="Контур работы магазина ЮKassa: test (тестовый) или prod (боевой).",
    )
    yookassa_mcp_timeout_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description="Таймаут сетевых запросов к MCP-серверу ЮKassa в секундах.",
    )
    mock_mcp: bool = Field(
        default=False,
        description="Использовать офлайн-заглушку MCP и API v3 вместо реальных сетевых вызовов.",
    )

    # --- ЮKassa REST API v3 (двухстадийные холды capture/cancel, /v3/me, fallback возвратов) ---
    yookassa_api_url: str = Field(
        default="https://api.yookassa.ru/v3",
        description="Базовый URL классического REST API ЮKassa v3.",
    )
    yookassa_shop_id: str = Field(
        default="",
        description="Идентификатор магазина ЮKassa (shopId) для HTTP Basic Auth REST API v3.",
    )
    yookassa_secret_key: SecretStr = Field(
        default=SecretStr(""),
        description="Секретный ключ магазина ЮKassa для HTTP Basic Auth REST API v3.",
    )

    # --- Google Drive / Google Sheets MCP (OAuth 2.0) ---
    google_client_id: str = Field(
        default="",
        description="OAuth 2.0 Client ID из Google Cloud Console для входа через Google.",
    )
    google_client_secret: SecretStr = Field(
        default=SecretStr(""),
        description="OAuth 2.0 Client Secret из Google Cloud Console.",
    )
    google_redirect_uri: str = Field(
        default="http://127.0.0.1:8000/api/auth/google/callback",
        description="Callback URL, зарегистрированный в Google Cloud Console.",
    )
    google_tokens_path: Path = Field(
        default=Path(".google_auth.json"),
        description="Локальный gitignored-файл для хранения OAuth-токенов Google.",
    )

    # --- Локальная CRM, расходы и логирование ---
    crm_data_path: Path = Field(
        default=Path("data/live_crm.json"),
        description="Путь к JSON-файлу CRM (относительно корня проекта или абсолютный).",
    )
    expenses_data_path: Path = Field(
        default=Path("data/expenses.json"),
        description="Путь к JSON-файлу плановых расходов для прогноза кассового разрыва.",
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO",
        description="Уровень детализации системных логов.",
    )

    @property
    def is_production(self) -> bool:
        """Возвращает ``True``, если выбран боевой контур ЮKassa."""
        return self.yookassa_env == "prod"

    @property
    def is_hackathon_mcp(self) -> bool:
        """Возвращает ``True``, если используется расширенный хакатон-сервер MCP."""
        return "/hackathon" in self.yookassa_mcp_url.lower()

    @property
    def has_mcp_token(self) -> bool:
        """Проверяет, задан ли непустой Bearer-токен для ЮKassa MCP."""
        return bool(self.yookassa_mcp_token.get_secret_value().strip())

    @property
    def has_api_credentials(self) -> bool:
        """Проверяет, заданы ли ``shopId`` и секретный ключ для ЮKassa REST API v3."""
        return bool(
            self.yookassa_shop_id.strip() and self.yookassa_secret_key.get_secret_value().strip()
        )

    @property
    def has_google_oauth_config(self) -> bool:
        """Проверяет, настроены ли ``GOOGLE_CLIENT_ID`` и ``GOOGLE_CLIENT_SECRET``."""
        return bool(
            self.google_client_id.strip()
            and self.google_client_secret.get_secret_value().strip()
        )

    @property
    def resolved_google_tokens_path(self) -> Path:
        """Возвращает абсолютный путь к файлу OAuth-токенов Google."""
        if self.google_tokens_path.is_absolute():
            return self.google_tokens_path
        return PROJECT_ROOT / self.google_tokens_path

    @property
    def resolved_crm_path(self) -> Path:
        """Возвращает абсолютный путь к файлу Mock CRM."""
        if self.crm_data_path.is_absolute():
            return self.crm_data_path
        return PROJECT_ROOT / self.crm_data_path

    @property
    def resolved_expenses_path(self) -> Path:
        """Возвращает абсолютный путь к файлу плановых расходов."""
        if self.expenses_data_path.is_absolute():
            return self.expenses_data_path
        return PROJECT_ROOT / self.expenses_data_path


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Возвращает кэшированный экземпляр настроек приложения."""
    return Settings()
