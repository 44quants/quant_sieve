# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bubblewrap sandbox for everything a model under test wrote or runs.

Two callers: the OpenCode agent itself, and the grader, which executes the
code the model produced. Both see the system read-only, an empty $HOME, no
other disks and none of the user's sockets or credentials. Only the case's
workspace is writable.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

# Where people keep other disks. A model could otherwise read private files,
# or the test's own answer key.
_OTHER_DISKS = ("/mnt", "/media", "/srv", "/var/lib", "/var/tmp", "/root")
_SECRET_ENV = re.compile(
    r"KEY|TOKEN|SECRET|PASS|CREDENTIAL|_AUTH|SSH_|GPG|DBUS|WAYLAND|DISPLAY", re.I)


MISSING = ("bubblewrap (bwrap) is not installed, so model-written code cannot run "
           "safely. Install it, or set allow_unsandboxed = true in config.toml")


def available() -> bool:
    return shutil.which("bwrap") is not None


def clean_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment without credentials and session sockets."""
    src = os.environ if env is None else env
    return {k: v for k, v in src.items()
            if not _SECRET_ENV.search(k) and k != "XDG_RUNTIME_DIR"}


def wrap(cmd: list[str], workdir: Path, *, network: bool,
         readable: list[Path] | None = None) -> list[str]:
    """`cmd` inside the sandbox. `readable` paths stay visible, read-only.

    The caller checks available() first: running model output unprotected is a
    decision for the user (config `allow_unsandboxed`), never a silent fallback.
    """
    home = Path.home()
    args = [
        shutil.which("bwrap") or "bwrap",
        "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--new-session",
        "--ro-bind", "/", "/",
        "--dev", "/dev", "--proc", "/proc",
        "--tmpfs", "/tmp", "--tmpfs", "/run",
    ]
    if network:
        # name resolution lives under /run on systemd machines
        for p in ("/run/systemd/resolve", "/run/NetworkManager", "/run/resolvconf"):
            args += ["--ro-bind-try", p, p]
    else:
        args.append("--unshare-net")
    for d in _OTHER_DISKS:
        # a symlink cannot be a mount point; its target is covered by itself
        if os.path.isdir(d) and not os.path.islink(d):
            args += ["--tmpfs", d]
    args += ["--tmpfs", str(home)]
    # toolchains living in $HOME or on another disk must stay reachable
    keep = [home / ".local/share/mise/installs", *_toolchains(cmd), *(readable or [])]
    for p in keep:
        if p.exists():
            args += ["--ro-bind", str(p), str(p)]
    args += ["--bind", str(workdir), str(workdir), "--chdir", str(workdir), "--", *cmd]
    return args


def _toolchains(cmd: list[str]) -> list[Path]:
    """Folders of the programs we start, when they are not system ones."""
    out: list[Path] = []
    for name in (cmd[0], "python3", "node", "bash"):
        exe = shutil.which(name)
        if not exe:
            continue
        real = Path(exe).resolve()
        for p in (Path(exe), real):
            if p.is_relative_to("/usr") or p.is_relative_to("/bin"):
                continue
            # <prefix>/bin/<exe>: the prefix holds its libraries too
            out.append(p.parent.parent if p.parent.name == "bin"
                       and p.parent.parent not in (Path.home(), Path.home() / ".local")
                       else p)
    return out
