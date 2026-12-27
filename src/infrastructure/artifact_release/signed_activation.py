"""双槽指针、首启计数与版本目录回收。"""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import portalocker
from pydantic import BaseModel, ConfigDict, Field

from src.application.ports.artifact_release_port import ArtifactActivationPort
from src.core.artifact_release_contract.artifact_contract import (
    ArtifactActivationRecord,
    ArtifactActivationState,
    ArtifactIdentity,
)
from src.core.codex_contract.agent_release_manifest_contract import (
    AGENT_EXECUTABLE_FILE_NAME,
    parse_agent_release_version,
)
from src.infrastructure.artifact_release.release_catalog_store import atomic_write_json
from src.infrastructure.artifact_release.staging_store import finish_before_cancel

ACTIVE_VERSION_FILE_NAME = "active-version.json"
FIRST_BOOT_BUDGET = 3


class ActiveArtifactSlot(ArtifactIdentity):
    path: Path


class ActiveArtifactVersionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[2] = 2
    current: ActiveArtifactSlot
    last_known_good: ActiveArtifactSlot | None = None
    pending_first_boot: bool = False
    boot_attempts: int = Field(default=0, ge=0)


def load_active_artifact_version(path: Path) -> ActiveArtifactVersionRecord:
    raw = json.loads(path.read_bytes())
    if not isinstance(raw, dict):
        raise ValueError("Invalid active version pointer")
    if "current" not in raw and "schema_version" not in raw:
        previous = raw.pop("previous", None)
        if isinstance(previous, dict):
            previous.pop("previous", None)
        raw = dict(current=raw, last_known_good=previous)
    return ActiveArtifactVersionRecord.model_validate(raw)


def version_directory(root: Path, identity: ArtifactIdentity) -> Path:
    parse_agent_release_version(identity.version)
    if identity.artifact_name != AGENT_EXECUTABLE_FILE_NAME:
        raise ValueError("Invalid executable name")
    directory = (
        root.resolve()
        / identity.artifact_name
        / identity.platform.value
        / identity.architecture.value
        / identity.channel.value
        / identity.version
    )
    if directory.resolve() != directory:
        raise PermissionError("Invalid release path")
    return directory


class AtomicArtifactActivationAdapter(ArtifactActivationPort):
    def __init__(self, *, root: str | Path) -> None:
        self._root = Path(root).resolve()
        self._active_file = self._root / ACTIVE_VERSION_FILE_NAME

    def _lock(self) -> portalocker.Lock:
        return portalocker.Lock(self._root / "activation.lock", timeout=5)

    def read(self) -> ActiveArtifactVersionRecord | None:
        try:
            return load_active_artifact_version(self._active_file)
        except FileNotFoundError:
            return None

    async def commit(self, record: ArtifactActivationRecord) -> ArtifactActivationRecord:
        return await finish_before_cancel(lambda: self._commit(record))

    def _commit(self, record: ArtifactActivationRecord) -> ArtifactActivationRecord:
        identity = record.identity
        directory = version_directory(self._root, identity)
        path = directory / identity.artifact_name
        with self._lock():
            old = self.read()
            if old and (
                old.pending_first_boot
                or parse_agent_release_version(old.current.version)
                >= parse_agent_release_version(identity.version)
            ):
                raise ValueError("release.concurrent_activation")
            directory.parent.mkdir(parents=True, exist_ok=True)
            staging = record.staged_path.parent
            if staging.parent != self._root or not staging.name.startswith("stage-"):
                raise ValueError("Invalid staging root")
            if directory.exists():
                # Only a previous interrupted promotion can leave an unreferenced target.
                if old and old.last_known_good and old.last_known_good.path.parent == directory:
                    raise ValueError("release.version_in_use")
                if not (directory / identity.artifact_name).is_file():
                    raise ValueError("release.unmanaged_directory")
                shutil.rmtree(directory)
            os.replace(staging, directory)
            current = ActiveArtifactSlot(**identity.model_dump(), path=path)
            pointer = ActiveArtifactVersionRecord(
                current=current,
                last_known_good=old.current if old else None,
                pending_first_boot=True,
            )
            try:
                atomic_write_json(self._active_file, pointer)
            except BaseException:
                if self.read() != pointer:
                    shutil.rmtree(directory, ignore_errors=True)
                raise
            self._prune(pointer)
        return record.model_copy(
            update={
                "state": ArtifactActivationState.COMMITTED,
                "staged_path": path,
                "activated_at": datetime.now(UTC),
            }
        )

    def start_attempt(self, path: Path) -> bool:
        with self._lock():
            pointer = self.read()
            if not pointer or not pointer.pending_first_boot or pointer.current.path != path:
                return False
            if pointer.boot_attempts >= FIRST_BOOT_BUDGET:
                raise PermissionError("release.boot_budget_exhausted")
            atomic_write_json(
                self._active_file,
                pointer.model_copy(update={"boot_attempts": pointer.boot_attempts + 1}),
            )
            return True

    def confirm(self, path: Path) -> None:
        if not self._active_file.is_file():
            return
        with self._lock():
            pointer = self.read()
            if pointer and pointer.pending_first_boot and pointer.current.path == path:
                atomic_write_json(
                    self._active_file,
                    pointer.model_copy(update={"pending_first_boot": False, "boot_attempts": 0}),
                )

    def restore(
        self, expected: ActiveArtifactVersionRecord, slot: ActiveArtifactSlot | None
    ) -> None:
        with self._lock():
            if self.read() != expected:
                raise RuntimeError("release.activation_changed")
            if slot is not None:
                restored = ActiveArtifactVersionRecord(current=slot)
                atomic_write_json(self._active_file, restored)
                self._prune(restored)
                return
            self._active_file.unlink(missing_ok=True)
            for discarded in (expected.current, expected.last_known_good):
                if discarded is None:
                    continue
                try:
                    directory = version_directory(self._root, discarded)
                    if discarded.path == directory / AGENT_EXECUTABLE_FILE_NAME:
                        shutil.rmtree(directory, ignore_errors=True)
                except (OSError, ValueError):
                    continue

    def _prune(self, record: ActiveArtifactVersionRecord) -> None:
        parent = record.current.path.parent.parent
        retained = {slot.path.parent for slot in (record.current, record.last_known_good) if slot}
        try:
            for directory in parent.iterdir():
                if (
                    directory in retained
                    or directory.resolve() != directory
                    or not directory.is_dir()
                ):
                    continue
                try:
                    parse_agent_release_version(directory.name)
                except ValueError:
                    continue
                if (directory / AGENT_EXECUTABLE_FILE_NAME).is_file():
                    shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            # A running older executable can remain locked until the next update.
            return
