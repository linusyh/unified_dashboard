from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any


_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_WORKSPACE_PREFIX_RE = re.compile(r"^\[Workspace:[^\]]*\]\s*", re.DOTALL)


def compaction_meta(boundary: dict[str, Any] | None) -> dict[str, Any]:
    """Metadata for a compaction summary, from the `compact_boundary` record written just before it."""
    cm = (boundary or {}).get("compactMetadata") or {}
    meta: dict[str, Any] = {"kind": "compaction", "trigger": str(cm.get("trigger") or "auto")}
    for src, dst in (("preTokens", "pre_tokens"), ("postTokens", "post_tokens")):
        if isinstance(cm.get(src), (int, float)):
            meta[dst] = int(cm[src])
    return meta



def compaction_label(meta: dict[str, Any]) -> str:
    """'Context compaction summary (auto · 479k → 19k tokens)'."""
    parts = [str(meta.get("trigger") or "auto")]
    pre, post = meta.get("pre_tokens"), meta.get("post_tokens")
    if isinstance(pre, int) and isinstance(post, int):
        parts.append(f"{round(pre / 1000)}k → {round(post / 1000)}k tokens")
    return f"Context compaction summary ({' · '.join(parts)})"

def _parse_iso_ts(val: Any, fallback: float) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val:
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return fallback


def _unwrap_agy_user_content(raw: str) -> str:
    text = raw.strip()
    m = _USER_REQ_RE.search(text)
    if m:
        text = m.group(1).strip()
    text = _WORKSPACE_PREFIX_RE.sub("", text).strip()
    return text


def _agy_key(rec: dict[str, Any]) -> dict[str, Any]:
    """Antigravity's step index: steps are only ever appended, so it names a step for good."""
    return {"native_key": f"agy-step:{rec['step_index']}"} if rec.get("step_index") is not None else {}


def _load_antigravity_transcript(session_id: str) -> list[dict[str, Any]]:
    brain = Path.home() / ".gemini" / "antigravity" / "brain" / session_id / ".system_generated" / "logs"
    path = brain / "transcript_full.jsonl"
    if not path.is_file():
        path = brain / "transcript.jsonl"
    if not path.is_file():
        return []

    messages: list[dict[str, Any]] = []
    base_ts = path.stat().st_mtime - 100.0
    pending_tools: list[dict[str, Any]] = []

    for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines()):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue

        rtype = rec.get("type")
        ts = _parse_iso_ts(rec.get("created_at"), base_ts + idx * 0.01)

        if rtype == "USER_INPUT":
            pending_tools = []
            text = _unwrap_agy_user_content(str(rec.get("content") or ""))
            if text:
                messages.append(
                    {
                        "role": "user",
                        "content": text,
                        "reasoning": "",
                        "tool_events": [],
                        "status": "complete",
                        "error": None,
                        "created_at": ts,
                        **_agy_key(rec),
                    }
                )
        elif rtype == "PLANNER_RESPONSE":
            content = str(rec.get("content") or "").strip()
            thinking = str(rec.get("thinking") or "").strip()
            if not content and not thinking:
                continue
            if messages and messages[-1]["role"] == "assistant":
                if content:
                    messages[-1]["content"] = (
                        f"{messages[-1]['content']}\n\n{content}".strip()
                        if messages[-1]["content"]
                        else content
                    )
                if thinking:
                    messages[-1]["reasoning"] = (
                        f"{messages[-1]['reasoning']}\n\n{thinking}".strip()
                        if messages[-1]["reasoning"]
                        else thinking
                    )
                if pending_tools:
                    messages[-1]["tool_events"].extend(pending_tools)
                    pending_tools = []
            else:
                messages.append(
                    {
                        "role": "assistant",
                        "content": content,
                        "reasoning": thinking,
                        "tool_events": list(pending_tools),
                        "status": "complete",
                        "error": None,
                        "created_at": ts,
                        **_agy_key(rec),
                    }
                )
                pending_tools = []
        elif rtype and rtype not in ("USER_INPUT", "PLANNER_RESPONSE"):
            output = str(rec.get("content") or "")[:1200]
            if output:
                tool_item = {
                    "id": f"agy-step-{rec.get('step_index', idx)}",
                    "name": str(rec.get("tool_name") or rtype.replace("_", " ").title()),
                    "summary": output.splitlines()[0][:160],
                    "status": "error" if rec.get("status") == "ERROR" else "done",
                    "output": output,
                }
                if messages and messages[-1]["role"] == "assistant":
                    messages[-1]["tool_events"].append(tool_item)
                else:
                    pending_tools.append(tool_item)

    return messages


def _find_claude_session_file(session_id: str) -> Path | None:
    root = Path.home() / ".claude" / "projects"
    if not root.is_dir():
        return None
    for match in root.rglob(f"{session_id}.jsonl"):
        if match.is_file():
            return match
    return None


def _summarize_input(inp: Any) -> str:
    if isinstance(inp, str):
        return inp[:240]
    if isinstance(inp, dict):
        for k in ("command", "file_path", "path", "pattern", "query", "description"):
            if inp.get(k):
                return f"{k}: {str(inp[k])[:220]}"
        return json.dumps(inp)[:240]
    return str(inp)[:240]


# User-role records the Claude CLI writes itself (background-task notices, local slash
# commands such as /model and their output) — not prompts the user typed to the agent.
_CLAUDE_NON_PROMPT_PREFIXES = (
    "<task-notification>",
    "<command-name>",
    "<command-message>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
)


def _load_claude_transcript(session_id: str) -> list[dict[str, Any]]:
    path = _find_claude_session_file(session_id)
    if not path:
        return []

    messages: list[dict[str, Any]] = []
    tool_lookup: dict[str, dict[str, Any]] = {}
    base_ts = path.stat().st_mtime - 100.0
    boundary: dict[str, Any] | None = None

    for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines()):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue

        # Skip subagent sidechains and CLI-injected meta records (local slash-command caveats etc.)
        if rec.get("isSidechain") or rec.get("isMeta"):
            continue
        rtype = rec.get("type")
        ts = _parse_iso_ts(rec.get("timestamp"), base_ts + idx * 0.01)

        if rtype == "system" and rec.get("subtype") == "compact_boundary":
            boundary = rec
            continue
        if rtype == "user" and rec.get("isCompactSummary"):
            # Claude Code's context-compaction summary: a user record nobody typed.
            content = (rec.get("message") or {}).get("content")
            text = content if isinstance(content, str) else "\n".join(
                str(b.get("text") or "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"
            )
            messages.append(
                {
                    "role": "system",
                    "content": text.strip(),
                    "reasoning": "",
                    "tool_events": [],
                    "status": "complete",
                    "error": None,
                    "created_at": ts,
                    "native_key": rec.get("uuid"),
                    "meta": compaction_meta(boundary),
                }
            )
            boundary = None
            continue

        if rtype == "user":
            msg = rec.get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                clean = content.strip()
                if clean and not clean.startswith(_CLAUDE_NON_PROMPT_PREFIXES):
                    messages.append(
                        {
                            "role": "user",
                            "content": clean,
                            "reasoning": "",
                            "tool_events": [],
                            "status": "complete",
                            "error": None,
                            "created_at": ts,
                            "native_key": rec.get("uuid"),
                        }
                    )
            elif isinstance(content, list):
                text_parts: list[str] = []
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_result":
                        tid = str(blk.get("tool_use_id") or "")
                        raw_out = blk.get("content", "")
                        if isinstance(raw_out, list):
                            out_str = "\n".join(
                                str(x.get("text", "")) for x in raw_out if isinstance(x, dict)
                            )
                        else:
                            out_str = str(raw_out)
                        if tid in tool_lookup:
                            tool_lookup[tid]["status"] = "error" if blk.get("is_error") else "done"
                            tool_lookup[tid]["output"] = out_str[:2000]
                    elif btype == "text" and blk.get("text"):
                        text_parts.append(str(blk["text"]))
                joined = "\n".join(text_parts).strip()
                if joined:
                    messages.append(
                        {
                            "role": "user",
                            "content": joined,
                            "reasoning": "",
                            "tool_events": [],
                            "status": "complete",
                            "error": None,
                            "created_at": ts,
                            "native_key": rec.get("uuid"),
                        }
                    )

        elif rtype == "assistant":
            msg = rec.get("message") or {}
            blocks = msg.get("content") or []
            if not isinstance(blocks, list):
                continue

            text_parts: list[str] = []
            thinking_parts: list[str] = []
            new_tools: list[dict[str, Any]] = []

            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text" and blk.get("text"):
                    text_parts.append(str(blk["text"]))
                elif btype == "thinking" and blk.get("thinking"):
                    thinking_parts.append(str(blk["thinking"]))
                elif btype == "tool_use":
                    tid = str(blk.get("id") or f"tool-{idx}-{len(new_tools)}")
                    tool_item = {
                        "id": tid,
                        "name": str(blk.get("name") or "tool"),
                        "summary": _summarize_input(blk.get("input")),
                        "status": "done",
                        "output": "",
                    }
                    tool_lookup[tid] = tool_item
                    new_tools.append(tool_item)

            text = "\n".join(text_parts).strip()
            thinking = "\n".join(thinking_parts).strip()
            if not text and not thinking and not new_tools:
                continue

            if messages and messages[-1]["role"] == "assistant":
                if text:
                    messages[-1]["content"] = (
                        f"{messages[-1]['content']}\n\n{text}".strip()
                        if messages[-1]["content"]
                        else text
                    )
                if thinking:
                    messages[-1]["reasoning"] = (
                        f"{messages[-1]['reasoning']}\n\n{thinking}".strip()
                        if messages[-1]["reasoning"]
                        else thinking
                    )
                messages[-1]["tool_events"].extend(new_tools)
            else:
                messages.append(
                    {
                        "role": "assistant",
                        "content": text,
                        "reasoning": thinking,
                        "tool_events": new_tools,
                        "status": "complete",
                        "error": None,
                        "created_at": ts,
                        "native_key": rec.get("uuid"),
                    }
                )

    return messages


def _find_codex_session_file(session_id: str) -> Path | None:
    root = Path.home() / ".codex" / "sessions"
    if not root.is_dir():
        return None
    for match in root.rglob(f"*{session_id}*.jsonl"):
        if match.is_file():
            return match
    return None


def _codex_key(payload: dict[str, Any]) -> dict[str, Any]:
    """A rollout item's own id (newer Codex versions write one; older rollouts have none)."""
    return {"native_key": f"codex-item:{payload['id']}"} if payload.get("id") else {}


def _load_codex_transcript(session_id: str) -> list[dict[str, Any]]:
    path = _find_codex_session_file(session_id)
    if not path:
        return []

    messages: list[dict[str, Any]] = []
    tool_lookup: dict[str, dict[str, Any]] = {}
    base_ts = path.stat().st_mtime - 100.0

    for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines()):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue

        rtype = rec.get("type")
        payload = rec.get("payload") or {}
        ts = _parse_iso_ts(rec.get("timestamp"), base_ts + idx * 0.01)

        if rtype == "response_item":
            ptype = payload.get("type")
            if ptype == "message":
                role = payload.get("role")
                if role not in ("user", "assistant"):
                    continue
                parts: list[str] = []
                for item in payload.get("content") or []:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") in ("input_text", "output_text", "text") and item.get("text"):
                        # Codex wraps each image in <image name=… path=…> … </image> text items.
                        if role == "user" and re.fullmatch(r"</?image\b[^>]*>", str(item["text"]).strip()):
                            continue
                        parts.append(str(item["text"]))
                text = "\n".join(parts).strip()
                if not text:
                    continue
                # Skip injected system/developer context blocks that sometimes appear as user items
                if role == "user" and (
                    text.startswith("<environment_context>")
                    or text.startswith("<INSTRUCTIONS>")
                    or text.startswith("# AGENTS.md instructions")
                ):
                    continue

                if role == "assistant" and messages and messages[-1]["role"] == "assistant":
                    messages[-1]["content"] = (
                        f"{messages[-1]['content']}\n\n{text}".strip()
                        if messages[-1]["content"]
                        else text
                    )
                else:
                    messages.append(
                        {
                            "role": role,
                            "content": text,
                            "reasoning": "",
                            "tool_events": [],
                            "status": "complete",
                            "error": None,
                            "created_at": ts,
                            **_codex_key(payload),
                        }
                    )
            elif ptype in ("custom_tool_call", "function_call"):
                cid = str(payload.get("call_id") or payload.get("id") or f"codex-tool-{idx}")
                tool_item = {
                    "id": cid,
                    "name": str(payload.get("name") or "tool"),
                    "summary": _summarize_input(payload.get("input") or payload.get("arguments") or ""),
                    "status": "done",
                    "output": "",
                }
                tool_lookup[cid] = tool_item
                if not messages or messages[-1]["role"] != "assistant":
                    messages.append(
                        {
                            "role": "assistant",
                            "content": "",
                            "reasoning": "",
                            "tool_events": [tool_item],
                            "status": "complete",
                            "error": None,
                            "created_at": ts,
                            **_codex_key(payload),
                        }
                    )
                else:
                    messages[-1]["tool_events"].append(tool_item)
            elif ptype in ("custom_tool_call_output", "function_call_output"):
                cid = str(payload.get("call_id") or "")
                raw_out = payload.get("output")
                if isinstance(raw_out, list):
                    out_str = "\n".join(
                        str(x.get("text", "")) for x in raw_out if isinstance(x, dict)
                    )
                else:
                    out_str = str(raw_out or "")
                if cid in tool_lookup:
                    tool_lookup[cid]["output"] = out_str[:2000]

    return messages


def _load_opencode_transcript(session_id: str) -> list[dict[str, Any]]:
    binary = shutil.which("opencode")
    if not binary:
        return []
    try:
        res = subprocess.run(
            [binary, "export", session_id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            timeout=5.0,
        )
        if res.returncode != 0 or not res.stdout:
            return []
        data = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except Exception:
        return []

    raw_msgs = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(raw_msgs, list):
        return []

    messages: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_msgs):
        if not isinstance(entry, dict):
            continue
        info = entry.get("info") if isinstance(entry.get("info"), dict) else entry
        role = info.get("role")
        if role not in ("user", "assistant"):
            continue
        ts_raw = (info.get("time") or {}).get("created") if isinstance(info.get("time"), dict) else info.get("created_at")
        ts = float(ts_raw) / 1000.0 if isinstance(ts_raw, (int, float)) and ts_raw > 1e12 else _parse_iso_ts(ts_raw, idx)

        parts = entry.get("parts") or []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tools: list[dict[str, Any]] = []
        for p_idx, p in enumerate(parts):
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype == "text" and p.get("text"):
                text_parts.append(str(p["text"]))
            elif ptype == "reasoning" and p.get("text"):
                reasoning_parts.append(str(p["text"]))
            elif ptype == "tool":
                state = p.get("state") if isinstance(p.get("state"), dict) else {}
                st = str(state.get("status") or "done")
                tools.append(
                    {
                        "id": str(p.get("callID") or p.get("id") or f"oc-{idx}-{p_idx}"),
                        "name": str(p.get("tool") or "tool"),
                        "summary": _summarize_input(state.get("input") or state.get("title") or ""),
                        "status": "error" if st == "error" else "done",
                        "output": str(state.get("output") or state.get("error") or "")[:2000],
                    }
                )

        text = "\n\n".join(text_parts).strip()
        reasoning = "\n".join(reasoning_parts).strip()
        if not text and not reasoning and not tools:
            continue
        messages.append(
            {
                "role": role,
                "content": text,
                "reasoning": reasoning,
                "tool_events": tools,
                "status": "complete",
                "error": None,
                "created_at": ts,
            }
        )
    return messages


def load_native_transcript(harness_id: str, provider_session_id: str | None) -> list[dict[str, Any]]:
    if not provider_session_id:
        return []
    if harness_id == "antigravity":
        return _load_antigravity_transcript(provider_session_id)
    if harness_id == "claude":
        return _load_claude_transcript(provider_session_id)
    if harness_id == "codex":
        return _load_codex_transcript(provider_session_id)
    if harness_id == "opencode":
        return _load_opencode_transcript(provider_session_id)
    if harness_id == "hermes":
        from app.engines.hermes import load_history

        return load_history(provider_session_id)
    return []
