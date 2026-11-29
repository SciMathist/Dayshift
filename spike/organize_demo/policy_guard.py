"""PreToolUse hook that keeps a Claude policy session inside its sandbox.

Throwaway demo code (spike). The Claude CLI runs this before every tool call and sends the
call as JSON on stdin. Exit code 2 blocks the call and returns stderr to the agent.

| Tool | Allowed |
|---|---|
| Bash | Only `python3 client.py brief|observe|act SKILL [key=value ...] [--json]` |
| Read | Files inside the workspace (instructions, notes, camera images) |
| Write, Edit | Only `notes.md` in the workspace |
| Any other tool | Blocked |

Environment: DSZ_POLICY_WORKSPACE, the absolute path of the workspace.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

BLOCK = 2
CLIENT = re.compile(r"python3 client\.py (brief|observe|act [a-z_]+( [a-z_]+=[A-Za-z0-9_.\-]+)*)( --json)?")
HINT = "Run exactly: python3 client.py brief | observe | act SKILL key=value ..."


def inside(path: str, root: Path, cwd: Path) -> bool:
    """Return True if `path` (relative paths resolve against `cwd`) is `root` or below it."""
    target = Path(path)
    target = (target if target.is_absolute() else cwd / target).resolve()
    return target.is_relative_to(root.resolve())


def problem(tool: str, args: dict, workspace: Path, cwd: Path) -> str | None:
    """Return why the call is not allowed, or None if it is allowed."""
    if tool == "Bash":
        command = args.get("command", "").strip()
        return None if CLIENT.fullmatch(command) else f"Only the robot client may run. {HINT}. Blocked: {command}"
    if tool == "Read":
        path = args.get("file_path", "")
        return None if inside(path, workspace, cwd) else f"Read only inside your working folder. Blocked: {path}"
    if tool in ("Write", "Edit"):
        path = args.get("file_path", "")
        return None if inside(path, workspace, cwd) and Path(path).name == "notes.md" else \
            f"Write only notes.md in your working folder. Blocked: {path}"
    return f"The policy may not use {tool}."


def main() -> int:
    """Read one hook event from stdin and return the hook exit code."""
    event = json.load(sys.stdin)
    workspace = Path(os.environ["DSZ_POLICY_WORKSPACE"])
    reason = problem(event.get("tool_name", ""), event.get("tool_input", {}), workspace,
                     Path(event.get("cwd") or workspace))
    if reason:
        print(reason, file=sys.stderr)
        return BLOCK
    return 0


if __name__ == "__main__":
    sys.exit(main())
