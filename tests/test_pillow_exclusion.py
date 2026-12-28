# SPDX-License-Identifier: MIT
from importlib.util import find_spec

import pytest
from PIL import Image

from scripts import check_pillow_exclusion as check


def test_only_unpatched_excluded_component_allowed() -> None:
    issue = {"id": "CVE-2026-137940", "fix_versions": []}
    package = {"name": "pillow", "version": "13.0.0", "vulns": [issue]}
    assert check.only_removed_engine({"dependencies": [package]})
    for change in (
        {"name": "other"},
        {"version": "12.0.0"},
        {"vulns": []},
        {"vulns": [issue, {"id": "other", "fix_versions": []}]},
        {"vulns": [dict(issue, fix_versions=["13.0.1"])]},
    ):
        assert not check.only_removed_engine({"dependencies": [package | change]})
    assert not check.only_removed_engine(
        {"dependencies": [package, {"skip_reason": "unavailable"}]}
    )


def test_runtime_checks_both_components(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Image, "__version__", "13.0.0")
    monkeypatch.setattr(check, "find_spec", lambda _name: find_spec("sys"))
    with pytest.raises(SystemExit, match=r"PIL\.ImageMath"):
        check.verify_runtime()
    monkeypatch.setattr(
        check,
        "find_spec",
        lambda name: None if name == "PIL.ImageMath" else find_spec("sys"),
    )
    with pytest.raises(SystemExit, match=r"PIL\._imagingmath"):
        check.verify_runtime()
