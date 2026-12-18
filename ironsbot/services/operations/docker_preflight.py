# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .docker_formatting import (
    format_docker_update_handoff_reply,
    format_docker_update_reply,
)
from .docker_models import DockerUpdateResult

DEFAULT_DOCKER_STARTUP_PREFLIGHT_PATH = Path(
    "data/operations/docker_startup_preflight.json"
)
logger = logging.getLogger(__name__)


class DockerStartupPreflightRecordError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class DockerStartupPreflightRecord:
    container_name: str
    image: str
    result: DockerUpdateResult
    source_instance_id: str = ""
    handoff_completed: bool = False
    created_at: float = 0.0


class DockerStartupPreflightStore:
    def __init__(self, path: Path = DEFAULT_DOCKER_STARTUP_PREFLIGHT_PATH) -> None:
        self._path = path

    def clear(self) -> None:
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "could not clear docker startup preflight record: %s",
                self._path,
                exc_info=True,
            )

    def save(self, record: DockerStartupPreflightRecord) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self._path.with_suffix(f"{self._path.suffix}.tmp")
        temporary_path.write_text(
            json.dumps(
                {
                    "container_name": record.container_name,
                    "image": record.image,
                    "result": asdict(record.result),
                    "source_instance_id": record.source_instance_id,
                    "handoff_completed": record.handoff_completed,
                    "created_at": record.created_at,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        temporary_path.replace(self._path)

    def take(self) -> DockerStartupPreflightRecord | None:
        try:
            return self.read()
        finally:
            self.clear()

    def read(self) -> DockerStartupPreflightRecord | None:
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
            return _record_from_payload(payload)
        except FileNotFoundError:
            return None
        except (OSError, TypeError, ValueError):
            logger.warning(
                "could not read docker startup preflight record: %s",
                self._path,
                exc_info=True,
            )
            return None


def _record_from_payload(payload: object) -> DockerStartupPreflightRecord:
    if not isinstance(payload, dict):
        raise DockerStartupPreflightRecordError
    container_name = payload.get("container_name")
    image = payload.get("image")
    result = payload.get("result")
    source_instance_id = payload.get("source_instance_id", "")
    handoff_completed = payload.get("handoff_completed", False)
    created_at = payload.get("created_at", 0.0)
    if not isinstance(container_name, str) or not isinstance(image, str):
        raise DockerStartupPreflightRecordError
    if not isinstance(result, dict):
        raise DockerStartupPreflightRecordError
    if not isinstance(source_instance_id, str):
        raise DockerStartupPreflightRecordError
    if not isinstance(handoff_completed, bool):
        raise DockerStartupPreflightRecordError
    if isinstance(created_at, bool) or not isinstance(created_at, int | float):
        raise DockerStartupPreflightRecordError
    result_fields = {item.name for item in fields(DockerUpdateResult)}
    return DockerStartupPreflightRecord(
        container_name=container_name,
        image=image,
        result=DockerUpdateResult(
            **{key: value for key, value in result.items() if key in result_fields}
        ),
        source_instance_id=source_instance_id,
        handoff_completed=handoff_completed,
        created_at=float(created_at),
    )


def consume_docker_startup_preflight_notice(
    store: DockerStartupPreflightStore | None = None,
) -> str | None:
    record = (store or DockerStartupPreflightStore()).take()
    if record is None:
        return None
    if record.handoff_completed:
        return format_docker_update_handoff_reply(
            container_name=record.container_name,
            image=record.image,
            result=record.result,
        )
    return format_docker_update_reply(
        container_name=record.container_name,
        image=record.image,
        result=record.result,
    )
