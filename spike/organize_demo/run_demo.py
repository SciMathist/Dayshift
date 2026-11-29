"""Run the Pantry Reset demo with an in-process agent: checks, a log and a video.

Throwaway demo code (spike). Run from this folder with the spike venv:

    ../.venv/bin/python run_demo.py                          # reference agent, seed 0, video
    ../.venv/bin/python run_demo.py --agent naive --no-video
    ../.venv/bin/python run_demo.py --validate --seeds 3     # every agent, no video, a table

For an outside agent (for example a Claude session), use `server.py` and `client.py`.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import scenario as S
from agent import AGENTS, ReferenceAgent
from episode import Episode
from robot import EMBODIMENTS

OUT = Path(__file__).parent / "out"


def main() -> None:
    """Parse arguments and run one demo or the validation table."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agent", default="reference", choices=sorted(AGENTS))
    ap.add_argument("--robot", default="panda", choices=sorted(EMBODIMENTS))
    ap.add_argument("--seed", type=int, default=S.SEED)
    ap.add_argument("--seeds", type=int, default=3, help="with --validate: seeds 0..N-1")
    ap.add_argument("--no-video", action="store_true")
    ap.add_argument("--validate", action="store_true", help="run every agent on every seed, no video")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.validate:
        validate(args.seeds, args.out, args.robot)
        return
    tag = f"{args.robot}_{args.agent}_seed{args.seed}"
    video = None if args.no_video else args.out / f"pantry_reset_{tag}.mp4"
    log = run(args.agent, args.seed, video, args.robot)
    path = args.out / f"run_log_{tag}.json"
    path.write_text(json.dumps(log, indent=1))
    print(json.dumps({k: log[k] for k in ("robot", "agent", "seed", "passed", "score", "skill_calls", "wall_seconds")}))
    for c in log["checks"]:
        print(f"  {'PASS' if c['passed'] else 'FAIL'}  {c['name']}: {c['detail']}")
    print(f"log:   {path}" + (f"\nvideo: {video}" if video else ""))


def validate(seeds: int, out: Path, robot: str) -> None:
    """Run every agent on seeds 0..N-1 without video and print which checks each one fails."""
    rows = []
    for name in AGENTS:
        for seed in range(seeds):
            log = run(name, seed, None, robot)
            failed = [c["name"] for c in log["checks"] if not c["passed"]]
            rows.append({"agent": name, "seed": seed, "passed": log["passed"], "score": log["score"],
                         "failed": failed, "calls": log["skill_calls"]})
            print(f"{name:<19} seed {seed}  {'PASS' if log['passed'] else 'FAIL'}  score {log['score']:.2f}  "
                  f"calls {log['skill_calls']:>3}  failed: {', '.join(failed) or '-'}", flush=True)
    (out / f"validation_{robot}.json").write_text(json.dumps(rows, indent=1))


def run(agent_name: str, seed: int, video: Path | None, robot: str = "panda") -> dict:
    """Run one in-process agent for all shifts and return the run log."""
    agent = ReferenceAgent(AGENTS[agent_name])
    episode = Episode(seed, video, memory_view=agent.memory_view, robot=robot)
    obs = episode.start()
    while not episode.done:
        obs = episode.step(agent.act(obs))
    return episode.finish(agent_name)


if __name__ == "__main__":
    main()
