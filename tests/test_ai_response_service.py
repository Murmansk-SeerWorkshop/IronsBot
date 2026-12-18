from ironsbot.services.ai.responses import parse_ai_response


def test_parse_ai_response_extracts_reply() -> None:
    result = parse_ai_response(
        200,
        {"choices": [{"message": {"content": " OK "}}]},
    )

    assert result.ok
    assert result.reply == "OK"


def test_parse_ai_response_discards_http_error_payload() -> None:
    result = parse_ai_response(
        429,
        {"error": {"message": "rate limited"}},
    )

    assert not result.ok
    assert result.error_kind == "http"
    assert result.error_title == "请求过于频繁或触发限流"
    assert "rate limited" not in repr(result)


def test_parse_ai_response_rejects_invalid_json() -> None:
    result = parse_ai_response(
        200,
        None,
        valid_json=False,
    )

    assert not result.ok
    assert result.error_kind == "invalid_json"
    assert result.error_title == "接口响应不是有效 JSON"


def test_parse_ai_response_rejects_missing_content() -> None:
    result = parse_ai_response(200, {"choices": []})

    assert not result.ok
    assert result.error_kind == "empty_reply"
    assert result.error_title == "接口返回空内容"
