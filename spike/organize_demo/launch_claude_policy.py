"""Run a separate, sandboxed Claude session as the robot's policy for one Pantry Reset episode.

Throwaway demo code (spike). Run from this folder with the spike venv:

    ../.venv/bin/python launch_claude_policy.py [--robot panda|gr1] [--seed 0] [--video] [--model MODEL]
        [--effort low|medium|high] [--budget-usd 20]

Steps:
1. Make an empty workspace outside the repository with only POLICY.md, client.py and view/.
2. Start server.py; its camera images go to the workspace's view/ folder.
3. Run `claude -p` in the workspace: restricted mode, no MCP servers, tools Bash, Read and
   Write only, and policy_guard.py on every tool call. The session cannot read this repository,
   so it cannot see the scenario's hidden events.
4. When the session ends, close the episode. The server prints the evaluator's checks and
   writes the run log; the session's own result goes to out/claude_policy_<seed>.json.

The session spends real money on the Claude API. --budget-usd caps it.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE / "out"
PROMPT = ("You are the robot's policy. Follow the instructions in your system prompt. Start with "
          "`python3 client.py brief`, then act until an observation says DONE.")


def find_claude_bin() -> str:
    """Return the Claude CLI: $CLAUDE_BIN, `claude` on PATH, or the VS Code extension's binary.

    Raises:
        FileNotFoundError: if no CLI is found.
    """
    found = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if found:
        return found
    bins = sorted(Path.home().glob(".vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude"))
    if bins:
        return str(bins[-1])
    raise FileNotFoundError("Claude CLI not found; set CLAUDE_BIN")


def make_workspace() -> Path:
    """Create the policy's workspace and return its path."""
    ws = Path(tempfile.mkdtemp(prefix="dsz-policy-"))
    for name in ("POLICY.md", "client.py"):
        shutil.copyfile(HERE / name, ws / name)
    (ws / "view").mkdir()
    return ws


def start_server(args: argparse.Namespace, ws: Path, log: Path, out: Path) -> subprocess.Popen:
    """Start the policy server with its output in `log`, and wait until it is ready.

    Raises:
        RuntimeError: if the server exits before it is ready.
    """
    cmd = [sys.executable, "server.py", "--seed", str(args.seed), "--robot", args.robot, "--port", str(args.port),
           "--images", str(ws / "view"), "--agent", "claude", "--out", str(out)] + (["--video"] if args.video else [])
    proc = subprocess.Popen(cmd, cwd=HERE, stdout=log.open("w"), stderr=subprocess.STDOUT)
    while "READY" not in log.read_text():
        if proc.poll() is not None:
            raise RuntimeError(f"the server stopped before it was ready; see {log}")
        time.sleep(1)
    return proc


def claude_command(args: argparse.Namespace, ws: Path) -> list[str]:
    """Return the sandboxed `claude -p` command."""
    hook = f'"{Path(sys.executable).as_posix()}" "{(HERE / "policy_guard.py").as_posix()}"'
    settings = json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command",
                                                                                "command": hook}]}]}})
    cmd = [find_claude_bin(), "-p", PROMPT, "--output-format", "stream-json", "--verbose",
           "--restricted", "--strict-mcp-config", "--settings", settings,
           "--append-system-prompt-file", str(ws / "POLICY.md"),
           "--tools", "Bash,Read,Write", "--allowedTools", "Bash(python3 client.py:*)", "Read", "Write"]
    if args.model:
        cmd += ["--model", args.model]
    if args.effort:
        cmd += ["--effort", args.effort]
    if args.budget_usd:
        cmd += ["--max-budget-usd", str(args.budget_usd)]
    return cmd


def run_session(cmd: list[str], ws: Path, env: dict, live: Path, timeout: int) -> dict:
    """Run the Claude session, write a readable live transcript, and return its final result event."""
    result: dict = {}
    deadline = time.time() + timeout
    with live.open("w") as out:
        proc = subprocess.Popen(cmd, cwd=ws, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            event = _parse(line)
            if event.get("type") == "result":
                result = event
            for text in _readable(event, line):
                out.write(text + "\n")
                out.flush()
            if time.time() > deadline:
                proc.kill()
                out.write("[launcher] timeout: session stopped\n")
                break
        proc.wait()
    return result


def _parse(line: str) -> dict:
    """Return one stream-json event, or {} for a line that is not JSON."""
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return {}


def _readable(event: dict, line: str) -> list[str]:
    """Return short transcript lines for one event: Claude's text, its commands, and tool results."""
    if not event:
        return [f"[cli] {line.rstrip()}"] if line.strip() else []
    kind, out = event.get("type"), []
    for block in (event.get("message") or {}).get("content") or []:
        if not isinstance(block, dict):
            continue
        if kind == "assistant" and block.get("type") == "text" and block.get("text", "").strip():
            out.append(f"CLAUDE: {block['text'].strip()}")
        elif kind == "assistant" and block.get("type") == "tool_use":
            arg = block.get("input", {})
            out.append(f"  > {block.get('name')}: {arg.get('command') or arg.get('file_path') or json.dumps(arg)[:200]}")
        elif kind == "user" and block.get("type") == "tool_result":
            content = block.get("content")
            text = content if isinstance(content, str) else " ".join(
                c.get("text", "[image]") if isinstance(c, dict) else str(c) for c in content or [])
            first = " | ".join(text.strip().splitlines()[:2])
            out.append(f"    {'BLOCKED ' if block.get('is_error') else ''}{first[:220]}")
    if kind == "result":
        out.append(f"[session end] {event.get('subtype')}  turns {event.get('num_turns')}  "
                   f"cost ${event.get('total_cost_usd', 0):.2f}")
    return out


def close_episode(port: int) -> None:
    """Ask the server to finish the episode."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/close", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=600).read()


def main() -> None:
    """Run one episode with a Claude session as the policy."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--robot", default="panda", choices=("panda", "gr1"))
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--video", action="store_true")
    ap.add_argument("--model", default=None, help="CLI --model (default: the CLI's default)")
    ap.add_argument("--effort", default=None, choices=("low", "medium", "high", "xhigh", "max"),
                    help="CLI --effort (default: the CLI's default)")
    ap.add_argument("--budget-usd", type=float, default=20.0)
    ap.add_argument("--timeout", type=int, default=4 * 3600, help="seconds for the whole session")
    args = ap.parse_args()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    out = OUT / "runs" / f"{stamp}_{args.robot}_{args.model or 'default'}_{args.effort or 'default'}_seed{args.seed}"
    out.mkdir(parents=True)  # one folder per run: a new run never overwrites an old one
    ws = make_workspace()
    print(f"run folder: {out}\nworkspace:  {ws}", flush=True)
    server_log = out / "server.log"
    server = start_server(args, ws, server_log, out)
    env = {**os.environ, "DSZ_POLICY_WORKSPACE": str(ws), "DSZ_SERVER": f"http://127.0.0.1:{args.port}"}
    tag = f"{args.robot}_claude_seed{args.seed}"
    result_path = out / "session.json"
    live = out / "transcript.log"
    print(f"live transcript: {live}\nlive robot log:  {server_log}" +
          (f"\nlive view:       {out / f'live_{tag}.png'}" if args.video else ""), flush=True)
    try:
        result = run_session(claude_command(args, ws), ws, env, live, args.timeout)
        result_path.write_text(json.dumps(result, indent=1))
        print(f"session result: {result_path}", flush=True)
    finally:
        close_episode(args.port)
        server.wait(timeout=600)
        lines = server_log.read_text().splitlines()
        print("\n".join(line for line in lines if line.startswith(("RESULT", "  PASS", "  FAIL", "log:"))), flush=True)
        notes = ws / "notes.md"
        if notes.exists():
            shutil.copyfile(notes, out / "notes.md")


if __name__ == "__main__":
    main()
