# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Serving the web UI so that an upgrade can never mix old and new files.

Browsers may keep a script without asking again, so after an upgrade a cached
app.js could run against a new page and leave it blank. The page therefore
links its files under a folder named after their content, `/v-1a2b3c4d/app.js`.
Scripts import each other relatively and inherit the folder.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

WEB = Path(__file__).parent / "web"
_LINK = re.compile(r'((?:src|href)=")/([\w-][\w.-]*\.(?:js|css|svg|png)")')


def version() -> str:
    """Changes whenever a file in web/ does (also while developing)."""
    h = hashlib.sha256()
    for f in sorted(WEB.iterdir()):
        st = f.stat()
        h.update(f"{f.name}:{st.st_size}:{st.st_mtime_ns};".encode())
    return h.hexdigest()[:8]


def page(name: str) -> HTMLResponse:
    html = (WEB / name).read_text(encoding="utf-8")
    return HTMLResponse(_LINK.sub(rf"\g<1>/v-{version()}/\2", html))


class Assets(StaticFiles):
    """Static files, with or without the version folder in front."""

    def __init__(self) -> None:
        super().__init__(directory=str(WEB))

    def get_path(self, scope) -> str:
        return re.sub(r"^v-[0-9a-f]{8}/", "", super().get_path(scope))
