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
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "quantsieve"

DEFAULT_OLLAMA_URL = "http://localhost:11434"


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
    conf_dir.mkdir(parents=True, exist_ok=True)
    t = secrets.token_hex(24)
    f.write_text(t + "\n")
    f.chmod(0o600)
    return t


def rotate_token(conf_dir: Path | None = None) -> str:
    """Generate a NEW token, replacing the old one (mode 600).

    Every session/cookie minted under the old token dies — but a running
    daemon keeps its in-memory copy until restart, so rotate only takes
    effect there after `qsieve serve` is restarted.
    """
    conf_dir = conf_dir or _conf_dir()
    conf_dir.mkdir(parents=True, exist_ok=True)
    f = conf_dir / "token"
    t = secrets.token_hex(24)
    f.write_text(t + "\n")
    f.chmod(0o600)
    return t


def _load_file_config() -> dict:
    path = _config_file()
    if path.is_file():
        try:
            return tomllib.loads(path.read_text())
        except Exception:
            return {}
    return {}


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


def load_config() -> Config:
    file_cfg = _load_file_config()
    cfg = Config()

    if "ollama_url" in file_cfg:
        cfg.ollama_url = str(file_cfg["ollama_url"]).rstrip("/")
    if "home" in file_cfg:
        cfg.home = Path(file_cfg["home"]).expanduser()
    if "port" in file_cfg:
        cfg.port = int(file_cfg["port"])
    if "default_num_ctx" in file_cfg:
        cfg.default_num_ctx = int(file_cfg["default_num_ctx"])
    if "thinking_num_ctx" in file_cfg:
        cfg.thinking_num_ctx = int(file_cfg["thinking_num_ctx"])
    if "default_timeout_s" in file_cfg:
        cfg.default_timeout_s = int(file_cfg["default_timeout_s"])
    if "max_concurrent_runs" in file_cfg:
        cfg.max_concurrent_runs = int(file_cfg["max_concurrent_runs"])

    if v := os.environ.get("QSIEVE_OLLAMA_URL"):
        cfg.ollama_url = v.rstrip("/")
    if v := os.environ.get("QSIEVE_HOME"):
        cfg.home = Path(v).expanduser()
    if v := os.environ.get("QSIEVE_PORT"):
        cfg.port = int(v)

    cfg.home = cfg.home.expanduser().resolve()
    return cfg


_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = load_config()
        _config.ensure_dirs()
    return _config
