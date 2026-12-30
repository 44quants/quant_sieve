# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""QuantSieve configuration.

Resolution order for every setting:
  1. environment variable  QSIEVE_*
  2. ~/.config/quantsieve/config.toml
  3. defaults below

Data lives in QSIEVE_HOME (default ~/.local/share/quantsieve):
  qsieve.db     results database
  tests/        user-authored tests (also where the web UI writes new tests)
"""

from __future__ import annotations

import os
import re
import secrets
import tomllib
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .engine.servers import ServerSpec

APP_NAME = "quantsieve"

DEFAULT_OLLAMA_URL = "http://localhost:11434"


class ConfigError(Exception):
    """The config file or environment holds something we cannot use."""


def _conf_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / APP_NAME


def _config_file() -> Path:
    return _conf_dir() / "config.toml"


def ensure_token(conf_dir: Path | None = None) -> str:
    """Daemon auth token — generated once, lives in conf dir (mode 600).

    `qsieve token` prints it; API clients send `Authorization: Bearer <token>`
    or the qsieve_token cookie.
    """
    conf_dir = conf_dir or _conf_dir()
    f = conf_dir / "token"
    try:
        t = f.read_text().strip()
        if t:
            if f.stat().st_mode & 0o077:
                f.chmod(0o600)
            return t
    except FileNotFoundError:
        pass
    return rotate_token(conf_dir)


def rotate_token(conf_dir: Path | None = None) -> str:
    """Generate a NEW token, replacing the old one (mode 600).

    Every session/cookie minted under the old token dies; a running
    daemon re-reads the file when it changes, so rotation applies on the
    next request — no restart needed.
    """
    conf_dir = conf_dir or _conf_dir()
    conf_dir.mkdir(parents=True, exist_ok=True)
    t = secrets.token_hex(24)
    # private from its first byte, and never half-written for a reader
    tmp = conf_dir / f".token.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(t + "\n")
    os.replace(tmp, conf_dir / "token")
    return t


def _load_file_config() -> dict:
    path = _config_file()
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        # Carrying on with defaults would open a different, empty database.
        raise ConfigError(f"{path}: {e}") from e


@dataclass
class Config:
    ollama_url: str = DEFAULT_OLLAMA_URL
    home: Path = field(default_factory=lambda: Path.home() / ".local" / "share" / APP_NAME)
    port: int = 8399
    default_num_ctx: int = 8192
    thinking_num_ctx: int = 16384
    default_timeout_s: int = 900
    opencode_timeout_s: int = 900
    max_concurrent_runs: int = 1
    allow_unsandboxed: bool = False    # run model-written code without bubblewrap
    servers: list["ServerSpec"] = field(default_factory=list)   # [[servers]]

    @property
    def db_path(self) -> Path:
        return self.home / "qsieve.db"

    @property
    def conf_dir(self) -> Path:
        return _conf_dir()

    @property
    def user_tests_dir(self) -> Path:
        return self.home / "tests"

    @property
    def builtin_tests_dir(self) -> Path:
        return Path(__file__).resolve().parent / "builtin_tests"

    def test_dirs(self, cwd: Path | None = None) -> list[Path]:
        """Directories scanned for tests, in priority order.

        cwd/tests wins (project-local tests), then user tests, then builtin.
        """
        dirs: list[Path] = []
        cwd = cwd or Path.cwd()
        local = cwd / "tests"
        if local.is_dir():
            dirs.append(local)
        dirs.append(self.user_tests_dir)
        dirs.append(self.builtin_tests_dir)
        # de-dup while preserving order
        seen: set[Path] = set()
        out: list[Path] = []
        for d in dirs:
            r = d.resolve()
            if r not in seen:
                seen.add(r)
                out.append(r)
        return out

    def ensure_dirs(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        self.user_tests_dir.mkdir(parents=True, exist_ok=True)


def _coerce(where: str, raw: Any, kind: type) -> Any:
    if kind is bool:
        if isinstance(raw, bool):
            return raw
        raise ConfigError(f"{where} must be true or false, not {raw!r}")
    if kind is int:
        try:
            n = int(raw)
        except (TypeError, ValueError):
            n = 0
        if n > 0 and not isinstance(raw, bool):
            return n
        raise ConfigError(f"{where} must be a positive whole number, not {raw!r}")
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{where} must be text, not {raw!r}")
    return Path(raw).expanduser() if issubclass(kind, Path) else raw


_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$")


def _servers(raw: Any, where: str) -> list["ServerSpec"]:
    """[[servers]]: inference servers next to ollama (engine/servers.py)."""
    from .engine.aliases import registry_name
    from .engine.servers import ServerSpec

    if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
        raise ConfigError(f"{where} must be written as [[servers]] tables")
    known = {f.name: f for f in fields(ServerSpec)}
    out: list[ServerSpec] = []
    for i, r in enumerate(raw, 1):
        at = f"{where} no. {i}" + (f" ({r['name']})" if r.get("name") else "")
        if strange := sorted(set(r) - set(known)):
            raise ConfigError(f"{at}: unknown setting {strange}; known are {sorted(known)}")
        vals: dict[str, Any] = {}
        for k, v in r.items():
            kind = {"start_timeout_s": int, "num_ctx": int, "size_gb": float,
                    "request": dict, "files": list}.get(k, str)
            if kind is float and isinstance(v, int) and not isinstance(v, bool):
                v = float(v)
            if not isinstance(v, kind) or isinstance(v, bool):
                raise ConfigError(f"{at}: {k} must be of type {kind.__name__}, not {v!r}")
            if kind is list and not all(isinstance(x, str) for x in v):
                raise ConfigError(f"{at}: {k} must be a list of texts")
            vals[k] = v
        for f in known.values():
            if f.default is MISSING and f.default_factory is MISSING and not vals.get(f.name):
                raise ConfigError(f"{at}: '{f.name}' is missing")
        s = ServerSpec(**vals)
        if not _NAME_RE.match(s.name):
            raise ConfigError(f"{at}: name may hold letters, digits and . _ : / - only")
        if registry_name(s.name) != s.name:
            raise ConfigError(f"{at}: a name must not end in a context size; results would "
                              f"land under '{registry_name(s.name)}'")
        if not re.match(r"^https?://[^/]+", s.url):
            raise ConfigError(f"{at}: url must start with http:// or https://")
        for o in out:
            if o.name == s.name:
                raise ConfigError(f"{at}: this name is used twice")
            if o.url.rstrip("/") == s.url.rstrip("/") and not (o.model and s.model):
                raise ConfigError(f"{at}: shares its url with {o.name}, so both need 'model' "
                                  "(the id in /v1/models) to be told apart")
        out.append(s)
    return out


def load_config() -> Config:
    file_cfg = _load_file_config()
    cfg = Config()

    env = {k: v for k in ("ollama_url", "home", "port")
           if (v := os.environ.get("QSIEVE_" + k.upper()))}
    for f in fields(Config):
        where, raw = ((f"QSIEVE_{f.name.upper()}", env[f.name]) if f.name in env
                      else (f"{_config_file()}: {f.name}", file_cfg.get(f.name)))
        if raw is None:
            continue
        if f.name == "servers":
            cfg.servers = _servers(raw, where)
            continue
        setattr(cfg, f.name, _coerce(where, raw, type(getattr(cfg, f.name))))
    cfg.ollama_url = cfg.ollama_url.rstrip("/")

    cfg.home = cfg.home.expanduser().resolve()
    return cfg


def config_stamp() -> float:
    """Changes when config.toml does."""
    try:
        return _config_file().stat().st_mtime
    except OSError:
        return 0.0


def remove_server(name: str) -> None:
    """Take one [[servers]] entry out of config.toml; the rest of the file,
    comments included, stays as it is."""
    path = _config_file().resolve()              # it may be a link to dotfiles
    by_hand = f"remove the [[servers]] entry '{name}' from {path} by hand"
    try:
        text = path.read_text()
        want = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{e}; {by_hand}") from None
    entries = want.get("servers") or []
    at = next((i for i, s in enumerate(entries) if s.get("name") == name), None)
    if at is None:
        raise ConfigError(f"{path} has no [[servers]] entry '{name}'")
    del entries[at]
    if not entries:
        del want["servers"]

    lines = text.splitlines(keepends=True)
    heads = [i for i, l in enumerate(lines) if re.match(r"\s*\[\[\s*servers\s*\]\]", l)]
    rest = ""
    if at < len(heads):
        def above(i: int) -> int:
            """Comments right above a table belong to it."""
            while i and lines[i - 1].lstrip().startswith("#"):
                i -= 1
            return i
        start = heads[at]
        end = next((i for i in range(start + 1, len(lines))
                    if re.match(r"\s*\[(?!\s*servers\s*\.)", lines[i])), len(lines))
        # a comment above the first entry may be about all of them
        top = above(start) if at else start
        rest = "".join(lines[:top] + lines[above(end) if end < len(lines) else end:])
    try:
        same = tomllib.loads(rest) == want
    except tomllib.TOMLDecodeError:
        same = False
    if not same:                                 # written in some way we do not follow
        raise ConfigError(by_hand)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(rest)
    tmp.chmod(path.stat().st_mode & 0o777)
    tmp.replace(path)


_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = load_config()
        _config.ensure_dirs()
    return _config
