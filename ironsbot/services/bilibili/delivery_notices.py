# SPDX-License-Identifier: MIT
"""Concise final reports without raw upload errors or signed URLs."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ironsbot.core.failure_text import safe_platform_message
from ironsbot.core.outbound import DeliveryFailureKind
from ironsbot.core.platform import Platform, reference_digest
from ironsbot.services.error_diagnostics import DiagnosticFormatter, ErrorDiagnostic

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ironsbot.core.outbound import SendResult
    from ironsbot.core.platform import ConversationRef


def failure_context(
    item: Mapping[str, object],
    uid: int,
    failures: dict[tuple[ConversationRef, str], SendResult],
) -> ErrorDiagnostic:
    diagnostic = ErrorDiagnostic.background(
        "B站动态投递",
        "send",
        task=f"动态 {item.get('id_str', '未提供')} / UID {uid}",
    )
    for (target, stage), result in failures.items():
        identity = result.execution_identity
        logging.getLogger(__name__).error(
            "Bilibili error_id=%s target=%s stage=%s attempts=%d bot=%s code=%s",
            diagnostic.error_id,
            reference_digest(target.id),
            stage,
            result.attempt_count,
            identity.describe()
            if identity and identity.account_id.isdecimal()
            else "未确定",
            result.error_code,
        )
    return diagnostic


def delivery_failure_text(
    name: str,
    uid: int,
    dynamic_id: str,
    failures: dict[tuple[ConversationRef, str], SendResult],
    *,
    diagnostics: DiagnosticFormatter | None = None,
) -> str:
    formatter = (
        diagnostics
        if isinstance(diagnostics, DiagnosticFormatter)
        else DiagnosticFormatter()
    )
    grouped: dict[str, dict[str, int]] = {}
    secrets = tuple(
        {target.id for target, _ in failures if target.platform is Platform.QQ_OFFICIAL}
    )
    for (target, _stage), result in failures.items():
        reason = _failure_reason(result)
        if result.http_status:
            reason += f"｜HTTP {result.http_status}"
        if result.error_message:
            reason += f"｜底层原因：{result.error_message}"
        reason = safe_platform_message(reason, secrets=secrets)
        label = formatter.target_label(target).partition("｜账号：")[0]
        if (
            diagnostics is None
            and target.platform is Platform.ONEBOT
            and target.id.isdecimal()
        ):
            label = f"{'群' if target.kind == 'group' else '私聊'} {target.id}"
        targets = grouped.setdefault(reason, {})
        targets[label] = targets.get(label, 0) + 1
    lines = [
        "B站动态发送失败",
        f"B站账号：{name}（UID：{uid}）｜动态ID：{dynamic_id}",
        f"未完成 {len(failures)} 项，已完成内容不重发，结果不确定的项目不自动补发。",
    ]
    for reason, targets in grouped.items():
        lines.append(
            f"原因：{reason}｜{sum(targets.values())} 项，{len(targets)} 个目标"
        )
        lines.extend(f"失败目标：{label}" for label in targets)
    return "\n".join(lines)


def _failure_reason(result: SendResult) -> str:
    if result.failure_kind is DeliveryFailureKind.UNCERTAIN:
        return "消息提交结果不确定"
    if label := terminal_upload_reason(result):
        return label
    code = result.error_code or "未知原因"
    phase, _, reason = code.partition(":")
    phases = {
        "upload_prepare": "上传准备",
        "cos_put": "COS分片上传",
        "upload_confirm": "上传确认",
        "upload_complete": "上传完成",
        "message_submit": "消息提交",
        "media_prepare": "图片准备",
    }
    reasons = {
        "ReadTimeout": "响应超时",
        "ConnectTimeout": "连接超时",
        "ConnectError": "连接失败",
        "TimeoutError": "操作超时",
        "preceding_image_failed": "前序图片未成功，未继续发送",
    }
    if not reason:
        return reasons.get(code, code)
    return f"{phases.get(phase.split('[')[0], phase)}：{reasons.get(reason, reason)}"


def terminal_upload_reason(result: SendResult) -> str | None:
    if result.error_code == "upload_complete:850027":
        return "腾讯上传完成超时"
    if result.error_code in {
        "stage_deadline_before_submit",
        "stage_deadline_exceeded",
        "pre_submit_gate:TimeoutError",
    }:
        return "本地发送预算耗尽"
    return None
