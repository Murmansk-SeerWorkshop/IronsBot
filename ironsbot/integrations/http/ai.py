# SPDX-License-Identifier: MIT
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from ironsbot.services.ai.client import AiRequestConnectionError, AiRequestTimeoutError
from ironsbot.services.ai.responses import AiResponseResult, parse_ai_response

if TYPE_CHECKING:
    from ironsbot.config.models.ai import AiConfig
    from ironsbot.services.ai.history import HistoryMessage

AI_TEST_PROMPT = "请只回复 OK"
AI_MODELS_EMPTY_ERROR = "AI model list is empty"
PROVIDER_FAILURE_STATUS_CODES = frozenset({401, 402, 403, 429})
logger = logging.getLogger(__name__)


class AiHttpResponse(Protocol):
    @property
    def status_code(self) -> int: ...

    def json(self) -> object: ...


class AiHttpClient(Protocol):
    async def post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: float,
        follow_redirects: bool,
    ) -> AiHttpResponse: ...


class HttpAiCompletionClient:
    def __init__(self, client: AiHttpClient, config: AiConfig) -> None:
        self._client = client
        self._config = config

    async def complete(
        self,
        messages: list[HistoryMessage],
    ) -> AiResponseResult:
        attempts: list[str] = []
        try:
            async with asyncio.timeout(self._config.timeout):
                return await self._attempt_models(messages, attempts)
        except TimeoutError:
            raise AiRequestTimeoutError(attempts=tuple(attempts)) from None

    async def _attempt_models(
        self, messages: list[HistoryMessage], attempts: list[str]
    ) -> AiResponseResult:
        last_failure: Exception | AiResponseResult | None = None
        deadline = perf_counter() + self._config.timeout
        for provider_name, provider in self._config.configured_providers:
            for model in provider.models:
                remaining = deadline - perf_counter()
                if remaining <= 0:
                    raise TimeoutError
                label = f"{provider_name}/{model}"
                try:
                    response = await self._client.post(
                        f"{provider.base_url}/chat/completions",
                        headers=_authorization_headers(provider.api_key),
                        json=_completion_payload(
                            self._config,
                            messages,
                            model=model,
                            thinking=provider.thinking,
                        ),
                        timeout=remaining,
                        follow_redirects=True,
                    )
                except (asyncio.CancelledError, TimeoutError):
                    attempts.append(f"{label}: TimeoutError")
                    raise
                except httpx.HTTPError as exc:
                    logger.warning(
                        "AI provider request failed: provider=%s model=%s error=%s",
                        provider_name,
                        model,
                        type(exc).__name__,
                    )
                    last_failure = exc
                    attempts.append(f"{label}: {type(exc).__name__}")
                    break

                result = replace(
                    _parse_http_response(response),
                    provider=provider_name,
                    model=model,
                )
                if result.ok:
                    return result
                logger.warning(
                    "AI provider returned an error: provider=%s model=%s "
                    "HTTP=%s detail=%s",
                    provider_name,
                    model,
                    result.status_code,
                    result.error_title,
                )
                last_failure = result
                attempts.append(
                    f"{label}: HTTP {result.status_code} ({result.error_kind})"
                )
                if result.status_code in PROVIDER_FAILURE_STATUS_CODES:
                    break

        return _failed_completion(last_failure, attempts)


def _failed_completion(
    last_failure: Exception | AiResponseResult | None, attempts: list[str]
) -> AiResponseResult:
    if isinstance(last_failure, AiResponseResult):
        return replace(last_failure, attempts=tuple(attempts))
    if isinstance(last_failure, httpx.TimeoutException):
        raise TimeoutError from None
    if last_failure is not None:
        raise AiRequestConnectionError(attempts=tuple(attempts)) from None
    raise RuntimeError(AI_MODELS_EMPTY_ERROR)


@dataclass(frozen=True, slots=True)
class AiApiSettings:
    api_key: str
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-v4-pro"
    timeout: float = 45.0
    thinking: bool = False


@dataclass(frozen=True, slots=True)
class AiApiTestResult:
    ok: bool
    elapsed_ms: int
    status_code: int | None = None
    reply: str = ""
    error: str = ""


async def check_ai_api(settings: AiApiSettings) -> AiApiTestResult:
    if not settings.api_key:
        return AiApiTestResult(
            ok=False,
            elapsed_ms=0,
            error="未配置 AI provider key",
        )

    started_at = perf_counter()
    base_url = settings.base_url.strip().rstrip("/")

    try:
        async with httpx.AsyncClient(
            timeout=settings.timeout,
            follow_redirects=True,
        ) as client:
            response = await client.post(
                f"{base_url}/chat/completions",
                headers=_authorization_headers(settings.api_key),
                json=_test_payload(settings),
            )
    except httpx.TimeoutException:
        return AiApiTestResult(
            ok=False,
            elapsed_ms=_elapsed_ms(started_at),
            error=f"请求超时（{settings.timeout} 秒）",
        )
    except httpx.HTTPError as exc:
        return AiApiTestResult(
            ok=False,
            elapsed_ms=_elapsed_ms(started_at),
            error=f"网络请求失败：{type(exc).__name__}",
        )

    elapsed_ms = _elapsed_ms(started_at)
    parsed = _parse_http_response(response)
    if not parsed.ok:
        return AiApiTestResult(
            ok=False,
            elapsed_ms=elapsed_ms,
            status_code=parsed.status_code,
            error=parsed.error_title,
        )

    return AiApiTestResult(
        ok=True,
        elapsed_ms=elapsed_ms,
        status_code=parsed.status_code,
        reply=parsed.reply,
    )


def _authorization_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
    }


def _completion_payload(
    config: AiConfig,
    messages: list[HistoryMessage],
    *,
    model: str,
    thinking: bool,
) -> dict[str, Any]:
    return {
        "model": model,
        "messages": messages,
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "stream": False,
        "thinking": {
            "type": "enabled" if thinking else "disabled",
        },
    }


def _test_payload(settings: AiApiSettings) -> dict[str, Any]:
    return {
        "model": settings.model,
        "messages": [
            {
                "role": "system",
                "content": "You are an API health-check endpoint.",
            },
            {
                "role": "user",
                "content": AI_TEST_PROMPT,
            },
        ],
        "temperature": 0,
        "max_tokens": 16,
        "stream": False,
        "thinking": {
            "type": "enabled" if settings.thinking else "disabled",
        },
    }


def _parse_http_response(response: AiHttpResponse) -> AiResponseResult:
    try:
        data: object = response.json()
    except ValueError:
        return parse_ai_response(
            response.status_code,
            None,
            valid_json=False,
        )
    return parse_ai_response(
        response.status_code,
        data,
    )


def _elapsed_ms(started_at: float) -> int:
    return int((perf_counter() - started_at) * 1000)
