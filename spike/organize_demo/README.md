# organize_demo (spike)

A 3-day organizing task in one RoboCasa kitchen, rendered to video. Any agent can drive the robot through a local API. This is throwaway spike code. Code in `src/` never imports it.

## Limits

- Motion is kinematic. The code sets joint positions directly. A held object follows the gripper. There is no grasp physics and no collision check.
- Two robots: `panda` (PandaOmron, one arm on a wheeled base) and `gr1` (Fourier GR1 humanoid, `GR1FloatingBody`). The GR1 glides: its legs have no joints in this model. It reaches with its waist and right arm. Its hand closes as a pose; the object follows the hand.
- The reference agent is a hand-written script. It is not learned and not an LLM.
- Durations, spoilage times and the grasp failure rate are demo values. They are not calibrated.

## Files

| File | Job |
|---|---|
| `scenario.py` | The scenario as data: items, homes, events, messages |
| `kitchen.py` | Builds the pinned kitchen and samples every slot with RoboCasa's sampler |
| `robot.py` | Embodiment profiles and the kinematic robot: base, arm IK, hand, carrying |
| `dynamics.py` | Events, spoilage, washing, grasp failures, pickup (evaluator side) |
| `skills.py` | The skill set and the observation a policy gets |
| `episode.py` | One episode: `start`, `step`, `finish`, and the evaluator checks |
| `agent.py` | The reference agent and its controls |
| `render.py` | Video recorder with a HUD |
| `run_demo.py` | Runs an in-process agent, or the validation table |
| `server.py`, `client.py` | The policy API (local HTTP) and its command-line client |
| `POLICY.md`, `policy_guard.py`, `launch_claude_policy.py` | Run a sandboxed Claude session as the policy |

## Use

Run each command from this folder.

| Goal | Command |
|---|---|
| Video of the reference agent | `../.venv/bin/python run_demo.py` |
| The same with the humanoid | `../.venv/bin/python run_demo.py --robot gr1` |
| One control, no video | `../.venv/bin/python run_demo.py --agent naive --no-video` |
| Validate all agents | `../.venv/bin/python run_demo.py --validate --seeds 5` |
| Serve the robot to any agent | `../.venv/bin/python server.py --seed 0 --video` |
| Act as the policy by hand | `python3 client.py brief`, then `python3 client.py act navigate_to fixture=fridge` |
| Claude session as the policy | `../.venv/bin/python launch_claude_policy.py --robot gr1 --seed 0 --video --budget-usd 20` |

The outputs go to `out/`. Git ignores that folder.

## Rules

- A policy gets only `brief` and observations. The checks stay in the server log.
- The Claude session runs in an empty temporary folder. It can run only `client.py`, read its own folder and write `notes.md`. It cannot read this repository.
- The Claude session spends money on the Claude API. Set `--budget-usd`.
