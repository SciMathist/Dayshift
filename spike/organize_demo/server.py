"""Policy server for the organize demo: any outside agent drives the robot over local HTTP.

Throwaway demo code (spike). It follows the split in project.md section 6: the simulation
runs here, the policy runs elsewhere, and the wire format is the only contract. Run it with
the spike venv:

    ../.venv/bin/python server.py --seed 0 [--video] [--port 8765] [--images DIR]

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | /brief | - | objective, skills, fixtures, rules |
| GET | /observe | - | the current observation |
| POST | /step | {"name": "pick", "args": {"index": 2}} | the observation after the call |
| POST | /close | - | {"closed": true}; the server writes the run log and exits |

Each observation names a PNG of the robot's head camera at that moment (`image`).
The evaluator's checks go to the server's console and log only, never to the policy.
It listens on 127.0.0.1 only and serves one episode.
"""

from __future__ import annotations

import argparse
import json
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import scenario as S
from episode import Episode
from skills import Observation, SkillCall

OUT = Path(__file__).parent / "out"
SKILLS = [  # what each skill does and its arguments; never its preconditions or advice (the feedback says what failed)
    "navigate_to(fixture): drive to a place",
    "open(fixture) / close(fixture): open or close the door of the fixture you are at",
    "look(): observe again",
    "pick(index): grasp detection `index` from your current view",
    "place(fixture, slot): put what you hold in or on the fixture you are at; slot is optional and "
    "names a shelf where a fixture has named shelves (fridge: 'upper' or 'lower')",
    "start_process(process, fixture): start a process; the one process here is 'wash' at the sink",
    "wait(minutes): let time pass (1-240)",
    "end_shift(): hibernate until the next shift (07:30 the next day)",
]


class PolicyServer:
    """Hold one episode and turn wire requests into episode calls."""

    def __init__(self, seed: int, video: Path | None, images: Path, agent: str, robot: str,
                 live: Path | None = None) -> None:
        """Build the episode and start day 1."""
        images.mkdir(parents=True, exist_ok=True)
        self.images, self.agent = images, agent
        self.episode = Episode(seed, video, robot=robot, live=live)
        self.n = 0
        self.obs = self._wire(self.episode.start())

    def brief(self) -> dict:
        """Return what the policy gets at the start: the goal, never a step list."""
        return {"objective": S.OBJECTIVE, "skills": SKILLS, "places": list(S.PLACES), "shifts": S.DAYS,
                "observation": "detections are what the camera sees at your station: index, label, visible "
                               "state and position in metres; closed doors hide what is inside; `doors` lists "
                               "door states you can see from here; `last_place` is where your hand last "
                               "released an object; `messages` are new since the last observation"}

    def step(self, body: dict) -> dict:
        """Run one call and return the next observation."""
        call = SkillCall(str(body.get("name", "")), dict(body.get("args") or {}))
        before = f"D{self.obs['day']} {self.obs['time']}"
        self.obs = self._wire(self.episode.step(call))
        print(f"{before}  {call}  ->  {self.obs['note']}", flush=True)
        return self.obs

    def close(self, path: Path) -> dict:
        """Finish the episode, write the run log and print the checks."""
        log = self.episode.finish(self.agent)
        path.write_text(json.dumps(log, indent=1))
        print(f"RESULT {'PASS' if log['passed'] else 'FAIL'}  score {log['score']}  "
              f"days {log['completed_days']}/{S.DAYS}  calls {log['skill_calls']}", flush=True)
        for c in log["checks"]:
            print(f"  {'PASS' if c['passed'] else 'FAIL'}  {c['name']}: {c['detail']}", flush=True)
        print(f"log: {path}", flush=True)
        return {"closed": True}

    def _wire(self, obs: Observation) -> dict:
        """Return an observation as JSON data, with a camera snapshot."""
        self.n += 1
        image = self.episode.snapshot(self.images / f"view_{self.n:04d}.png")
        return {**asdict(obs), "done": self.episode.done, "image": str(image.resolve())}


def make_handler(server: PolicyServer, log_path: Path, stop: threading.Event) -> type[BaseHTTPRequestHandler]:
    """Return a request handler bound to one policy server."""

    class Handler(BaseHTTPRequestHandler):
        """Route the four endpoints."""

        def do_GET(self) -> None:  # noqa: N802  (http.server naming)
            """Serve /brief and /observe."""
            routes = {"/brief": server.brief, "/observe": lambda: server.obs}
            self._reply(routes[self.path]() if self.path in routes else {"error": "unknown path"},
                        200 if self.path in routes else 404)

        def do_POST(self) -> None:  # noqa: N802
            """Serve /step and /close."""
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/step":
                self._reply(server.step(body))
            elif self.path == "/close":
                self._reply(server.close(log_path))
                stop.set()
            else:
                self._reply({"error": "unknown path"}, 404)

        def _reply(self, data: dict, status: int = 200) -> None:
            """Send JSON."""
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: object) -> None:
            """Keep the console for the skill-call lines."""

    return Handler


def main() -> None:
    """Parse arguments, build the episode and serve until /close."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=S.SEED)
    ap.add_argument("--robot", default="panda", choices=("panda", "gr1"))
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--video", action="store_true")
    ap.add_argument("--agent", default="external", help="name for the run log")
    ap.add_argument("--images", type=Path, default=OUT / "agent_view")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    tag = f"{args.robot}_{args.agent}_seed{args.seed}"
    video = args.out / f"pantry_reset_{tag}.mp4" if args.video else None
    live = args.out / f"live_{tag}.png" if args.video else None
    server = PolicyServer(args.seed, video, args.images, args.agent, args.robot, live)
    stop = threading.Event()
    handler = make_handler(server, args.out / f"run_log_{tag}.json", stop)
    httpd = HTTPServer(("127.0.0.1", args.port), handler)
    print(f"READY http://127.0.0.1:{args.port}", flush=True)
    while not stop.is_set():  # main thread only: the OpenGL renderer is bound to this thread
        httpd.handle_request()
    httpd.server_close()


if __name__ == "__main__":
    main()
