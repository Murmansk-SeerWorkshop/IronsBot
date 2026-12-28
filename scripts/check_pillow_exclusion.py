# SPDX-License-Identifier: MIT
"""Pair a narrowly scoped source audit finding with a mandatory runtime check."""

import json
import sys
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path


def only_removed_engine(report: dict) -> bool:
    findings = []
    for package in report["dependencies"]:
        if "skip_reason" in package or not isinstance(package["vulns"], list):
            return False
        for issue in package["vulns"]:
            if issue["fix_versions"] != []:
                return False
            findings.append((package["name"], package["version"], issue["id"]))
    return findings == [("pillow", "13.0.0", "CVE-2026-137940")]


def verify_runtime() -> None:
    from PIL import Image

    if Image.__version__ == "13.0.0":
        for module in ("PIL.ImageMath", "PIL._imagingmath"):
            if find_spec(module) is not None:
                reason = f"Unsafe runtime: {module} still present"
                raise SystemExit(reason)
    for fmt in ("PNG", "JPEG", "GIF", "WEBP"):
        stream = BytesIO()
        Image.new("RGB", (32, 32), "red").save(stream, format=fmt)
        with Image.open(stream) as image:
            image.convert("RGBA").resize((16, 16)).load()
    sys.stdout.write(f"Pillow runtime checks passed: {Image.__version__}\n")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        verify_runtime()
    elif not only_removed_engine(json.loads(Path(sys.argv[1]).read_bytes())):
        reason = "Unmitigated dependency audit failure"
        raise SystemExit(reason)
