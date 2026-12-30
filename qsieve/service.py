# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""systemd user unit for the daemon — generated, so the paths are always right."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

UNIT = "qsieve.service"


def unit_path() -> Path:
    from .config import _conf_dir
    return _conf_dir().parent / "systemd/user" / UNIT


def unit_text() -> str:
    exe = Path(sys.argv[0]).resolve()
    if exe.name != "qsieve" or not exe.is_file():
        exe = Path(shutil.which("qsieve") or Path(sys.executable).with_name("qsieve"))
    # systemd starts user units with a bare PATH; nvidia-smi/rocm-smi may live
    # outside it (WSL, NixOS, /opt/rocm/bin)
    import os
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin").replace("%", "%%")
    return f"""\
[Unit]
Description=QuantSieve daemon (local LLM benchmark)
After=default.target

[Service]
ExecStart="{exe}" serve
Environment="PATH={path}"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def install() -> Path:
    p = unit_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(unit_text())
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", UNIT], check=True)
    return p


def uninstall() -> bool:
    p = unit_path()
    if not p.exists():
        return False
    subprocess.run(["systemctl", "--user", "disable", "--now", UNIT], check=False)
    p.unlink()
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return True
