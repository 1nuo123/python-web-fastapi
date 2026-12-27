# 已签名的当前用户 Agent one-file 构建规格。
import json
import os
from pathlib import Path

project_root = Path(SPECPATH).parents[1]
version_file = os.environ["CODEX_AGENT_VERSION_FILE"]

protocol = project_root / "protocol" / "codex_app_server"
used_contract = protocol / "used_protocol_contract.json"
baseline = json.loads(used_contract.read_bytes())["baseline_codex_version"]

a = Analysis(
    [str(project_root / "src" / "cli" / "run_codex_host_agent.py")],
    pathex=[str(project_root)],
    binaries=[],
    datas=[
        (str(used_contract), "protocol/codex_app_server"),
        (str(protocol / baseline / "manifest.json"), f"protocol/codex_app_server/{baseline}"),
        (str(protocol / "LICENSE*"), "protocol/codex_app_server"),
        (str(protocol / "THIRD_PARTY_NOTICES.md"), "protocol/codex_app_server"),
    ],
    hiddenimports=[
        "cryptography.hazmat.bindings._rust",
        "tkinter",
        "tkinter.filedialog",
        "tkinter.messagebox",
    ],
    excludes=["pytest", "nox", "scripts.evidence", "loguru"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="codex-remote-agent",
    console=False,
    version=version_file,
)
