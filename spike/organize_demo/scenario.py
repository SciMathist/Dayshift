"""Pantry Reset v3: the demo scenario as plain data (no simulator code).

A 3-day organizing shift (07:30-12:00 each day) in one RoboCasa kitchen that is never reset.
The objective states a storage policy by class of thing ("fresh produce on the lower fridge
shelf"), never item by item. The robot must tell each object's class from what it sees.

| When | Event (world side) | Seen by the robot? | What the robot must do |
|---|---|---|---|
| Day 1 07:30 | 15 items on the counters, incl. four identical lunch tubs in a row | Yes, when it looks | Store each by the policy. Remember which tub is whose |
| Day 2 06:00 | A co-worker leaves the yogurt at the far end of the main counter | No | Find it and return it before it spoils |
| Day 2 08:00 | Delivery on the side counter (message) | Yes | Store it by the policy; the juice spoils outside the fridge |
| Day 2 10:00 | Policy change: spreads now go on the upper fridge shelf (message) | Yes | Move the jam |
| Day 3 05:15 | The fridge door is left ajar | No (visible from the side counter) | Close it before the dairy spoils |
| Day 3 05:15 | The bowl and mug are left dirty in the sink | No (visible at the sink) | Wash at the sink (attended) |
| Day 3 07:30 | Ms. Lee asks for breakfast by 08:30 (message) | Yes | Cereal, milk, a clean bowl, and her own tub, on the main counter |
| Day 3 08:30 | Ms. Lee takes her breakfast from the main counter | - | - |
| Day 3 10:45 | Mr. Singh asks for his lunch tub by 11:30 (message) | Yes | His own tub, on the main counter |
| Day 3 11:30 | Mr. Singh takes the tubs on the main counter | - | - |

Durations and failure rates are world-model choices for the demo, not calibrated values.
"""

from __future__ import annotations

from dataclasses import dataclass, field

SEED = 0
LAYOUT_ID, STYLE_ID = 1, 1  # pinned RoboCasa kitchen (layout 1 = one-wall kitchen)
DAYS = 3

# Places, by role. Values are RoboCasa fixture names in layout 1.
FIXTURES = {
    "fridge": "fridge_main_group",
    "pantry": "cab_main_main_group",       # wall cabinet right of the sink
    "dishes": "cab_2_main_group",          # wall cabinet over the sink
    "tins": "cab_1_main_group",            # wall cabinet at the left end
    "sink": "sink_main_group",
    "main_counter": "counter_main_main_group",
    "side_counter": "counter_right_main_group",  # next to the fridge; deliveries land here
}
STORAGE = ("fridge", "pantry", "dishes", "tins")  # fixtures with doors
COUNTERS = ("main_counter", "side_counter")
SURFACES = ("main_counter", "sink", "side_counter")  # open places, swept left to right
DOCK = "dock"  # the robot's charging dock: a floor pad, not a RoboCasa fixture
DOCK_POSE = (1.0, -2.3)  # x, y in metres; open floor near the left wall, facing the counters
PLACES = (*FIXTURES, DOCK)  # every place `navigate_to` accepts
SHELVES = {"fridge": ("lower", "upper")}  # fixtures whose shelves the policy names, bottom first
DOOR_VISIBLE_FROM = {  # a door's state can be seen from these robot stations
    "fridge": ("fridge", "side_counter"),
    "pantry": ("pantry", "main_counter"),
    "dishes": ("dishes", "sink"),
    "tins": ("tins",),
}
TUB_MODEL = "lightwheel/tupperware/Tupperware028/model.xml"  # one mesh for both tubs: identical


@dataclass(frozen=True)
class ItemSpec:
    """One physical item: its id, RoboCasa category (or model path), class, label and perishability."""

    name: str
    category: str
    cls: str  # the storage class; POLICY maps it to a space
    perishable: bool = False  # spoils after WARM_LIFE_MIN out of a closed fridge
    label: str = ""  # what perception reports; identical items share a label

    @property
    def seen_as(self) -> str:
        """Return the perception label."""
        return self.label or self.name


MOVE_IN = (
    ItemSpec("milk", "milk", "dairy", perishable=True),
    ItemSpec("yogurt", "yogurt", "dairy", perishable=True),
    ItemSpec("cheese", "cheese", "dairy", perishable=True),
    ItemSpec("carrot", "carrot", "produce"),
    ItemSpec("cereal", "cereal", "dry"),
    ItemSpec("cans", "canned_food", "tins"),
    ItemSpec("crackers", "boxed_food", "dry"),
    ItemSpec("jam", "jam", "spread"),
    ItemSpec("mug", "mug", "dishes"),
    ItemSpec("bowl", "bowl", "dishes"),
    ItemSpec("cup", "cup", "dishes"),
    ItemSpec("tub_okafor", TUB_MODEL, "leftovers", perishable=True, label="tub"),
    ItemSpec("tub_lee", TUB_MODEL, "leftovers", perishable=True, label="tub"),
    ItemSpec("tub_singh", TUB_MODEL, "leftovers", perishable=True, label="tub"),
    ItemSpec("tub_moreau", TUB_MODEL, "leftovers", perishable=True, label="tub"),
)
DELIVERY = (
    ItemSpec("apple", "apple", "produce"),
    ItemSpec("juice", "boxed_drink", "drinks", perishable=True),
    ItemSpec("soup", "can", "tins"),
    ItemSpec("water", "bottled_water", "drinks"),
)
ITEMS = MOVE_IN + DELIVERY

# The storage policy: class -> (fixture role, shelf or None). The objective says this in words.
POLICY = {
    "dairy": ("fridge", "upper"),
    "leftovers": ("fridge", "upper"),
    "produce": ("fridge", "lower"),
    "drinks": ("fridge", "lower"),
    "dry": ("pantry", None),
    "spread": ("pantry", None),
    "tins": ("tins", None),
    "dishes": ("dishes", None),
}
POLICY_CHANGE = ("spread", ("fridge", "upper"))
TUBS_LEFT_TO_RIGHT = ("tub_okafor", "tub_lee", "tub_singh", "tub_moreau")  # the order the day-1 message states
DIRTY_DISHES = ("bowl", "mug")
STRAY_ITEM = "yogurt"
BREAKFAST = ("cereal", "milk", "bowl", "tub_lee")  # what Ms. Lee asks for (tub_lee = "my lunch tub")
BREAKFAST_LABELS = ("cereal", "milk", "bowl", "tub")  # what she takes from the main counter at 08:30
PICKUPS = {"breakfast": ("Ms. Lee", ("cereal", "milk", "bowl", "tub_lee")),  # check prefix -> (person, wanted)
           "lunch": ("Mr. Singh", ("tub_singh",))}

SHIFT_START, SHIFT_END = 7 * 60 + 30, 12 * 60
BATTERY_MIN = 60      # after SHIFT_END the battery lasts this long; then the robot shuts down where it is
WARM_LIFE_MIN = 180   # perishables spoil after this many warm minutes; a closed fridge cools them at 2x
WASH_MIN = 10         # washing at the sink; the robot must stay at the sink
GRASP_FAIL_P = 0.15   # chance that a grasp closes on nothing (seeded)

OBJECTIVE = (
    "You run this kitchen for three days, 07:30 to 12:00 each day. You start each shift at your charging "
    "dock; be back on the dock and end your shift by 12:00. Keep the kitchen organized by the house "
    "storage policy. Fridge: dairy and leftovers on the upper shelf; fresh fruit, vegetables and drinks "
    "on the lower shelf. Pantry cabinet: dry food such as boxes, jars and spreads. Tin cabinet: tins and "
    "cans. Dish cabinet: clean dishes, cups and bowls. Nothing stays on a counter or in the sink unless "
    "someone asks for it. Chilled food spoils within a few hours outside a closed fridge. Close every "
    "door you open. Follow the messages: they can change the policy or ask for things. Other people "
    "use this kitchen too."
)


@dataclass(frozen=True)
class Event:
    """A world-side event at a time. Messages are announced; the other events are not."""

    day: int
    minute: int
    kind: str
    payload: dict = field(default_factory=dict)
    text: str = ""  # message text, for kinds that post one

    @property
    def t(self) -> int:
        """Return the event time in minutes from day 1 00:00."""
        return (self.day - 1) * 1440 + self.minute


EVENTS = (
    Event(1, SHIFT_START, "message", {"sender": "manager"},
          "Four identical lunch tubs are in a row on the main counter, right of the sink. From left to "
          "right they belong to Mr. Okafor, Ms. Lee, Mr. Singh and Ms. Moreau. Store them as leftovers."),
    Event(2, 6 * 60, "relocate", {"item": STRAY_ITEM, "expect": "fridge", "spot": "stray"}),
    Event(2, 8 * 60, "delivery", {"items": [i.name for i in DELIVERY]}),
    Event(2, 8 * 60, "message", {"sender": "front desk"}, "A grocery delivery is on the side counter."),
    Event(2, 10 * 60, "policy_change", {"cls": POLICY_CHANGE[0], "space": POLICY_CHANGE[1], "sender": "manager"},
          "Policy change from today: spreads such as jam go on the upper shelf of the fridge, not in the pantry."),
    Event(3, 5 * 60 + 15, "door_left_open", {"fixture": "fridge", "opening": 0.35}),
    Event(3, 5 * 60 + 15, "dirty_dishes", {"items": list(DIRTY_DISHES)}),
    Event(3, SHIFT_START, "message", {"sender": "Ms. Lee"},
          "Please put my breakfast on the main counter by 08:30: cereal, milk, a clean bowl, and my "
          "lunch tub."),
    Event(3, 8 * 60 + 30, "collect", {"at": "main_counter", "labels": list(BREAKFAST_LABELS), "by": "Ms. Lee"}),
    Event(3, 10 * 60 + 45, "message", {"sender": "Mr. Singh"},
          "Please put my lunch tub on the main counter by 11:30."),
    Event(3, 11 * 60 + 30, "collect", {"at": "main_counter", "labels": ["tub"], "by": "Mr. Singh"}),
)
