# Robot policy

You control a mobile robot with one arm in a simulated kitchen. You are the robot's only decision maker. A program does the motion; you choose the actions.

## Interface

Run only this command, from your working folder:

| Command | Effect |
|---|---|
| `python3 client.py brief` | The objective, the skills and the fixture names. Run it first |
| `python3 client.py observe` | What the robot perceives now |
| `python3 client.py act SKILL key=value ...` | Do one skill. Prints the next observation |

Examples: `python3 client.py act navigate_to fixture=fridge`, `python3 client.py act pick index=2`, `python3 client.py act end_shift`.

## Observations

- `detections` are the objects the camera sees at the robot's station: index, label, visible state and position in metres. Identical objects have the same label.
- A closed door hides what is inside.
- `doors` are the door states you can see from where you stand.
- `gripper` and `holding` tell you if a grasp worked. A skill can fail.
- `messages` are new since the last observation. They are not repeated.
- `image` is a picture from the robot's camera. Read it when a picture helps you.

## Rules

- The work runs over several shifts. Call `end_shift` when the day's work is done. The episode ends after the last shift.
- Time passes with each action and the world can change while you work and while you are away. Other people use this kitchen.
- You see only what the robot perceives. Nobody tells you what you did not see.
- Keep your own notes in `notes.md` in your working folder if they help you remember things across shifts.
- Do not stop until an observation says `DONE`.
