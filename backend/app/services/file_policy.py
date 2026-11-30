"""What the web file manager may touch.

* The whole filesystem can be browsed, but only paths inside the user's home folder can be
  changed (created, renamed, copied into, moved, deleted, written, uploaded to).
* Credential locations are always blocked: they are listed (so the folder doesn't look
  wrong) but can't be read, downloaded, copied, moved, renamed, deleted or written. This covers SSH/GPG keys, cloud and harness auth
  files, browser profiles (cookies, saved passwords), keyrings, the dashboard's own secrets,
  and process environments under /proc.
* Policy checks use the fully resolved path, so a symlink can't smuggle a blocked or
  out-of-home target past them.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from pathlib import Path

from app.config import settings


_CASE_INSENSITIVE = sys.platform == "darwin"


class PolicyError(PermissionError):
    pass


def home() -> Path:
    return Path(os.path.expanduser("~")).resolve()


# Relative to $HOME: whole directories or single files.
_HOME_BLOCKED = (
    ".ssh",
    ".gnupg",
    ".password-store",
    ".pki",
    ".aws",
    ".azure",
    ".kube",
    ".docker/config.json",
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    ".config/gh/hosts.yml",
    ".config/gcloud",
    ".local/share/keyrings",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    ".config/microsoft-edge",
    ".claude/.credentials.json",
    ".claude/sessions",
    ".codex/auth.json",
    ".hermes/auth.json",
    ".hermes/.env",
    ".gemini/oauth_creds.json",
    ".local/share/opencode/auth.json",
    ".config/agent-ops/desktop",
    ".local/share/Trash",
    ".claude.json",  # MCP server headers (bearer tokens)
    # macOS
    "Library/Keychains",
    "Library/Cookies",
    "Library/HTTPStorages",
    "Library/Safari",
    "Library/Messages",
    "Library/Mail",
    "Library/Containers",
    "Library/Group Containers",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Arc",
    "Library/Application Support/Firefox",
    "Library/Application Support/Waterfox",
    "Library/Application Support/Vivaldi",
    "Library/Application Support/Claude",
    "Library/Application Support/com.apple.TCC",
)
# Anywhere: file names that hold secrets.
_BLOCKED_NAMES = frozenset(
    {".env", "auth.json", "credentials", "credentials.json", ".credentials.json", "oauth_creds.json",
     "mcp_tokens.json", "gateway-password", ".netrc", ".git-credentials"}
)  # fmt: skip
_BLOCKED_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".keystore", ".jks")
# Outside home: never readable (process environments and command lines hold API keys).
_SYSTEM_BLOCKED = ("/proc", "/sys", "/dev", "/run", "/etc/shadow", "/etc/gshadow", "/root")


def _fold(name: str) -> str:
    """APFS treats `.SSH` and `.ssh` as one file, so macOS checks must ignore case too."""
    if not _CASE_INSENSITIVE:
        return name
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _under(path: Path, root: Path) -> bool:
    p, r = Path(_fold(str(path))), Path(_fold(str(root)))
    return p == r or r in p.parents


def resolve(raw: str) -> Path:
    """An absolute path with ~ expanded; `..` and symlinks resolved."""
    if not raw or "\x00" in raw:
        raise PolicyError("Missing or invalid path.")
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        raise PolicyError("Paths must be absolute.")
    return p.resolve()


def blocked_reason(path: Path) -> str | None:
    """Why `path` (already resolved) is off limits, or None."""
    h = home()
    name = _fold(path.name)
    if name in _BLOCKED_NAMES or name.startswith(_BLOCKED_PREFIXES) or name.endswith(_BLOCKED_SUFFIXES):
        return "This file can hold credentials, so the file manager won't open it."
    for rel in _HOME_BLOCKED:
        if _under(path, h / rel):
            return "Credential location: blocked in the file manager."
    data = settings.data_dir.expanduser().resolve()
    if _under(path, data / "run") or (
        _under(path, data) and any(k in name.lower() for k in ("password", "token", "secret", "auth"))
    ):
        # The dashboard's own state (server passwords, attach scripts, token hashes): never served.
        return "Dashboard secret: blocked in the file manager."
    for sys_path in _SYSTEM_BLOCKED:
        if _under(path, Path(sys_path)):
            return "System path: blocked in the file manager."
    return None


def check_read(path: Path) -> None:
    reason = blocked_reason(path)
    if reason:
        raise PolicyError(reason)


def check_listable(path: Path) -> None:
    """Folders can be listed unless they are a blocked credential/system location."""
    reason = blocked_reason(path)
    if reason:
        raise PolicyError(reason)


def check_write(path: Path) -> None:
    """`path` may be created / changed / removed."""
    if not _under(path, home()):
        raise PolicyError("Only files inside your home folder can be changed; the rest is read-only.")
    if path == home():
        raise PolicyError("The home folder itself can't be changed.")
    reason = blocked_reason(path)
    if reason:
        raise PolicyError(reason)


def check_tree(path: Path, write: bool) -> None:
    """For copies/moves/deletes of a folder: no blocked path anywhere inside it."""
    (check_write if write else check_read)(path)
    if path.is_dir() and not path.is_symlink():
        for root, dirs, files in os.walk(path):
            for n in dirs + files:
                reason = blocked_reason(Path(root) / n)
                if reason:
                    raise PolicyError(f"{Path(root) / n}: {reason}")


def is_writable(path: Path) -> bool:
    try:
        check_write(path)
    except PolicyError:
        return False
    return os.access(path, os.W_OK)
