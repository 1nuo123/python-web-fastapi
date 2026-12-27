"""命令行入口共用日志配置。"""

import logging
import sys


def configure_cli_stderr_logging() -> None:
    """仅在宿主尚未配置根日志时绑定 stderr，保留 stdout 供命令结果使用。"""

    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
