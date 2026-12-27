"""Sign an installer payload offline, then publish exactly those bytes through a resumable draft."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from src.core.codex_contract.agent_release_manifest_contract import (
    AGENT_EXECUTABLE_FILE_NAME as EXE,
)
from src.core.codex_contract.agent_release_manifest_contract import (
    AGENT_INSTALLER_FILE_NAME as MSI,
)
from src.core.codex_contract.agent_release_manifest_contract import (
    AGENT_RELEASE_MANIFEST_TARGET_PATH as CATALOG,
)
from src.core.codex_contract.agent_release_manifest_contract import (
    CATALOG_LIMIT,
    AgentExecutableReceipt,
    AgentExecutableReceiptPayload,
    AgentReleaseCatalogPayload,
    AgentReleaseChannel,
    SignedAgentReleaseCatalog,
    canonical_payload_json,
    parse_agent_release_version,
)
from src.infrastructure.artifact_release.ed25519_release_verifier import Ed25519ReleaseVerifier
from src.infrastructure.artifact_release.release_catalog_store import atomic_write_json
from src.infrastructure.codex_agent.agent_configuration import AgentBootstrapSettingsLoader
from src.infrastructure.codex_agent.agent_executable_selector import WindowsAgentFileVersionReader

RECEIPT = EXE + ".sig.json"
ROOT = Path(__file__).resolve().parents[2]
Asset = dict[str, Any]


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def signing_key(path: Path | None) -> Ed25519PrivateKey:
    if path is not None:
        key_path = path.resolve(strict=True)
        if key_path.is_relative_to(ROOT) or any((p / ".git").exists() for p in key_path.parents):
            raise ValueError("Keep the private signing key outside repositories.")
        data = key_path.read_bytes()
    else:
        if (
            os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.getenv("GITHUB_ACTIONS") != "true"
        ):
            raise ValueError("Use --private-key-file outside GitHub Actions.")
        data = base64.b64decode(os.environ.pop("AGENT_SIGNING_KEY_BASE64"), validate=True)
    if data.startswith(b"-----BEGIN"):
        key = load_pem_private_key(data, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("An Ed25519 key is required.")
        return key
    return Ed25519PrivateKey.from_private_bytes(data)


def sign(
    payload: AgentExecutableReceiptPayload | AgentReleaseCatalogPayload,
    key: Ed25519PrivateKey,
    key_id: str,
) -> dict[str, str]:
    raw = canonical_payload_json(payload)
    return dict(
        key_id=key_id,
        canonical_payload_json=raw,
        signature_ed25519_base64=base64.b64encode(key.sign(raw.encode("utf-8"))).decode("ascii"),
    )


def build_receipt(args: argparse.Namespace, key: Ed25519PrivateKey) -> AgentExecutableReceipt:
    if args.exe.name != EXE or WindowsAgentFileVersionReader().read(args.exe) != args.version:
        raise ValueError("Executable name or Windows version resource mismatch.")
    payload = AgentExecutableReceiptPayload(
        product="codex-remote-agent",
        file_name="codex-remote-agent.exe",
        version=args.version,
        size_bytes=args.exe.stat().st_size,
        sha256=digest(args.exe),
        channel=args.channel,
        source_revision=args.source_revision,
    )
    return AgentExecutableReceipt(**sign(payload, key, args.key_id))


def verify_installer(
    stage: Path, args: argparse.Namespace, receipt: AgentExecutableReceipt
) -> tuple[bool, dict[str, str]]:
    with tempfile.TemporaryDirectory(prefix="agent-msi-") as directory:
        root = Path(directory)
        subprocess.run(
            ["msiexec.exe", "/a", str(stage / MSI), "/qn", "/norestart", f"TARGETDIR={root}"],
            check=True,
            timeout=180,
        )

        def extracted(name: str) -> Path:
            matches = list(root.rglob(name))
            if len(matches) != 1:
                raise ValueError(f"Expected exactly one {name} in the installer")
            return matches[0]

        bootstrap = AgentBootstrapSettingsLoader().load(extracted("agent-bootstrap.toml"))
        release = bootstrap.release
        if (
            release is None
            or release.channel != args.channel
            or bootstrap.agent_version != args.version
        ):
            raise ValueError("Installer release profile mismatch.")
        if release.minimum_security_version != args.minimum_security_version:
            raise ValueError("Security floor does not match the installed bootstrap.")
        keys = release.trusted_release_public_keys
        payload = Ed25519ReleaseVerifier.verify_receipt(receipt, keys)
        if AgentExecutableReceipt.model_validate_json(extracted(RECEIPT).read_bytes()) != receipt:
            raise ValueError("MSI executable receipt does not match the signed build.")
        for path in (extracted(EXE), stage / EXE):
            if path.stat().st_size != payload.size_bytes or digest(path) != payload.sha256:
                raise ValueError("Installer payload differs from the signed EXE.")
        return release.enabled, keys


class GitHubDraft:
    def __init__(self, client: httpx.Client, repository: str, tag: str) -> None:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
            raise ValueError("Expected owner/repository.")
        self.client = client
        self.repository = repository
        self.tag = tag
        self.endpoint = f"https://api.github.com/repos/{repository}/releases"
        self.public_url = f"https://github.com/{repository}/releases/download/{tag}"
        self.release = self._find_or_create()
        self.id = int(self.release["id"])
        self.assets: dict[str, Asset] = {asset["name"]: asset for asset in self.release["assets"]}

    def _find_or_create(self) -> Asset:
        page = 1
        while True:
            response = self.client.get(self.endpoint, params={"per_page": 100, "page": page})
            releases = response.raise_for_status().json()
            for release in releases:
                if release["tag_name"] == self.tag:
                    return dict(release)
            if len(releases) < 100:
                break
            page += 1
        result = self.client.post(
            self.endpoint, json={"tag_name": self.tag, "name": self.tag, "draft": True}
        )
        return dict(result.raise_for_status().json())

    def _download(self, asset: Asset, *, capture: bool = False) -> tuple[str, bytes]:
        url = f"{self.endpoint}/assets/{int(asset['id'])}"
        checksum = hashlib.sha256()
        raw = bytearray()
        with self.client.stream(
            "GET", url, headers={"Accept": "application/octet-stream"}, follow_redirects=True
        ) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=65536):
                checksum.update(chunk)
                if capture:
                    if len(raw) + len(chunk) > CATALOG_LIMIT:
                        raise ValueError("Oversized release catalog")
                    raw.extend(chunk)
        return checksum.hexdigest(), bytes(raw)

    def uploaded_asset(self, name: str) -> Asset | None:
        asset = self.assets.get(name)
        if asset is None or asset.get("state") != "starter":
            return asset
        # GitHub may retain an empty placeholder after an upstream 502.
        # A completed asset is immutable, including on a draft.
        if not self.release["draft"] or asset["size"] != 0 or asset.get("digest"):
            raise ValueError(f"Unfinished or conflicting asset for {name}")
        url = f"{self.endpoint}/assets/{int(asset['id'])}"
        current = self.client.get(url).raise_for_status().json()
        if current.get("state") == "uploaded":
            self.assets[name] = dict(current)
            return self.assets[name]
        if (
            current.get("state") != "starter"
            or current.get("size") != 0
            or current.get("digest")
            or current.get("name") != name
        ):
            raise ValueError(f"Remote asset changed for {name}")
        self.client.delete(url).raise_for_status()
        del self.assets[name]
        return None

    def ensure_asset(self, path: Path) -> None:
        sha = digest(path)
        asset = self.uploaded_asset(path.name)
        if asset is None:
            if not self.release["draft"]:
                raise ValueError("Published release is missing expected assets.")
            with path.open("rb") as content:
                result = self.client.post(
                    f"https://uploads.github.com/repos/{self.repository}/releases/{self.id}/assets",
                    params={"name": path.name},
                    content=content,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(path.stat().st_size),
                    },
                )
                asset = dict(result.raise_for_status().json())
            self.assets[path.name] = asset
        if (
            asset["size"] != path.stat().st_size
            or (asset.get("digest") and asset["digest"] != "sha256:" + sha)
            or self._download(asset)[0] != sha
        ):
            raise ValueError(f"Remote digest conflict for {path.name}")

    def publish(self) -> None:
        if self.release["draft"]:
            result = self.client.patch(
                f"{self.endpoint}/{self.id}", json={"draft": False, "make_latest": "true"}
            )
            if result.raise_for_status().json()["draft"]:
                raise RuntimeError("Release is still a draft.")

    def previous_floor(self, keys: dict[str, str], channel: AgentReleaseChannel) -> str:
        result = self.client.get(self.endpoint + "/latest")
        if result.status_code == 404:
            return "0.0.0"
        latest = result.raise_for_status().json()
        if latest["id"] == self.id:
            return "0.0.0"
        old = next((asset for asset in latest["assets"] if asset["name"] == CATALOG), None)
        if old is None:
            return "0.0.0"
        return Ed25519ReleaseVerifier.historical_security_floor(
            SignedAgentReleaseCatalog.model_validate_json(self._download(old, capture=True)[1]),
            keys,
            channel,
        )


def publish(
    args: argparse.Namespace, key: Ed25519PrivateKey, receipt: AgentExecutableReceipt
) -> None:
    repository = args.release_root.resolve()
    target = repository / "releases" / args.version
    repository.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=repository.parent, prefix="agent-publish-") as temp:
        stage = Path(temp) / args.version
        stage.mkdir()
        shutil.copyfile(args.exe, stage / EXE)
        shutil.copyfile(args.msi, stage / MSI)
        atomic_write_json(stage / RECEIPT, receipt)
        enabled, keys = verify_installer(stage, args, receipt)
        if target.exists():
            for name in (EXE, MSI, RECEIPT):
                if digest(target / name) != digest(stage / name):
                    raise ValueError(f"Immutable local release conflict for {name}")
        for name in (
            "build-evidence.json",
            "source-files.sha256.json",
            "codex-agent.cdx.json",
            "codex-agent.spdx.json",
        ):
            src = args.msi.parent / name
            if src.is_file():
                shutil.copyfile(src, stage / name)
        with httpx.Client(
            headers={
                "Authorization": "Bearer " + os.environ["GH_TOKEN"],
                "Accept": "application/vnd.github+json",
            },
            timeout=180,
        ) as client:
            draft = GitHubDraft(client, args.repository, "v" + args.version)
            existing = draft.uploaded_asset(CATALOG)
            previous_floor = draft.previous_floor(keys, args.channel)
            floor = parse_agent_release_version(args.minimum_security_version)
            if floor < parse_agent_release_version(previous_floor) or (
                args.forced
                and floor == parse_agent_release_version(previous_floor)
                and not existing
            ):
                raise ValueError(
                    "Invalid security floor or forced update without a floor increase."
                )

            def artifact(name: str) -> dict[str, object]:
                path = stage / name
                return dict(
                    url=f"{draft.public_url}/{name}",
                    size_bytes=path.stat().st_size,
                    sha256=digest(path),
                )

            for name in (MSI, EXE, RECEIPT):
                draft.ensure_asset(stage / name)
            published_at = datetime.now(UTC)
            # A timed-out catalog upload may already have committed. Reuse its signed time.
            if existing:
                uploaded = SignedAgentReleaseCatalog.model_validate_json(
                    draft._download(existing, capture=True)[1]
                )
                published_at = Ed25519ReleaseVerifier.verify_catalog(uploaded, keys).published_at
            payload = AgentReleaseCatalogPayload.model_validate(
                dict(
                    product="codex-remote-agent",
                    channel=args.channel,
                    platform="windows",
                    architecture="x86_64",
                    version=args.version,
                    minimum_launcher_version=args.minimum_launcher_version,
                    minimum_security_version=args.minimum_security_version,
                    published_at=published_at,
                    expires_at=published_at + timedelta(days=args.valid_days),
                    available=not args.paused,
                    rollout_percent=args.rollout_percent,
                    forced=args.forced,
                    source_repository=args.source_repository,
                    source_revision=args.source_revision,
                    source_dirty=args.source_dirty,
                    installer_msi=dict(**artifact(MSI), automatic_updates_enabled=enabled),
                    runtime_exe=artifact(EXE),
                )
            )
            envelope = SignedAgentReleaseCatalog(**sign(payload, key, args.key_id))
            Ed25519ReleaseVerifier.verify_catalog(envelope, keys)
            atomic_write_json(stage / CATALOG, envelope)
            if target.exists() and digest(target / CATALOG) != digest(stage / CATALOG):
                raise ValueError("Immutable local catalog conflict.")
            draft.ensure_asset(stage / CATALOG)
            draft.publish()
        if not target.exists():
            checksums = {name: digest(stage / name) for name in (MSI, EXE, RECEIPT, CATALOG)}
            (stage / "SHA256SUMS.json").write_text(
                json.dumps(checksums, indent=2), encoding="utf-8"
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            stage.rename(target)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--msi", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--source-repository", default="1nuo123/python-web-fastapi")
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--source-dirty", action="store_true")
    parser.add_argument(
        "--channel", type=AgentReleaseChannel, choices=list(AgentReleaseChannel), required=True
    )
    parser.add_argument("--private-key-file", type=Path)
    parser.add_argument("--key-id", required=True)
    parser.add_argument(
        "--receipt-only", action="store_true", help="Sign beside the EXE before WiX packaging"
    )
    parser.add_argument("--public-keys-output", type=Path)
    parser.add_argument("--additional-public-keys", type=Path)
    parser.add_argument("--repository", default="1nuo123/codex-remote-agent-releases")
    parser.add_argument(
        "--release-root", type=Path, default=ROOT.parent / "codex-remote-agent-releases"
    )
    parser.add_argument("--minimum-launcher-version", required=False, default="0.2.0")
    parser.add_argument("--minimum-security-version", default="0.0.0")
    parser.add_argument("--valid-days", type=int, default=90)
    parser.add_argument("--rollout-percent", type=int, default=0)
    parser.add_argument("--paused", action="store_true")
    parser.add_argument("--forced", action="store_true")
    args = parser.parse_args(argv)
    if not args.receipt_only and (not args.msi or not os.environ.get("GH_TOKEN")):
        parser.error("Publishing requires --msi and GH_TOKEN")
    key = signing_key(args.private_key_file)
    receipt = build_receipt(args, key)
    if args.receipt_only:
        keys = (
            {}
            if not args.additional_public_keys
            else json.loads(args.additional_public_keys.read_text("utf-8-sig"))
        )
        public = base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii")
        if keys.setdefault(args.key_id, public) != public:
            raise ValueError("Signing key ID already assigned to a different public key.")
        Ed25519ReleaseVerifier.verify_receipt(receipt, keys)
        atomic_write_json(args.exe.with_name(RECEIPT), receipt)
        if args.public_keys_output:
            args.public_keys_output.write_text(json.dumps(keys), encoding="utf-8")
        return
    publish(args, key, receipt)


if __name__ == "__main__":
    main()
