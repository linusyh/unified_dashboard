from __future__ import annotations

import asyncio
import json
import os
import shutil
from abc import ABC, abstractmethod
from typing import Any

import httpx


async def _run_cli(args: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="replace").strip(),
            stderr.decode("utf-8", errors="replace").strip(),
        )
    except asyncio.TimeoutError:
        return 124, "", "Timed out"
    except FileNotFoundError:
        return 127, "", f"Command not found: {args[0]}"
    except Exception as exc:
        return 1, "", str(exc)


class HarnessAdapter(ABC):
    """Pluggable adapter interface designed for Phase 1 Auth/Terminal and Phase 2-3 Unified Chat & Shared Brain."""

    id: str
    name: str
    vendor: str
    description: str
    login_command: str | None
    launch_command: str | None
    supports_terminal: bool = True

    @abstractmethod
    async def get_status(self) -> dict[str, Any]:
        raise NotImplementedError


class AntigravityAdapter(HarnessAdapter):
    id = "antigravity"
    name = "Antigravity"
    vendor = "Google"
    description = "Local Antigravity sessions via ConversationService HTTP+JSON API"
    login_command = None
    launch_command = None
    supports_terminal = False

    async def get_status(self) -> dict[str, Any]:
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        agy_bin = shutil.which("agy")

        authenticated = False
        details: dict[str, Any] = {
            "cli_path": agy_bin,
            "service_configured": bool(ls_addr and csrf),
            "conversations_count": None,
        }
        status_label = "Desktop Session"
        message = "Sign in via the Antigravity desktop app. Export ANTIGRAVITY_LS_ADDRESS + CSRF token or launch from Antigravity to connect."

        if ls_addr and csrf:
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.post(
                        f"http://{ls_addr}/product.v1.ConversationService/ListConversations",
                        headers={
                            "Content-Type": "application/json",
                            "Connect-Protocol-Version": "1",
                            "x-antigravity-csrf-token": csrf,
                        },
                        json={"pageSize": 20, "includeArchived": False},
                    )
                if resp.status_code == 200:
                    payload = resp.json()
                    authenticated = True
                    status_label = "Connected"
                    details["conversations_count"] = len(payload.get("conversations") or [])
                    message = f"Connected to local ConversationService ({details['conversations_count']} active conversations)."
                else:
                    message = f"ConversationService responded with HTTP {resp.status_code}."
            except Exception as exc:
                message = f"Local ConversationService unreachable: {exc}"

        return {
            "id": self.id,
            "name": self.name,
            "vendor": self.vendor,
            "description": self.description,
            "installed": bool(agy_bin or ls_addr),
            "binary_path": agy_bin or "local-service",
            "version": "Local API" if ls_addr else None,
            "authenticated": authenticated,
            "status_label": status_label,
            "account": None,
            "subscription": "Antigravity",
            "login_command": self.login_command,
            "launch_command": self.launch_command,
            "supports_terminal": self.supports_terminal,
            "message": message,
            "details": details,
        }


class ClaudeCodeAdapter(HarnessAdapter):
    id = "claude"
    name = "Claude Code"
    vendor = "Anthropic"
    description = "Anthropic Claude Code CLI with subscription OAuth and structured streaming"
    login_command = "claude auth login"
    launch_command = "claude"
    supports_terminal = True

    async def get_status(self) -> dict[str, Any]:
        binary = shutil.which("claude")
        if not binary:
            return {
                "id": self.id,
                "name": self.name,
                "vendor": self.vendor,
                "description": self.description,
                "installed": False,
                "binary_path": None,
                "version": None,
                "authenticated": False,
                "status_label": "Not Installed",
                "account": None,
                "subscription": None,
                "login_command": self.login_command,
                "launch_command": self.launch_command,
                "supports_terminal": self.supports_terminal,
                "message": "Install Claude Code CLI first.",
                "details": {},
            }

        ver_task = _run_cli([binary, "--version"], timeout=4.0)
        auth_task = _run_cli([binary, "auth", "status"], timeout=4.0)
        (ver_code, ver_out, _), (auth_code, auth_out, auth_err) = await asyncio.gather(ver_task, auth_task)

        version = ver_out.splitlines()[0].strip() if ver_code == 0 and ver_out else None
        authenticated = False
        account = None
        subscription = None
        details: dict[str, Any] = {}
        message = auth_err or "Not signed in. Launch login in terminal."

        if auth_code == 0 and auth_out:
            try:
                parsed = json.loads(auth_out)
                authenticated = bool(parsed.get("loggedIn"))
                account = parsed.get("email")
                subscription = parsed.get("subscriptionType") or parsed.get("authMethod")
                details = {
                    "auth_method": parsed.get("authMethod"),
                    "org_name": parsed.get("orgName"),
                }
                message = "Signed in via native Claude OAuth." if authenticated else "Not signed in."
            except json.JSONDecodeError:
                authenticated = "true" in auth_out.lower() or "logged in" in auth_out.lower()
                message = auth_out[:200]

        return {
            "id": self.id,
            "name": self.name,
            "vendor": self.vendor,
            "description": self.description,
            "installed": True,
            "binary_path": binary,
            "version": version,
            "authenticated": authenticated,
            "status_label": "Authenticated" if authenticated else "Sign-In Required",
            "account": account,
            "subscription": subscription,
            "login_command": self.login_command,
            "launch_command": self.launch_command,
            "supports_terminal": self.supports_terminal,
            "message": message,
            "details": details,
        }


class CodexAdapter(HarnessAdapter):
    id = "codex"
    name = "Codex CLI"
    vendor = "OpenAI"
    description = "OpenAI Codex CLI with ChatGPT / API auth and persistent terminal fallback"
    login_command = "codex login"
    launch_command = "codex"
    supports_terminal = True

    async def get_status(self) -> dict[str, Any]:
        binary = shutil.which("codex")
        if not binary:
            return {
                "id": self.id,
                "name": self.name,
                "vendor": self.vendor,
                "description": self.description,
                "installed": False,
                "binary_path": None,
                "version": None,
                "authenticated": False,
                "status_label": "Not Installed",
                "account": None,
                "subscription": None,
                "login_command": self.login_command,
                "launch_command": self.launch_command,
                "supports_terminal": self.supports_terminal,
                "message": "Install Codex CLI (`npm install -g --prefix ~/.local @openai/codex@latest`).",
                "details": {},
            }

        ver_task = _run_cli([binary, "--version"], timeout=4.0)
        auth_task = _run_cli([binary, "login", "status"], timeout=4.0)
        (ver_code, ver_out, _), (auth_code, auth_out, auth_err) = await asyncio.gather(ver_task, auth_task)

        version = ver_out.splitlines()[0].strip() if ver_code == 0 and ver_out else None
        combined = f"{auth_out} {auth_err}".strip()
        authenticated = auth_code == 0 and "logged in" in combined.lower() and "not logged in" not in combined.lower()
        subscription = "ChatGPT" if "chatgpt" in combined.lower() else ("API Key" if "api" in combined.lower() else None)

        return {
            "id": self.id,
            "name": self.name,
            "vendor": self.vendor,
            "description": self.description,
            "installed": True,
            "binary_path": binary,
            "version": version,
            "authenticated": authenticated,
            "status_label": "Authenticated" if authenticated else "Sign-In Required",
            "account": None,
            "subscription": subscription,
            "login_command": self.login_command,
            "launch_command": self.launch_command,
            "supports_terminal": self.supports_terminal,
            "message": combined or "Run `codex login` in terminal to sign in.",
            "details": {"user_local": binary.startswith(str(os.path.expanduser("~")))},
        }


class HarnessRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, HarnessAdapter] = {
            adapter.id: adapter
            for adapter in [AntigravityAdapter(), ClaudeCodeAdapter(), CodexAdapter()]
        }

    def get(self, harness_id: str) -> HarnessAdapter | None:
        return self._adapters.get(harness_id)

    async def get_all_statuses(self) -> list[dict[str, Any]]:
        results = await asyncio.gather(*(a.get_status() for a in self._adapters.values()))
        return list(results)


harness_registry = HarnessRegistry()
