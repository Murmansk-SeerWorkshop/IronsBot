from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock

import tomllib

from ironsbot.app import docker_preflight
from ironsbot.app.docker_preflight import run_startup_preflight
from ironsbot.config.models.operations import (
    DockerUpdateConfig,
    PrivateExtensionsConfig,
)
from ironsbot.services.operations.docker_models import DockerUpdateResult

if TYPE_CHECKING:
    import pytest

    from ironsbot.config.models.settings import Settings


def test_background_image_check_only_reports_changes_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        docker_preflight, "boot_is_supervised", Mock(return_value=False)
    )
    runner, notices = Mock(), Mock()
    notices.publish = AsyncMock()
    runner.run_startup_update = AsyncMock(
        side_effect=[
            None,
            DockerUpdateResult(ok=True, up_to_date=True),
            DockerUpdateResult(ok=False, message="sensitive"),
            DockerUpdateResult(ok=True, updater_container_id="updater"),
        ]
    )
    for _ in range(4):
        asyncio.run(docker_preflight.run_background_image_update(runner, notices))
    assert [call.args[0] for call in notices.publish.await_args_list] == [
        "startup_docker_update",
        "startup_docker_update",
    ]
    failure, change = notices.publish.await_args_list
    assert "失败" in failure.args[2] and "sensitive" not in failure.args[2]
    assert "交给更新器" in change.args[2]


def test_docker_image_runs_preflight_before_application() -> None:
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = (root / "docker-entrypoint.sh").read_text(encoding="utf-8")
    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8")

    assert 'ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]' in dockerfile
    assert 'CMD ["python", "-m", "ironsbot"]' in dockerfile
    assert "COPY ironsbot /app/ironsbot" in dockerfile
    assert "COPY LICENSE LICENSE.GPL-3.0 LICENSING.md /app/" in dockerfile
    for notice in ("LICENSE", "LICENSE.GPL-3.0", "LICENSING.md"):
        assert (root / notice).is_file()
        assert notice not in dockerignore.splitlines()
    assert "LICENSE*" not in dockerignore.splitlines()
    assert "COPY . /app/" not in dockerfile
    assert "ENV PYTHONDONTWRITEBYTECODE=1" in dockerfile
    assert "pip install --no-deps --no-cache-dir --no-compile" in dockerfile
    assert "pip wheel --no-deps" in dockerfile
    assert "uv export --frozen --no-dev" in dockerfile
    assert "seerapi-models==${model_version}" in dockerfile
    assert "find /wheel -maxdepth 1 -type f -name 'seerapi_models-*.whl'" in dockerfile
    assert 'ARG IRONSBOT_RUNTIME_EXTRA="qq-official"' in dockerfile
    assert 'extra_args="--extra $IRONSBOT_RUNTIME_EXTRA"' in dockerfile
    assert dockerfile.startswith("# syntax=docker/dockerfile:1\n")
    assert "COPY --from=requirements_stage /wheel" not in dockerfile
    assert "RUN --network=none set -eu" in dockerfile
    assert "--prefix=/runtime-install -r /wheel/requirements.txt" in dockerfile
    assert "-exec strip --strip-debug {} +" in dockerfile
    assert "COPY --from=requirements_stage /runtime-install/ /usr/local/" in dockerfile
    assert "rm -rf /wheel" not in dockerfile
    assert "/site-packages/pip" in dockerfile
    assert "/site-packages/setuptools" in dockerfile
    assert "/site-packages/wheel" in dockerfile
    assert "/site-packages/pygments" not in dockerfile
    assert "/site-packages/pymdownx" not in dockerfile
    assert "COPY packages/litehtml_core /wheel/packages/litehtml_core" in dockerfile
    assert "!packages/litehtml_core/README.md" in dockerignore.splitlines()
    assert "ironsbot-litehtml-core==${native_version}" in dockerfile
    assert "/site-packages/markdown" not in dockerfile
    assert ".venv/" in dockerignore
    assert ".codex/" in dockerignore
    assert "**/__pycache__/" in dockerignore
    assert "**/*.py[cod]" in dockerignore
    assert ".pytest_cache/" in dockerignore
    assert "ENV TZ=Asia/Shanghai" in dockerfile
    for repository_only_path in (
        "data/",
        "docker/",
        "docs/",
        "scripts/",
        "tables/",
        "tables_custom/",
        "templates/",
        "tests/",
    ):
        assert repository_only_path in dockerignore
    assert "python -m ironsbot.app.docker_preflight" in entrypoint
    assert "while " not in entrypoint
    assert entrypoint.index(
        "python -m ironsbot.app.docker_preflight"
    ) < entrypoint.index('exec "$@"')


def test_runtime_server_uses_only_declared_protocol_dependencies() -> None:
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    main = (root / "ironsbot" / "__main__.py").read_text(encoding="utf-8")

    dependencies = project["project"]["dependencies"]
    assert not any(dependency.startswith("nonebot2") for dependency in dependencies)
    assert "fastapi>=0.93.0,<1.0.0" in dependencies
    assert "uvicorn>=0.20.0,<1.0.0" in dependencies
    assert "websockets>=15.0" in dependencies
    assert not any("nonebot-adapter-qq" in item for item in dependencies)
    qq_dependencies = project["project"]["optional-dependencies"]["qq-official"]
    assert "qqbot-agent-sdk==1.2.2" in qq_dependencies
    assert not any("nonebot-adapter-qq" in item for item in qq_dependencies)

    locked_names = {package["name"] for package in lock["package"]}
    assert {"fastapi", "uvicorn", "websockets"} <= locked_names
    assert locked_names.isdisjoint({"httptools", "uvloop", "watchfiles"})

    assert 'loop="asyncio"' in main
    assert 'http="h11"' in main
    assert 'ws="websockets-sansio"' in main


def test_startup_preflight_only_refreshes_private_extensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fake_extension_preflight(
        _config: PrivateExtensionsConfig,
        _docker_update: DockerUpdateConfig,
    ) -> None:
        calls.append("extensions")

    monkeypatch.setattr(
        docker_preflight,
        "run_private_extensions_preflight",
        fake_extension_preflight,
    )
    settings = SimpleNamespace(
        operations=SimpleNamespace(
            docker_update=DockerUpdateConfig(),
            private_extensions=PrivateExtensionsConfig(enabled=True),
        )
    )

    asyncio.run(run_startup_preflight(cast("Settings", settings)))
    assert calls == ["extensions"]


def test_startup_preflight_continues_when_private_extension_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fake_extension_preflight(
        _config: PrivateExtensionsConfig,
        _docker_update: DockerUpdateConfig,
    ) -> None:
        calls.append("extensions")
        await asyncio.Event().wait()

    monkeypatch.setattr(
        docker_preflight,
        "PRIVATE_EXTENSION_PREFLIGHT_TIMEOUT_SECONDS",
        0.01,
    )
    monkeypatch.setattr(
        docker_preflight,
        "run_private_extensions_preflight",
        fake_extension_preflight,
    )
    settings = SimpleNamespace(
        operations=SimpleNamespace(
            docker_update=DockerUpdateConfig(),
            private_extensions=PrivateExtensionsConfig(enabled=True),
        )
    )

    asyncio.run(run_startup_preflight(cast("Settings", settings)))
    assert calls == ["extensions"]
