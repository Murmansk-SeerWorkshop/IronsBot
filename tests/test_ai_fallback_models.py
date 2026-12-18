import asyncio

import httpx
import pytest
from pytest import MonkeyPatch

from ironsbot.app.ai_health import check_configured_ai_api
from ironsbot.config.models.ai import AiConfig, AiProviderConfig
from ironsbot.integrations.http.ai import (
    AiApiSettings,
    AiApiTestResult,
    HttpAiCompletionClient,
)
from ironsbot.services.ai.client import AiRequestConnectionError, AiRequestTimeoutError
from ironsbot.services.ai.responses import AiResponseResult
from tests.helpers.ai import configured_ai_config


class _Response:
    def __init__(self, status_code: int, data: object) -> None:
        self.status_code = status_code
        self._data = data
        self.text = str(data)

    def json(self) -> object:
        return self._data


class _Client:
    def __init__(self) -> None:
        self.models: list[str] = []

    async def post(
        self,
        *_: object,
        json: dict[str, object],
        **__: object,
    ) -> _Response:
        model = str(json["model"])
        self.models.append(model)
        if model == "primary":
            return _Response(404, {"error": {"message": "missing model"}})
        return _Response(200, {"choices": [{"message": {"content": "OK"}}]})


def test_ai_config_deduplicates_models_in_priority_order() -> None:
    config = configured_ai_config(
        models=(" primary ", "backup", "primary", "backup"),
    )

    assert config.providers["test"].models == ["primary", "backup"]


def test_completion_tries_fallback_after_api_error() -> None:
    config = configured_ai_config(models=("primary", "backup"))
    client = _Client()

    result = asyncio.run(HttpAiCompletionClient(client, config).complete([]))

    assert result.ok
    assert result.reply == "OK"
    assert client.models == ["primary", "backup"]


def test_startup_check_records_first_healthy_model(monkeypatch: MonkeyPatch) -> None:
    class Notice:
        def __init__(self) -> None:
            self.parts: list[tuple[str, str, str]] = []

        def add(
            self,
            subscription_key: str,
            action_name: str,
            message: str | None,
        ) -> None:
            assert message is not None
            self.parts.append((subscription_key, action_name, message))

    calls: list[str] = []

    async def fake_check(settings: AiApiSettings) -> AiApiTestResult:
        calls.append(settings.model)
        return AiApiTestResult(
            ok=settings.model == "backup",
            elapsed_ms=12,
            status_code=200,
            error="bad model",
        )

    monkeypatch.setattr(
        "ironsbot.app.ai_health.check_ai_api",
        fake_check,
    )
    notice = Notice()
    config = configured_ai_config(api_key="secret", models=("primary", "backup"))

    asyncio.run(check_configured_ai_api(config, startup_notice=notice))

    assert calls == ["primary", "backup"]
    assert notice.parts == [
        (
            "startup_ai_api_check",
            "AI API startup check",
            "AI API 检查通过。\n提供商/模型：test/backup\nHTTP：200\n耗时：12 ms",
        )
    ]


def test_completion_returns_last_api_error_when_all_models_fail() -> None:
    class FailingClient:
        async def post(self, *_: object, **__: object) -> _Response:
            return _Response(500, {"error": {"message": "nope"}})

    result = asyncio.run(
        HttpAiCompletionClient(
            FailingClient(),
            configured_ai_config(models=("primary", "backup")),
        ).complete([])
    )

    assert result == AiResponseResult(
        status_code=500,
        provider="test",
        model="backup",
        error_kind="http",
        attempts=("test/primary: HTTP 500 (http)", "test/backup: HTTP 500 (http)"),
    )


@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_completion_skips_provider_after_account_failure(status: int) -> None:
    class ProviderClient:
        def __init__(self) -> None:
            self.urls: list[str] = []

        async def post(self, url: str, *_: object, **__: object) -> _Response:
            self.urls.append(url)
            if "primary.test" in url:
                return _Response(status, {"error": {"message": "account failure"}})
            return _Response(200, {"choices": [{"message": {"content": "OK"}}]})

    config = AiConfig(
        provider_order=["primary", "backup"],
        providers={
            "primary": AiProviderConfig(
                api_key="first",
                base_url="https://primary.test/v1",
                models=["one", "two"],
            ),
            "backup": AiProviderConfig(
                api_key="second",
                base_url="https://backup.test/v1",
                models=["three"],
            ),
        },
    )
    client = ProviderClient()

    result = asyncio.run(HttpAiCompletionClient(client, config).complete([]))

    assert result.ok
    assert result.provider == "backup"
    assert result.model == "three"
    assert client.urls == [
        "https://primary.test/v1/chat/completions",
        "https://backup.test/v1/chat/completions",
    ]


@pytest.mark.asyncio
async def test_final_connect_error_keeps_safe_model_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "private-key-prompt-and-provider-body"
    config = AiConfig(
        provider_order=["primary", "backup"],
        providers={
            name: AiProviderConfig(
                api_key=secret, base_url=f"https://{name}.test/v1", models=models
            )
            for name, models in (("primary", ["one", "two"]), ("backup", ["three"]))
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "primary.test":
            return httpx.Response(404, json={"error": {"message": secret}})
        raise httpx.ConnectError(secret, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(AiRequestConnectionError) as caught:
            await HttpAiCompletionClient(client, config).complete(
                [{"role": "user", "content": secret}]
            )
    assert secret not in str(caught.value) + caplog.text
    assert caught.value.attempts == (
        "primary/one: HTTP 404 (http)",
        "primary/two: HTTP 404 (http)",
        "backup/three: ConnectError",
    )


@pytest.mark.asyncio
async def test_total_timeout_stops_remaining_models() -> None:
    timeouts: list[float] = []

    class SlowClient:
        async def post(self, *_: object, timeout: float, **__: object) -> _Response:
            timeouts.append(timeout)
            if len(timeouts) == 1:
                await asyncio.sleep(0)
                return _Response(404, {})
            await asyncio.Event().wait()
            raise AssertionError

    config = configured_ai_config(models=("one", "two", "three"), timeout=0.1)
    with pytest.raises(AiRequestTimeoutError) as caught:
        await HttpAiCompletionClient(SlowClient(), config).complete([])
    assert caught.value.attempts == (
        "test/one: HTTP 404 (http)",
        "test/two: TimeoutError",
    )
    assert len(timeouts) == len(("one", "two"))
    assert 0 < timeouts[1] < timeouts[0] <= config.timeout


@pytest.mark.asyncio
async def test_transport_timeout_retains_only_safe_attempts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "private-prompt-and-api-key"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(secret, request=request)

    config = configured_ai_config(api_key=secret, models=("one",))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(AiRequestTimeoutError) as caught:
            await HttpAiCompletionClient(client, config).complete(
                [{"role": "user", "content": secret}]
            )
    assert caught.value.attempts == ("test/one: ReadTimeout",)
    assert secret not in str(caught.value) + caplog.text
