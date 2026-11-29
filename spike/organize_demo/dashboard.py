"""Local dashboard for Pantry Reset runs: run list, trace pages, and a chat with an analyst agent.

Throwaway demo code (spike). Run with the spike venv, then open the printed address:

    ../.venv/bin/python dashboard.py [--port 8770] [--runs out/runs] [--host 0.0.0.0 --token SECRET]

| Page | Shows |
|---|---|
| `/` | Every run: agent, robot, seed, score, cost, links |
| `/run/<id>?compare=<id>` | The run's trace page (`trace_view`), compared with a reference run, with a chat panel |
| `POST /ask` | Sends a question to a headless Claude session whose only tools are the trace tools (`trace_mcp`) |

The analyst runs through your Claude CLI login, in an empty folder, with no file or shell
tools and only the read-only trace MCP server. Follow-up questions resume the same session.
Listens on 127.0.0.1 by default. For other devices use `--host 0.0.0.0`, which requires `--token`:
open `http://<this-machine>:8770/?token=SECRET` once; a cookie keeps you signed in. Anyone with
the token can read the traces and spend your Claude credit through the chat, so share it with
care and use it on a trusted network. Evaluator side: never expose it to a policy.
"""

from __future__ import annotations

import argparse
import hmac
import html
import json
import socket
import subprocess
import sys
import tempfile
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from launch_claude_policy import find_claude_bin
from trace_mcp import RUNS, Runs, list_runs
from trace_view import page_html

HERE = Path(__file__).parent
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
ASK_TIMEOUT = 600


class Analyst:
    """Ask a headless Claude session about the runs, with only the trace MCP tools."""

    def __init__(self, runs_root: Path) -> None:
        """Prepare the MCP config and an empty working folder."""
        self.claude = find_claude_bin()
        self.workdir = Path(tempfile.mkdtemp(prefix="dsz-analyst-"))
        self.mcp = json.dumps({"mcpServers": {"dsz-trace": {
            "command": sys.executable, "args": [str(HERE / "trace_mcp.py"), "--runs", str(runs_root.resolve())]}}})
        self.sessions: set[str] = set()

    def ask(self, question: str, session: str, model: str, run: str, compare: str | None) -> dict:
        """Return the answer, cost and turns for one question; follow-ups in a session keep its context."""
        context = (f"The user is looking at the trace page of run '{run}'"
                   + (f", compared with run '{compare}'" if compare else "") + ". Questions refer to that run "
                   "unless they say otherwise. Use the dsz-trace tools; answer briefly and cite days, times, "
                   "items and checks. Say when a point rests on the rule-based failure labels.")
        cmd = [self.claude, "-p", question, "--model", MODELS.get(model, model), "--output-format", "json",
               "--mcp-config", self.mcp, "--strict-mcp-config", "--tools", "", "--allowedTools", "mcp__dsz-trace",
               "--append-system-prompt", context]
        cmd += ["--resume", session] if session in self.sessions else ["--session-id", session]
        proc = subprocess.run(cmd, cwd=self.workdir, capture_output=True, text=True, timeout=ASK_TIMEOUT)
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return {"answer": f"(the analyst failed: {(proc.stderr or proc.stdout)[-800:]})", "cost": 0, "turns": 0}
        self.sessions.add(session)
        return {"answer": out.get("result") or f"(no answer: {out.get('subtype')})",
                "cost": round(out.get("total_cost_usd") or 0, 4), "turns": out.get("num_turns")}


def index_page(runs: Runs) -> str:
    """Return the run list page."""
    rows = []
    for r in list_runs(runs)["runs"]:
        link = f"/run/{urllib.parse.quote(r['run'])}"
        trace = f'<a href="{link}">trace + chat</a>' if r["has_trace"] else '<span class="mute">no trace</span>'
        score = "—" if r["score"] is None else f"{r['score']:.2f}"
        cost = f"${r['cost_usd']}" if r["cost_usd"] else "—"
        rows.append(f"<tr><td>{html.escape(r['run'])}</td><td>{html.escape(str(r['agent']))}</td><td>{r['robot']}</td>"
                    f"<td>{r['seed']}</td><td class='{'ok' if r['passed'] else 'bad'}'>{score}</td><td>{cost}</td>"
                    f"<td>{trace}</td></tr>")
    return INDEX.replace("<!--ROWS-->", "\n".join(rows))


def run_page(runs: Runs, run: str, compare: str | None) -> str:
    """Return a run's trace page with the chat panel added."""
    rid = runs.resolve(run)
    log = runs.log(rid)
    ref_id = runs.resolve(compare) if compare else _default_reference(runs, log, rid)
    page = page_html(log, runs.log(ref_id) if ref_id else None)
    chat = CHAT.replace("__RUN__", json.dumps(rid)).replace("__REF__", json.dumps(ref_id))
    return page.replace("</body>", chat + "</body>")


def _default_reference(runs: Runs, log: dict, rid: str) -> str | None:
    """Return a traced reference run on the same seed and robot, from the same scenario version if possible.

    Same version means the same set of checks; then the same door rule; then the newest run.
    """
    old = "old door rule" in str(log.get("agent"))
    checks = [c["name"] for c in log["checks"]]
    refs = [i for i in runs.ids() if "reference" in i and i != rid and runs.log(i).get("trace")
            and runs.log(i).get("seed") == log.get("seed") and runs.log(i).get("robot") == log.get("robot")]
    refs.sort(key=lambda i: ([c["name"] for c in runs.log(i)["checks"]] != checks, ("olddoorrule" in i) != old,
                             [-ord(ch) for ch in i]))
    return refs[0] if refs else None


def make_handler(runs: Runs, analyst: Analyst, token: str | None = None) -> type[BaseHTTPRequestHandler]:
    """Return the request handler for the dashboard; with a `token`, every request must carry it."""

    class Handler(BaseHTTPRequestHandler):
        """Serve the pages and the chat endpoint."""

        def _authorized(self, query: dict) -> bool:
            """Return True if no token is required, or the request has it in the query or the cookie."""
            if token is None:
                return True
            cookie = dict(c.strip().split("=", 1) for c in self.headers.get("Cookie", "").split(";") if "=" in c)
            given = (query.get("token") or [cookie.get("dsz_token", "")])[0]
            return hmac.compare_digest(given.encode(), token.encode())

        def do_GET(self) -> None:  # noqa: N802  (http.server naming)
            """Serve the run list and the run pages."""
            url = urllib.parse.urlparse(self.path)
            if not self._authorized(urllib.parse.parse_qs(url.query)):
                self._send("401: open this page with ?token=... once", 401, "text/plain")
                return
            try:
                if url.path == "/":
                    self._send(index_page(runs))
                elif url.path.startswith("/run/"):
                    compare = urllib.parse.parse_qs(url.query).get("compare", [None])[0]
                    self._send(run_page(runs, urllib.parse.unquote(url.path[5:]), compare))
                else:
                    self._send("not found", 404, "text/plain")
            except ValueError as e:
                self._send(str(e), 404, "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            """Answer one chat question."""
            if not self._authorized({}):
                self._send("401: not signed in", 401, "text/plain")
                return
            if self.path != "/ask":
                self._send("not found", 404, "text/plain")
                return
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            reply = analyst.ask(str(body.get("question", ""))[:4000], str(body.get("session") or uuid.uuid4()),
                                str(body.get("model", "haiku")), str(body.get("run")), body.get("compare"))
            self._send(json.dumps(reply), 200, "application/json")

        def _send(self, text: str, status: int = 200, kind: str = "text/html") -> None:
            """Send a response."""
            raw = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if token is not None:
                self.send_header("Set-Cookie", f"dsz_token={token}; Path=/; HttpOnly; SameSite=Strict")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            """Keep the console quiet."""

    return Handler


def main() -> None:
    """Serve the dashboard until interrupted."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--runs", type=Path, default=RUNS)
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to reach it from other devices (needs --token)")
    ap.add_argument("--token", default=None, help="access token; required unless the host is 127.0.0.1")
    args = ap.parse_args()
    if args.host != "127.0.0.1" and not args.token:
        ap.error("--host other than 127.0.0.1 needs --token: the chat spends your Claude credit")
    runs = Runs(args.runs)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(runs, Analyst(args.runs), args.token))
    shown = args.host if args.host != "0.0.0.0" else _lan_ip()
    print(f"dashboard: http://{shown}:{args.port}/" + (f"?token={args.token}" if args.token else ""), flush=True)
    server.serve_forever()


def _lan_ip() -> str:
    """Return this machine's address on the local network."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("10.255.255.255", 1))  # no packet is sent; this picks the outgoing interface
        return sock.getsockname()[0]


INDEX = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pantry Reset runs</title><style>
:root{--bg:#f6f7f9;--panel:#fff;--ink:#1d2330;--mute:#6b7383;--line:#e3e6eb;--ok:#2f9e5a;--bad:#d64545}
@media (prefers-color-scheme: dark){:root{--bg:#14171c;--panel:#1c2027;--ink:#e7eaf0;--mute:#97a0b0;--line:#2c323c}}
body{margin:0;padding:20px;font:13px/1.5 -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--ink)}
h1{font-size:18px} table{border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:10px}
td,th{padding:8px 12px;border-bottom:1px solid var(--line);text-align:left} th{color:var(--mute);font-weight:600}
a{color:inherit} .ok{color:var(--ok);font-weight:600} .bad{color:var(--bad);font-weight:600} .mute{color:var(--mute)}
</style></head><body><h1>Pantry Reset runs</h1>
<table><tr><th>run</th><th>agent</th><th>robot</th><th>seed</th><th>score</th><th>cost</th><th></th></tr>
<!--ROWS--></table></body></html>"""

CHAT = r"""
<style>
#chat{position:fixed;right:16px;bottom:16px;width:min(420px,calc(100vw - 32px));max-height:72vh;display:flex;flex-direction:column;
  background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 8px 30px #0003;z-index:10}
#chat header{padding:10px 12px;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center;font-weight:600}
#chat header select{margin-left:auto;font:inherit} #msgs{overflow-y:auto;padding:10px 12px;flex:1}
.m{margin:0 0 10px;white-space:pre-wrap} .m.you{color:var(--mute)} .m .meta{font-size:11px;color:var(--mute)}
#chat form{display:flex;gap:6px;padding:10px;border-top:1px solid var(--line)}
#chat textarea{flex:1;font:inherit;resize:vertical;min-height:38px;padding:6px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--ink)}
#chat button{font:inherit;padding:6px 12px;border-radius:6px;border:0;background:var(--ink);color:var(--panel);cursor:pointer}
#chat.min #msgs,#chat.min form{display:none} main{padding-bottom:120px}
</style>
<div id="chat"><header>Ask about this run <select id="model"><option value="haiku">Haiku</option>
<option value="sonnet" selected>Sonnet</option><option value="opus">Opus</option></select>
<button id="min" title="minimize" style="padding:2px 8px">–</button></header>
<div id="msgs"><div class="m meta">An analyst agent with read-only access to the run traces. Try: “Why did day 2 fail?”,
“What did the agent think when it skipped Ms. Lee's tub?”, “Where did it deviate from the reference?”</div></div>
<form id="ask"><textarea id="q" placeholder="Ask a question…"></textarea><button>Ask</button></form></div>
<script>
(() => {
  const RUN = __RUN__, REF = __REF__, session = crypto.randomUUID(), msgs = document.getElementById('msgs');
  const add = (cls, text, meta) => { const d = document.createElement('div'); d.className = 'm ' + cls;
    d.textContent = text; if (meta) { const s = document.createElement('div'); s.className = 'meta'; s.textContent = meta; d.appendChild(s); }
    msgs.appendChild(d); msgs.scrollTop = msgs.scrollHeight; return d; };
  document.getElementById('min').onclick = () => document.getElementById('chat').classList.toggle('min');
  document.getElementById('q').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); document.getElementById('ask').requestSubmit(); } });
  document.getElementById('ask').onsubmit = async e => {
    e.preventDefault(); const q = document.getElementById('q').value.trim(); if (!q) return;
    document.getElementById('q').value = ''; add('you', q); const wait = add('', 'Thinking… (reading the traces)');
    const t0 = Date.now();
    try {
      const r = await fetch('/ask', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({question: q, session, model: document.getElementById('model').value, run: RUN, compare: REF})});
      const a = await r.json(); wait.remove();
      add('', a.answer, `${((Date.now() - t0) / 1000).toFixed(0)} s · ${a.turns ?? '?'} turns · $${a.cost}`);
    } catch (err) { wait.textContent = 'Request failed: ' + err; }
  };
})();
</script>
"""


if __name__ == "__main__":
    main()
