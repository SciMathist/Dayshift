"""Command-line client for the organize demo's policy server. Standard library only.

Throwaway demo code (spike). It imports nothing from the environment, so it can be copied
anywhere an agent runs. Commands:

    python3 client.py brief                      # the goal, the skills, the fixtures
    python3 client.py observe                    # the current observation
    python3 client.py act navigate_to fixture=fridge
    python3 client.py act pick index=2
    python3 client.py act wait minutes=15
    python3 client.py act end_shift

Each observation prints as short text and names a PNG of the robot's camera view.
Add --json to print raw JSON instead. The server URL comes from $DSZ_SERVER
(default http://127.0.0.1:8765).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

SERVER = os.environ.get("DSZ_SERVER", "http://127.0.0.1:8765")


def request(path: str, body: dict | None = None) -> dict:
    """Send one request and return the JSON reply."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(SERVER + path, data=data, headers={"Content-Type": "application/json"},
                                 method="GET" if body is None else "POST")
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read())


def parse_value(text: str) -> object:
    """Return an int, float or bool if the text is one, else the text."""
    for cast in (int, float):
        try:
            return cast(text)
        except ValueError:
            pass
    return {"true": True, "false": False}.get(text.lower(), text)


def show(obs: dict) -> str:
    """Return an observation as short text."""
    lines = [f"Day {obs['day']} {obs['time']} | at {obs['at'] or '-'} | gripper: {obs['gripper']} | "
             f"holding: {obs['holding'] or '-'}", f"note: {obs['note']}"]
    if obs["doors"]:
        lines.append("doors seen: " + ", ".join(f"{k}={v}" for k, v in obs["doors"].items()))
    if obs["last_place"]:
        lines.append(f"last_place: {tuple(obs['last_place'])}")
    if obs["messages"]:
        lines += ["messages:"] + [f"  {m}" for m in obs["messages"]]
    lines.append("detections (index label state pos [shelf]):" if obs["detections"] else "detections: none")
    lines += [f"  {d['index']} {d['label']} {d['state']} {tuple(d['pos'])}"
              + (f" {d['shelf']} shelf" if d.get("shelf") else "") for d in obs["detections"]]
    lines.append(f"image: {obs['image']}")
    if obs["done"]:
        lines.append("DONE: the episode is over")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """Run one command and print the result."""
    raw = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    if not argv or argv[0] not in ("brief", "observe", "act"):
        print(__doc__)
        return 2
    if argv[0] == "brief":
        print(json.dumps(request("/brief"), indent=1))
        return 0
    if argv[0] == "observe":
        obs = request("/observe")
    else:
        if len(argv) < 2:
            print("usage: client.py act SKILL [key=value ...]")
            return 2
        args = dict(a.split("=", 1) for a in argv[2:])
        obs = request("/step", {"name": argv[1], "args": {k: parse_value(v) for k, v in args.items()}})
    print(json.dumps(obs, indent=1) if raw else show(obs))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
