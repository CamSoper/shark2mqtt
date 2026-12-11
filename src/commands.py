"""Command and level mapping shared by the skegox and Ayla backends.

Both clouds take the same values; only the property names differ (skegox
uses bare names, Ayla prefixes SET_). Keeping one table stops the two
paths drifting apart again (SHK-15: Ayla ignored PAUSE_OPERATING_MODE,
had no `mop`, and didn't lowercase fan/flow input).
"""

from __future__ import annotations

from .const import OperatingMode

# command -> (bare property name, value). "pause" is filled in per config.
_COMMANDS: dict[str, tuple[str, int]] = {
    "start": ("Operating_Mode", int(OperatingMode.START)),
    "stop": ("Operating_Mode", int(OperatingMode.STOP)),
    "return_to_base": ("Operating_Mode", int(OperatingMode.RETURN)),
    "locate": ("Find_Device", 1),
    "mop": ("Operating_Mode", int(OperatingMode.MOP)),
    "vacuum_and_mop": ("Operating_Mode", int(OperatingMode.VACUUM_AND_MOP)),
}

# Fan speed (Power_Mode) and mop water flow (Flow_Mode) share one scale.
LEVELS: dict[str, int] = {"eco": 0, "normal": 1, "max": 2}

COMMAND_NAMES = frozenset(_COMMANDS) | {"pause"}


def command_property(command: str, pause_mode: int) -> tuple[str, int] | None:
    """(bare property name, value) for a vacuum command, or None if unknown."""
    command = command.strip().lower()
    if command == "pause":
        return ("Operating_Mode", int(pause_mode))
    return _COMMANDS.get(command)


def level_value(level: str) -> int | None:
    """0/1/2 for eco/normal/max (any case, surrounding spaces ignored)."""
    if not isinstance(level, str):
        return None
    return LEVELS.get(level.strip().lower())
