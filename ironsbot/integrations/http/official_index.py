# SPDX-License-Identifier: MIT
"""Read the versioned YooAsset 1.5.2 index, never the moving latest pointer."""

import re
import struct
from io import BytesIO


def parse_index(data: bytes, version: str) -> dict[str, tuple[str, int]]:
    stream = BytesIO(data)

    def number(fmt: str = "<i") -> int:
        return int(struct.unpack(fmt, stream.read(struct.calcsize(fmt)))[0])

    def string() -> str:
        return stream.read(number("<H")).decode()

    if stream.read(4) != b"OOY\0" or string() != "1.5.2":
        raise ValueError
    stream.read(7)
    if string() != "DefaultPackage" or string() != version:
        raise ValueError
    refs: dict[str, int] = {}
    for _ in range(number()):
        path = string().lower()
        index = number()
        stream.read(number("<H") * 4)
        if path.startswith("assets/") and path.endswith(".png"):
            refs[path] = -1 if path in refs else index

    bundles = []
    for _ in range(number()):
        string()
        number()
        name = string()
        string()
        size = number("<q")
        stream.read(2)
        stream.read(number("<H") * 4)
        bundles.append((name, size))
    if stream.read(1):
        raise ValueError
    return {
        path: bundles[i]
        for path, i in refs.items()
        if 0 <= i < len(bundles)
        and re.fullmatch("[0-9a-f]{32}", bundles[i][0])
        and 0 < bundles[i][1] <= 128 * 1024 * 1024
    }
