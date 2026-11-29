"""History sync of forked threads: copied ancestor turns + the fork session's own turns."""

from __future__ import annotations

from app.routers.chat import _with_fork_prefix


def _msg(role: str, content: str, ts: float) -> dict:
    return {"role": role, "content": content, "created_at": ts, "status": "complete"}


FORK = {
    "forked_from_thread_id": "parent",
    "created_at": 1000.0,
    "messages": [
        _msg("user", "old question", 10.0),
        _msg("assistant", "old answer", 11.0),
        _msg("user", "what next?", 1001.0),  # first post-fork turn, as typed in the dashboard
        _msg("assistant", "", 1001.1),
    ],
}

PREAMBLE = (
    '<pasted_content id="x">\n<forked_conversation_history>\n### Turn #1 (user)\nold question\n'
    "</forked_conversation_history>\n\nwhat next?\n</pasted_content>"
)


def test_fork_history_keeps_copied_prefix_and_appends_session_turns() -> None:
    native = [
        _msg("user", PREAMBLE, 1002.0),
        _msg("assistant", "this", 1003.0),
        _msg("user", "typed in the terminal", 1004.0),
        _msg("assistant", "that", 1005.0),
    ]
    merged = _with_fork_prefix(FORK, native)
    assert [m["content"] for m in merged] == [
        "old question",
        "old answer",
        "what next?",  # the preamble is shown as the message the user typed
        "this",
        "typed in the terminal",
        "that",
    ]
    assert native[0]["content"] == PREAMBLE  # input not mutated


def test_fork_preamble_stripped_when_typed_message_is_unknown() -> None:
    thread = {**FORK, "messages": FORK["messages"][:2]}
    merged = _with_fork_prefix(thread, [_msg("user", PREAMBLE, 1002.0)])
    assert merged[-1]["content"] == "what next?"


def test_session_turns_stay_after_prefix_when_timestamps_are_missing() -> None:
    merged = _with_fork_prefix(FORK, [_msg("user", "hi", 0), _msg("assistant", "yo", 0)])
    ts = [m["created_at"] for m in merged]
    assert ts == sorted(ts) and ts[2] > 11.0


def test_non_fork_thread_is_untouched() -> None:
    native = [_msg("user", "a", 1.0)]
    assert _with_fork_prefix({"messages": [], "created_at": 5.0}, native) is native
