"""Hermes-native GSD delegation and guard bridge.

The GSD hook scripts use the Claude hook JSON envelope. Hermes exposes a
Python hook bus with different tool names and lifecycle events. This plugin
keeps the proven GSD scanners/guards as the policy implementation and only
adapts the transport. It also provides named GSD dispatch through full Hermes
child sessions:

* ``gsd_delegate_task`` resolves installed role prompts fail-closed, preserves
  per-agent model selection, supports recursive dispatch, and bounds concurrent
  child processes without limiting total tasks.
* ``pre_tool_call`` runs hard-blocking guards. Advisory-only pre hooks are not
  promoted to blocks because that would change their semantics.
* ``transform_tool_result`` runs the read-injection scanner before a result is
  added to model context, appending advisories or replacing blocked content.

Optional legacy hook scripts still fail open when Node or a script is missing,
matching existing GSD hook behavior. Named delegation does not: missing roles or
Hermes launchers are errors.
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
import importlib
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

_GSD_ROLE_RE = re.compile(r"^gsd-[a-z0-9-]+$")
_GSD_DEPTH_ENV = "GSD_DELEGATION_DEPTH"
_DEFAULT_MAX_CONCURRENT_CHILDREN = 3
_DEFAULT_MAX_SPAWN_DEPTH = 1
_DEFAULT_CHILD_TIMEOUT_SECONDS = 7200

_GSD_DELEGATE_SCHEMA = {
    "name": "gsd_delegate_task",
    "description": (
        "Run one or any total number of named GSD agents with full Hermes tools. "
        "The tool loads each installed role prompt, applies its optional model tier, "
        "bounds concurrent child processes, waits for all results, and never truncates tasks."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "role": {"type": "string", "description": "Installed gsd-* role name for a single task."},
            "goal": {"type": "string", "description": "Complete goal/prompt for a single task."},
            "context": {"type": "string", "description": "Additional context for a single task."},
            "model": {
                "type": "string",
                "description": "Resolved Hermes model ID. Omit or pass inherit to use the active model.",
            },
            "isolation": {
                "type": "string",
                "enum": ["none", "worktree"],
                "description": "Optional Hermes child workspace isolation.",
            },
            "tasks": {
                "type": "array",
                "description": (
                    "Independent GSD tasks. The list has no total-count limit; runtime concurrency "
                    "only controls how many execute at once."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {"type": "string"},
                        "goal": {"type": "string"},
                        "context": {"type": "string"},
                        "model": {"type": "string"},
                        "isolation": {"type": "string", "enum": ["none", "worktree"]},
                    },
                    "required": ["role", "goal"],
                },
            },
        },
    },
}

_HERMES_CHILD_ADAPTER = """<hermes_skill_adapter>
This is a named GSD role running on Hermes Agent.
Translate every nested Agent(...) or Task(...) call to gsd_delegate_task.
Pass subagent_type as role, prompt as goal, and any explicit resolved model as model.
Omit model only when the source value is inherit. The tool is blocking and returns
all child results. It bounds concurrency but never truncates the total task list.
Nested roles receive this same adapter contract and may dispatch further GSD roles.
Translate AskUserQuestion(...) to clarify when that tool is available.
</hermes_skill_adapter>"""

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


def _config_roots() -> list[Path]:
    roots = [Path.cwd() / ".hermes"]
    try:
        roots.append(Path(__file__).resolve().parents[2])
    except IndexError:
        pass
    roots.append(_hermes_home())
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _role_prompt(role: str) -> str:
    if not _GSD_ROLE_RE.fullmatch(role):
        raise ValueError(f"Invalid GSD role name: {role!r}")
    for root in _config_roots():
        candidate = root / "agents" / f"{role}.md"
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise FileNotFoundError(f"Installed GSD role prompt not found: {role}.md")


def _delegation_config() -> dict[str, Any]:
    try:
        config_module = importlib.import_module("hermes_cli.config")
        loader = getattr(config_module, "load_config_readonly", None) or config_module.load_config
        config = loader() or {}
        delegation = config.get("delegation") or {}
        return delegation if isinstance(delegation, dict) else {}
    except (AttributeError, ImportError, TypeError):
        return {}


def _max_concurrent_children() -> int:
    raw = _delegation_config().get("max_concurrent_children")
    if raw is not None:
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            pass
    return _DEFAULT_MAX_CONCURRENT_CHILDREN


def _configured_max_spawn_depth() -> int | None:
    raw = _delegation_config().get("max_spawn_depth")
    if raw is None:
        return None
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_SPAWN_DEPTH


def _current_gsd_depth() -> int:
    try:
        return max(0, int(os.environ.get(_GSD_DEPTH_ENV, "0")))
    except (TypeError, ValueError):
        return 0


def _enforce_spawn_depth() -> None:
    limit = _configured_max_spawn_depth()
    depth = _current_gsd_depth()
    if limit is not None and depth >= limit:
        raise RuntimeError(
            f"GSD delegation depth {depth} reached configured Hermes max_spawn_depth={limit}."
        )


def _normalise_gsd_task(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Each GSD delegation task must be an object.")
    role = str(raw.get("role") or raw.get("subagent_type") or "").strip()
    goal = str(raw.get("goal") or raw.get("prompt") or "").strip()
    if not goal:
        raise ValueError(f"GSD role {role or '<missing>'} requires a non-empty goal.")
    role_prompt = _role_prompt(role)
    context = str(raw.get("context") or "").strip()
    prompt_parts = [
        _HERMES_CHILD_ADAPTER,
        f"<named_gsd_role name={json.dumps(role)}>",
        role_prompt,
        "</named_gsd_role>",
        "<assigned_goal>",
        goal,
        "</assigned_goal>",
    ]
    if context:
        prompt_parts.extend(["<additional_context>", context, "</additional_context>"])
    task: dict[str, Any] = {
        "role": role,
        "goal": goal,
        "prompt": "\n\n".join(prompt_parts),
        "isolation": str(raw.get("isolation") or "none").strip().lower(),
    }
    model = str(raw.get("model") or "").strip()
    if model and model.lower() != "inherit":
        task["model"] = model
    if task["isolation"] not in {"none", "worktree"}:
        raise ValueError(f"Unsupported Hermes GSD isolation: {task['isolation']!r}")
    return task


def _hermes_executable() -> str:
    candidates = [
        shutil.which("hermes"),
        str(Path.home() / ".local" / "bin" / "hermes"),
        str(Path(sys.executable).with_name("hermes")),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise FileNotFoundError(
        "Hermes CLI executable not found in PATH, ~/.local/bin, or the active Python environment."
    )


def _execute_gsd_child(task: dict[str, Any]) -> dict[str, Any]:
    command = [_hermes_executable(), "chat", "--quiet", "--source", "tool"]
    model = task.get("model")
    if model:
        command.extend(["--model", str(model)])
    if task.get("isolation") == "worktree":
        command.append("--worktree")
    command.extend(["--query", str(task["prompt"])])
    try:
        completed = subprocess.run(
            command,
            text=True,
            capture_output=True,
            cwd=os.getcwd(),
            timeout=_DEFAULT_CHILD_TIMEOUT_SECONDS,
            check=False,
            env={
                **os.environ,
                "GSD_RUNTIME": "hermes",
                _GSD_DEPTH_ENV: str(_current_gsd_depth() + 1),
            },
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "role": task["role"],
            "model": model or "inherit",
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }
    if completed.returncode != 0:
        return {
            "role": task["role"],
            "model": model or "inherit",
            "status": "error",
            "exit_code": completed.returncode,
            "error": (completed.stderr or completed.stdout).strip()[:8000],
        }
    return {
        "role": task["role"],
        "model": model or "inherit",
        "status": "completed",
        "output": completed.stdout.strip(),
    }


def _handle_gsd_delegate(args: dict[str, Any], **_: Any) -> str:
    raw_tasks = args.get("tasks")
    if raw_tasks is None:
        raw_tasks = [args]
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ValueError("gsd_delegate_task requires a single role/goal or a non-empty tasks list.")
    _enforce_spawn_depth()
    tasks = [_normalise_gsd_task(raw) for raw in raw_tasks]
    workers = min(len(tasks), _max_concurrent_children())
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(_execute_gsd_child, tasks))
    return json.dumps({"results": results}, ensure_ascii=False)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _pre_tool_call)
    ctx.register_hook("transform_tool_result", _transform_tool_result)
    ctx.register_tool(
        name="gsd_delegate_task",
        toolset="delegation",
        schema=_GSD_DELEGATE_SCHEMA,
        handler=_handle_gsd_delegate,
        description=_GSD_DELEGATE_SCHEMA["description"],
        emoji="🔀",
    )
