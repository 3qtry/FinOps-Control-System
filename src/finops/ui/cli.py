"""Консольный интерфейс (CLI) для тестирования FinOps Control System."""

from __future__ import annotations

import asyncio
import sys

from finops.agent import AgentTurnResult, build_agent
from finops.config import get_settings
from finops.logging_setup import setup_logging


def _print_turn_result(result: AgentTurnResult) -> None:
    """Выводит CoT-шаги, карточку HITL и финальный ответ агента в консоль."""
    if result.steps:
        print("\n--- Ход мыслей и вызовы инструментов (CoT) ---")
        for index, step in enumerate(result.steps, start=1):
            duration = f" ({step.duration_ms} мс)" if step.duration_ms is not None else ""
            print(f"  [{index}] ({step.step_type}) {step.title}{duration}")
            if step.arguments:
                print(f"      аргументы: {step.arguments}")
            if step.output_preview:
                print(f"      детали: {step.output_preview}")
        print("----------------------------------------------")

    print(f"\nАгент:\n{result.reply}\n")

    if result.pending_actions:
        print("=== Ожидают подтверждения (Human-in-the-loop) ===")
        for action in result.pending_actions:
            print(f"  - [#{action.action_id}] {action.summary}")
        print("Введите 'Да' для выполнения или 'Нет' для отмены.\n")


async def run_cli() -> None:
    """Запускает интерактивный консольный чат с FinOps-агентом."""
    settings = get_settings()
    setup_logging(settings.log_level)

    agent = build_agent(settings)
    capabilities = await agent.initialize()

    env_tag = "PROD" if settings.is_production else "TEST"
    mcp_tag = "MOCK" if capabilities.is_mock else "LIVE"
    print("=" * 64)
    print("  FinOps Control System — CLI")
    print(f"  LLM: {settings.llm_model} @ {settings.llm_base_url}")
    print(f"  ЮKassa: [{env_tag}] [{mcp_tag}] | MCP tools: {len(capabilities.available_tools)}")
    print("  Команды: /reset (сброс диалога), /exit (выход)")
    print("=" * 64)

    while True:
        try:
            user_input = input("Вы > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nЗавершение работы.")
            break

        if not user_input:
            continue
        if user_input.lower() in {"/exit", "/quit", "exit", "quit"}:
            print("До встречи!")
            break
        if user_input.lower() == "/reset":
            agent.reset_conversation()
            print("Диалог и очередь HITL очищены.\n")
            continue

        result = await agent.handle_message(user_input)
        _print_turn_result(result)


def main() -> None:
    """Точка входа ``python -m finops.ui.cli``."""
    try:
        asyncio.run(run_cli())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
