# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Protocol

from ironsbot.integrations.http.ai import (
    PROVIDER_FAILURE_STATUS_CODES,
    AiApiSettings,
    check_ai_api,
)
from ironsbot.services.ai.responses import ai_api_error_title
from ironsbot.services.error_diagnostics import DiagnosticFormatter, ErrorDiagnostic

if TYPE_CHECKING:
    from ironsbot.config.models.ai import AiConfig


STARTUP_CHECK_TIMEOUT_SECONDS = 10.0


class StartupNoticeSink(Protocol):
    def add(
        self,
        subscription_key: str,
        action_name: str,
        message: str | None,
    ) -> None: ...


async def check_configured_ai_api(
    config: AiConfig,
    startup_notice: StartupNoticeSink,
) -> None:
    """Record the first healthy configured AI model for the startup notice."""

    if not config.enabled:
        return

    try:
        async with asyncio.timeout(min(config.timeout, STARTUP_CHECK_TIMEOUT_SECONDS)):
            await _check_models(config, startup_notice)
    except TimeoutError:
        startup_notice.add(
            "startup_ai_api_check",
            "AI API startup check",
            DiagnosticFormatter().format(
                "AI API 检查失败：已达到总超时上限。",
                ErrorDiagnostic.background("AI启动检查", "api"),
            ),
        )


async def _check_models(config: AiConfig, startup_notice: StartupNoticeSink) -> None:
    failures: list[str] = []
    attempted: list[str] = []
    for provider_name, provider in config.configured_providers:
        for model in provider.models:
            label = f"{provider_name}/{model}"
            attempted.append(label)
            result = await check_ai_api(
                AiApiSettings(
                    api_key=provider.api_key,
                    base_url=provider.base_url,
                    model=model,
                    timeout=min(config.timeout, STARTUP_CHECK_TIMEOUT_SECONDS),
                    thinking=provider.thinking,
                )
            )
            if result.ok:
                startup_notice.add(
                    "startup_ai_api_check",
                    "AI API startup check",
                    "AI API 检查通过。\n"
                    f"提供商/模型：{label}\n"
                    f"HTTP：{result.status_code}\n"
                    f"耗时：{result.elapsed_ms} ms",
                )
                return
            status = result.status_code
            reason = (
                f"HTTP {status} {ai_api_error_title(status)}"
                if status is not None
                else "未收到有效响应"
            )
            failures.append(f"{label}：{reason}")
            if status in PROVIDER_FAILURE_STATUS_CODES:
                break

    startup_notice.add(
        "startup_ai_api_check",
        "AI API startup check",
        DiagnosticFormatter().format(
            "AI API 检查失败。\n"
            f"已尝试提供商/模型：{', '.join(attempted)}\n"
            f"详情：{'；'.join(failures)}",
            ErrorDiagnostic.background("AI启动检查", "api"),
        ),
    )
