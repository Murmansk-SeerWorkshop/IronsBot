# SPDX-License-Identifier: MIT
import os
import subprocess
import sys
from io import TextIOWrapper

import uvicorn
from loguru import logger
from pydantic import ValidationError

from ironsbot.app.bootstrap import ExtensionBootError, bootstrap
from ironsbot.app.private_extensions import RECOVERY_ENV
from ironsbot.config.loader import (
    ConfigFileNotFoundError,
    TOMLDecodeError,
)

CONFIG_LOAD_ERROR_EXIT_CODE = 2

if __name__ == "__main__" and isinstance(sys.stderr, TextIOWrapper):
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")

try:
    application = bootstrap()
except ExtensionBootError as error:
    if __name__ != "__main__" or os.environ.get(RECOVERY_ENV) == "disabled":
        raise
    mode = error.next_mode
    logger.warning(
        "Private extension registration failed ({}); retrying: {}", error, mode
    )
    command = [sys.executable, "-m", "ironsbot"]
    environment = {**os.environ, RECOVERY_ENV: mode}
    if os.name == "nt":
        raise SystemExit(subprocess.call(command, env=environment)) from None
    os.execve(sys.executable, command, environment)
except ConfigFileNotFoundError as error:
    if __name__ != "__main__":
        raise
    sys.stderr.write(f"{error}\n")
    raise SystemExit(CONFIG_LOAD_ERROR_EXIT_CODE) from None
except (TOMLDecodeError, ValidationError, TypeError, ValueError) as error:
    if __name__ != "__main__":
        raise
    sys.stderr.write(f"IronsBot 配置文件格式或字段错误：{error}\n")
    raise SystemExit(CONFIG_LOAD_ERROR_EXIT_CODE) from None

if __name__ == "__main__":
    # Prefer the pure-Python Uvicorn runtime. It avoids optional native event-loop
    # and protocol accelerators while diagnosing production ExitCode=139 crashes.
    uvicorn.run(
        application.asgi,
        host=application.settings.bot.host,
        port=application.settings.bot.port,
        log_level=logger.level(application.settings.bot.log_level).no,
        loop="asyncio",
        http="h11",
        ws="websockets-sansio",
    )
