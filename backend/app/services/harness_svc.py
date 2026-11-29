from __future__ import annotations

import asyncio
import json
import os
import re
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
    description = "Antigravity CLI (`agy`) & local ConversationService with full streaming and tmux fallback"
    login_command = "agy"
    launch_command = "agy"
    supports_terminal = True

    async def get_status(self) -> dict[str, Any]:
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        agy_bin = shutil.which("agy")

        authenticated = bool(agy_bin)
        details: dict[str, Any] = {
            "cli_path": agy_bin,
            "service_configured": bool(ls_addr and csrf),
            "conversations_count": None,
        }
        status_label = "CLI Ready" if agy_bin else "Desktop Session"
        message = (
            "Ready via `agy` CLI (`--output-format=stream-json` + `--resume`)."
            if agy_bin
            else "Install `agy` CLI or launch from Antigravity desktop session."
        )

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
                    message = f"Ready via `agy` CLI + ConversationService ({details['conversations_count']} active conversations)."
            except Exception:
                pass

        return {
            "id": self.id,
            "name": self.name,
            "vendor": self.vendor,
            "description": self.description,
            "installed": bool(agy_bin or ls_addr),
            "binary_path": agy_bin or "local-service",
            "version": "agy CLI" if agy_bin else ("Local API" if ls_addr else None),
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


class OpenCodeAdapter(HarnessAdapter):
    id = "opencode"
    name = "OpenCode"
    vendor = "Open Source"
    description = "Model-agnostic open-source coding CLI (75+ cloud & local providers, JSON streaming, MCP)"
    login_command = "opencode auth login"
    launch_command = "opencode"
    supports_terminal = True

    async def get_status(self) -> dict[str, Any]:
        binary = shutil.which("opencode")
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
                "message": "Install OpenCode CLI (`npm install -g opencode-ai@latest`).",
                "details": {},
            }

        ver_task = _run_cli([binary, "--version"], timeout=4.0)
        auth_task = _run_cli([binary, "auth", "list"], timeout=4.0)
        (ver_code, ver_out, _), (auth_code, auth_out, auth_err) = await asyncio.gather(ver_task, auth_task)

        version = ver_out.splitlines()[0].strip() if ver_code == 0 and ver_out else None
        auth_file = os.path.expanduser("~/.local/share/opencode/auth.json")
        providers: list[str] = []
        if os.path.isfile(auth_file):
            try:
                raw = json.loads(open(auth_file, encoding="utf-8").read())
                if isinstance(raw, dict):
                    providers = list(raw.keys())
            except Exception:
                pass

        # Also check common env API keys or local Ollama config if auth.json is empty
        config_file = os.path.expanduser("~/.config/opencode/opencode.json")
        has_config = os.path.isfile(config_file)
        authenticated = len(providers) > 0
        if not authenticated and auth_code == 0 and auth_out and "0 credentials" not in auth_out.lower():
            authenticated = True

        subscription = ", ".join(providers[:3]) if providers else ("Configured" if has_config else None)
        message = (
            f"Configured providers: {', '.join(providers)}."
            if providers
            else (auth_err or "No providers configured yet — click Re-Auth to run `opencode auth login` in tmux.")
        )

        return {
            "id": self.id,
            "name": self.name,
            "vendor": self.vendor,
            "description": self.description,
            "installed": True,
            "binary_path": binary,
            "version": version,
            "authenticated": authenticated,
            "status_label": "Authenticated" if authenticated else "Setup Provider",
            "account": f"{len(providers)} provider(s)" if providers else None,
            "subscription": subscription,
            "login_command": self.login_command,
            "launch_command": self.launch_command,
            "supports_terminal": self.supports_terminal,
            "message": message,
            "details": {"providers": providers, "user_local": binary.startswith(str(os.path.expanduser("~")))},
        }


# Masked key fragments some `hermes status --full` sections print (e.g. "sk-or-v1...a1b2",
# "AIza***"): never let them reach the UI, even though the summary view omits them.
_MASKED_SECRET_RE = re.compile(r"\b[\w-]{2,}(?:\.{3}|…|\*{2,})[\w*-]*|\bsk-[\w-]+")


def _scrub(text: str) -> str:
    return _MASKED_SECRET_RE.sub("[redacted]", text)


def _status_fields(out: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in out.splitlines():
        m = re.match(r"^\s*([A-Za-z][A-Za-z ]{1,20}):\s+(.+?)\s*$", line)
        if m:
            fields[m.group(1).strip().lower()] = _scrub(m.group(2))
    return fields


class HermesAdapter(HarnessAdapter):
    id = "hermes"
    name = "Hermes Agent"
    vendor = "Nous Research"
    description = "Hermes Agent CLI: any provider (OpenRouter, DeepSeek, Nous Portal, ...), skills, MCP, gateway-hosted sessions"
    login_command = "hermes model"
    launch_command = "hermes chat --cli"
    supports_terminal = True

    async def get_status(self) -> dict[str, Any]:
        binary = shutil.which("hermes")
        base = {
            "id": self.id,
            "name": self.name,
            "vendor": self.vendor,
            "description": self.description,
            "login_command": self.login_command,
            "launch_command": self.launch_command,
            "supports_terminal": self.supports_terminal,
            "account": None,
        }
        if not binary:
            return {
                **base,
                "installed": False,
                "binary_path": None,
                "version": None,
                "authenticated": False,
                "status_label": "Not Installed",
                "subscription": None,
                "message": "Install Hermes Agent (see hermes-agent.nousresearch.com).",
                "details": {},
            }
        # Delegated: Hermes reports its own state; keys/auth files are never read here.
        (ver_code, ver_out, _), (st_code, st_out, st_err), (gw_code, gw_out, gw_err) = await asyncio.gather(
            _run_cli([binary, "--version"], timeout=6.0),
            _run_cli([binary, "status"], timeout=10.0),
            _run_cli([binary, "gateway", "status"], timeout=10.0),
        )
        version = None
        if ver_code == 0 and ver_out:
            m = re.search(r"v(\d+\.\d+\.\d+[^\s]*)", ver_out.splitlines()[0])
            version = m.group(1) if m else ver_out.splitlines()[0][:60]
        fields = _status_fields(st_out) if st_code == 0 else {}
        providers = [p.strip() for p in fields.get("providers", "").split(",") if p.strip() and p.strip().lower() != "none"]
        model = fields.get("model")
        provider = fields.get("provider")
        authenticated = bool(providers) or bool(provider and provider.lower() not in ("none", "not configured"))
        gateway = fields.get("gateway", "")
        warnings = [
            _scrub(l.strip("⚠ ").strip())
            for l in f"{gw_out}\n{gw_err}".splitlines()[:6]
            if l.lstrip().startswith("⚠") or "outdated" in l.lower()
        ]
        hints = [_scrub(l.strip()) for l in gw_out.splitlines()[:6] if l.strip().startswith("Run:")]
        parts = []
        if model:
            parts.append(f"Default model {model}" + (f" via {provider}" if provider else "") + ".")
        if gateway:
            parts.append(f"Gateway: {gateway}.")
        if warnings:
            parts.append("Gateway needs attention: " + "; ".join(warnings) + (" " + " ".join(hints) if hints else ""))
        if not authenticated:
            parts.append("No inference provider configured — click Re-Auth to run `hermes model` in tmux.")
        message = " ".join(parts) or _scrub(st_err[:200]) or "Run `hermes status` for details."
        return {
            **base,
            "installed": True,
            "binary_path": binary,
            "version": version,
            "authenticated": authenticated,
            "status_label": ("Gateway Outdated" if warnings else "Authenticated") if authenticated else "Setup Provider",
            "subscription": ", ".join(providers[:3]) if providers else provider,
            "message": message,
            "details": {
                "model": model,
                "provider": provider,
                "providers": providers,
                "gateway": gateway or None,
                "gateway_warnings": warnings,
                "user_local": binary.startswith(str(os.path.expanduser("~"))),
            },
        }


class HarnessRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, HarnessAdapter] = {
            adapter.id: adapter
            for adapter in [AntigravityAdapter(), ClaudeCodeAdapter(), CodexAdapter(), OpenCodeAdapter(), HermesAdapter()]
        }

    def get(self, harness_id: str) -> HarnessAdapter | None:
        return self._adapters.get(harness_id)

    async def get_all_statuses(self) -> list[dict[str, Any]]:
        results = await asyncio.gather(*(a.get_status() for a in self._adapters.values()))
        return list(results)


harness_registry = HarnessRegistry()
