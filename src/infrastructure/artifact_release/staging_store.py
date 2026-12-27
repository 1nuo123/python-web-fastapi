"""独占的 EXE 和回执暂存目录，健康门完成后由激活器提升。"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from src.application.ports.artifact_release_port import ArtifactStagingPort
from src.core.artifact_release_contract.artifact_contract import ArtifactReleaseEnvelope

T = TypeVar("T")


async def finish_before_cancel(operation: Callable[[], T]) -> T:
    """不要让工作线程与取消后的文件清理并发。"""
    worker = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


class LocalArtifactStagingStore(ArtifactStagingPort):
    def __init__(self, *, staging_root: str | Path) -> None:
        self._root = Path(staging_root).resolve()

    async def stage(self, envelope: ArtifactReleaseEnvelope, content: bytes) -> Path:
        self._root.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="stage-", dir=self._root))
        path = directory / envelope.identity.artifact_name
        try:
            if path.parent != directory:
                raise ValueError("Invalid staging path")

            def write() -> None:
                for target, raw in (
                    (path, content),
                    (path.with_suffix(".exe.sig.json"), envelope.receipt),
                ):
                    with target.open("xb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())

            await finish_before_cancel(write)
            return path
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    async def cleanup(self, staged_path: Path) -> None:
        directory = staged_path.parent
        if directory.parent == self._root and directory.name.startswith("stage-"):
            await finish_before_cancel(lambda: shutil.rmtree(directory, ignore_errors=True))
