"""可恢复制品发布编排。"""

from __future__ import annotations

from src.application.ports.artifact_release_port import (
    ArtifactActivationPort,
    ArtifactCatalogPort,
    ArtifactDownloaderPort,
    ArtifactHealthCallback,
    ArtifactStagingPort,
    ArtifactVerifierPort,
)
from src.core.artifact_release_contract.artifact_contract import (
    ArtifactActivationRecord,
    ArtifactActivationState,
    ArtifactIdentity,
    ArtifactReleaseResult,
    ArtifactReleaseStep,
)


class ArtifactReleaseOrchestrator:
    """按 resolve/download/stage/verify/health/commit 顺序发布。"""

    def __init__(
        self,
        *,
        catalog: ArtifactCatalogPort,
        downloader: ArtifactDownloaderPort,
        verifier: ArtifactVerifierPort,
        staging: ArtifactStagingPort,
        activation: ArtifactActivationPort,
    ) -> None:
        self._catalog = catalog
        self._downloader = downloader
        self._verifier = verifier
        self._staging = staging
        self._activation = activation

    async def execute(
        self,
        *,
        identity: ArtifactIdentity,
        target_url: str,
        health_check: ArtifactHealthCallback,
    ) -> ArtifactReleaseResult:
        """健康门通过前不修改当前指针。清理仅触及本次独占的暂存目录。"""

        completed: list[ArtifactReleaseStep] = []
        staged = None
        try:
            envelope = await self._catalog.resolve(identity)
            completed.append(ArtifactReleaseStep.RESOLVE)
            content = await self._downloader.download(envelope, target_url)
            completed.append(ArtifactReleaseStep.DOWNLOAD)
            staged = await self._staging.stage(envelope, content)
            completed.append(ArtifactReleaseStep.STAGE)
            verified = await self._verifier.verify(envelope, content)
            if (
                verified.identity != identity
                or not verified.digest_verified
                or not verified.signature_verified
            ):
                raise ValueError("artifact.verification_failed")
            completed.append(ArtifactReleaseStep.VERIFY)
            record = ArtifactActivationRecord(
                identity=identity, state=ArtifactActivationState.STAGED, staged_path=staged
            )
            if not await health_check(record):
                return ArtifactReleaseResult(
                    identity=identity,
                    completed_steps=tuple(completed),
                    activation=record.model_copy(update={"state": ArtifactActivationState.FAILED}),
                    rollback_performed=False,
                    failure_code="artifact.health_failed",
                )
            completed.append(ArtifactReleaseStep.HEALTH)
            committed = await self._activation.commit(record)
            completed.append(ArtifactReleaseStep.COMMIT)
            return ArtifactReleaseResult(
                identity=identity, completed_steps=tuple(completed), activation=committed
            )
        except BaseException:
            # Cancellation must propagate, including after the atomic commit.
            raise
        finally:
            if staged is not None:
                await self._staging.cleanup(staged)
