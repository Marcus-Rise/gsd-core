"""Hermes-native bridge for GSD guard hooks.

The GSD hook scripts use the Claude hook JSON envelope. Hermes exposes a
Python hook bus with different tool names and lifecycle events. This plugin
keeps the proven GSD scanners/guards as the policy implementation and only
adapts the transport:

* ``pre_tool_call`` runs hard-blocking guards. Advisory-only pre hooks are not
  promoted to blocks because that would change their semantics.
* ``transform_tool_result`` runs the read-injection scanner before a result is
  added to model context, appending advisories or replacing blocked content.

The plugin intentionally fails open when Node or an optional hook script is
missing, matching the existing GSD hook behavior.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

_TOOL_NAME_MAP = {
    "terminal": "Bash",
    "patch": "Edit",
    "write_file": "Write",
    "read_file": "Read",
    "browser_navigate": "WebFetch",
    "web_extract": "WebFetch",
    "web_search": "WebSearch",
}

_PRE_TOOL_HOOKS = {
    "terminal": ("gsd-workflow-guard.js", "gsd-validate-commit.sh"),
    "patch": ("gsd-workflow-guard.js", "gsd-worktree-path-guard.js"),
    "write_file": ("gsd-workflow-guard.js", "gsd-worktree-path-guard.js"),
}

_RESULT_SCAN_TOOLS = {
    "read_file",
    "browser_navigate",
    "web_extract",
    "web_search",
}


def _hermes_home() -> Path:
    configured = os.environ.get("HERMES_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".hermes"


def _hook_script(script_name: str) -> Path | None:
    # A local install lives under <project>/.hermes/plugins/gsd-core while a
    # global install lives under ~/.hermes/plugins/gsd-core. Resolve the sibling
    # hooks directory from the loaded plugin first so both scopes work without
    # requiring HERMES_HOME to be exported by the caller.
    try:
        installed_home = Path(__file__).resolve().parents[2]
    except IndexError:
        installed_home = None
    roots = [root for root in (installed_home, _hermes_home()) if root is not None]
    for root in roots:
        candidate = root / "hooks" / script_name
        if candidate.is_file():
            return candidate
    return None


def _normalise_arguments(tool_name: str, arguments: Any) -> dict[str, Any]:
    mapped = dict(arguments) if isinstance(arguments, dict) else {}
    if tool_name in {"patch", "write_file", "read_file"}:
        path_value = mapped.get("path")
        if path_value and not mapped.get("file_path"):
            mapped["file_path"] = path_value
    return mapped


def _legacy_payload(
    *,
    event_name: str,
    tool_name: str,
    arguments: Any,
    result: Any = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "hook_event_name": event_name,
        "tool_name": _TOOL_NAME_MAP.get(tool_name, tool_name),
        "tool_input": _normalise_arguments(tool_name, arguments),
        "cwd": os.getcwd(),
    }
    if result is not None:
        payload["tool_response"] = result
    if session_id:
        payload["session_id"] = session_id
    return payload


def _parse_hook_output(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    # Hooks normally emit one JSON object. Reverse-line parsing tolerates a
    # diagnostic line without accepting arbitrary non-JSON output.
    for candidate in [text, *reversed(text.splitlines())]:
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return None


def _run_hook(script_name: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    script = _hook_script(script_name)
    if script is None:
        return None

    if script.suffix == ".js":
        executable = os.environ.get("NODE_BINARY") or shutil.which("node")
        if not executable:
            return None
        command = [executable, str(script)]
    elif script.suffix == ".sh":
        executable = shutil.which("bash")
        if not executable:
            return None
        command = [executable, str(script)]
    else:
        return None

    try:
        serialized_payload = json.dumps(payload)
    except (TypeError, ValueError, RecursionError):
        return None

    try:
        completed = subprocess.run(
            command,
            input=serialized_payload,
            text=True,
            capture_output=True,
            cwd=os.getcwd(),
            timeout=6,
            check=False,
            env={**os.environ, "GSD_RUNTIME": "hermes"},
        )
    except (OSError, subprocess.SubprocessError):
        return None

    # Exit 2 is the existing GSD hard-block convention. Never turn it into an
    # allow just because a guard emitted a plain stderr diagnostic instead of
    # the normal JSON envelope.
    if completed.returncode not in {0, 2}:
        return None
    output = _parse_hook_output(completed.stdout)
    if completed.returncode == 2:
        if output and output.get("decision") == "block":
            return output
        reason = completed.stderr.strip() or completed.stdout.strip()
        return {
            "decision": "block",
            "reason": reason[:2000] or "Blocked by a GSD guard hook.",
        }
    return output


def _block_response(output: dict[str, Any] | None) -> dict[str, str] | None:
    if not output or output.get("decision") != "block":
        return None
    reason = str(output.get("reason") or "Blocked by a GSD guard hook.")
    return {"action": "block", "message": reason, "reason": reason}


def _pre_tool_call(
    tool_name: str,
    args: Any = None,
    session_id: str | None = None,
    arguments: Any = None,
    **_: Any,
) -> dict[str, str] | None:
    scripts = _PRE_TOOL_HOOKS.get(tool_name, ())
    if not scripts:
        return None
    payload = _legacy_payload(
        event_name="PreToolUse",
        tool_name=tool_name,
        arguments=args if args is not None else arguments,
        session_id=session_id,
    )
    for script_name in scripts:
        blocked = _block_response(_run_hook(script_name, payload))
        if blocked:
            return blocked
    return None


def _stringify_result(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(result)


def _transform_tool_result(
    tool_name: str,
    args: Any = None,
    result: Any = None,
    task_id: str | None = None,
    arguments: Any = None,
    **_: Any,
) -> str | None:
    if tool_name not in _RESULT_SCAN_TOOLS:
        return None

    original = _stringify_result(result)
    payload = _legacy_payload(
        event_name="PostToolUse",
        tool_name=tool_name,
        arguments=args if args is not None else arguments,
        result=result,
        session_id=task_id,
    )
    output = _run_hook("gsd-read-injection-scanner.js", payload)
    if not output:
        return None

    hook_output = output.get("hookSpecificOutput")
    advisory = hook_output.get("additionalContext") if isinstance(hook_output, dict) else None
    if output.get("decision") == "block":
        reason = str(output.get("reason") or advisory or "Blocked by the GSD injection scanner.")
        return f"GSD HOOK BLOCKED UNTRUSTED TOOL RESULT BEFORE MODEL CONTEXT: {reason}"
    if advisory:
        return f"{original}\n\n[GSD HOOK ADVISORY]\n{advisory}"
    return None


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _pre_tool_call)
    ctx.register_hook("transform_tool_result", _transform_tool_result)
