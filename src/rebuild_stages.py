"""
Module:  rebuild_stages.py
Purpose: The table a rebuild of one timepoint reads: the stages Voyager 1 runs
         after the photo alignment, in order; the stages a rebuild may start at;
         what a chunk must already hold for each start; and what each start
         clears before it runs. Voyager 1's own run (step1.py), the rebuild
         script and the manual edit module's page all read this one table.
Inputs:  none. Imports nothing beyond typing, so any process can load it by path.
Outputs: constants and two pure functions.

Python 3.9 valid (it runs inside Metashape).
"""
from typing import Dict, List, Mapping

# The stages after the alignment, in the order step1.run_post_alignment_stages runs them.
# Each name is the registry stage word the stage shows while it runs.
POST_ALIGNMENT_STAGES = ("filtering", "depth_maps", "mesh", "scaling", "dem",
                         "delete_depth_maps", "decimating", "texturing")
FIRST_STAGE = "filtering"
# Where a rebuild may start. A later stage is not offered: the stages between
# would have to be redone on products they no longer have.
START_STAGES = ("filtering", "mesh", "scaling", "texturing")
# What the chunk must hold to start at a stage ("no_depth_maps" means the depth maps are gone).
START_NEEDS = {"filtering": ("tie_points",), "mesh": ("tie_points", "depth_maps"),
               "scaling": ("model", "depth_maps"), "texturing": ("model", "elevation", "no_depth_maps")}
# What a start clears before it runs, so a stage never works on the leftovers of the one it replaces.
START_CLEARS = {"filtering": ("depth_maps", "models", "elevations", "targets"),
                "mesh": ("models", "elevations", "targets"),
                "scaling": ("elevations", "targets"), "texturing": ()}
TARGET_LABEL = r"^target \d+$"   # the name Voyager 1's detector gives a coded target; match it with re.fullmatch

HOLD_KEYS = ("tie_points", "depth_maps", "model", "elevation", "texture")
NO_DEPTH_MAPS = "no_depth_maps"
ELEVATION = "elevation"
DELETE_SETTING_OFF = "delete_depth_maps"


def stages_from(start_stage: str) -> tuple:
    """The stages a run that starts at `start_stage` runs, in order.

    Parameters:
        start_stage: one of START_STAGES.

    Returns:
        The tail of POST_ALIGNMENT_STAGES from `start_stage`.

    Raises:
        ValueError: `start_stage` is not a string in START_STAGES.

    Example:
        >>> stages_from("scaling")
        ('scaling', 'dem', 'delete_depth_maps', 'decimating', 'texturing')
    """
    if not isinstance(start_stage, str) or start_stage not in START_STAGES:
        raise ValueError("%r is not a stage a rebuild can start at; the choices are %s"
                         % (start_stage, ", ".join(START_STAGES)))
    return POST_ALIGNMENT_STAGES[POST_ALIGNMENT_STAGES.index(start_stage):]


def _checked_holds(holds: Mapping) -> Dict[str, bool]:
    """`holds` as a plain dict, after checking it names the five things as true or false."""
    if not isinstance(holds, Mapping):
        raise TypeError("holds must be a mapping of %s to true or false, not %s"
                        % (", ".join(HOLD_KEYS), type(holds).__name__))
    for key in HOLD_KEYS:
        if key not in holds:
            raise TypeError("holds has no %r; it must name %s" % (key, ", ".join(HOLD_KEYS)))
        if not isinstance(holds[key], bool):
            raise TypeError("holds[%r] must be true or false, not %s" % (key, type(holds[key]).__name__))
    return dict(holds)


def _met(need: str, holds: Dict[str, bool]) -> bool:
    """True when the chunk satisfies one named need."""
    if need == NO_DEPTH_MAPS:
        return not holds["depth_maps"]
    return holds[need]


def offered_start_stages(holds, build_dem=True, delete_depth_maps=True) -> List[dict]:
    """Which starts a chunk's contents allow, and what is missing for the others.

    Parameters:
        holds: {"tie_points", "depth_maps", "model", "elevation", "texture": bool}, what the chunk holds now.
        build_dem: False when the parameters build no elevation model (the start then asks for none).
        delete_depth_maps: False when the parameters keep the depth maps; the texture start is then never
            offered, because its depth maps would have to be gone.

    Returns:
        [{"stage", "offered", "missing"}] in START_STAGES order; "missing" names the needs not met
        (and "delete_depth_maps" when the setting that clears them is off).

    Raises:
        TypeError: `holds` is not a mapping naming the five things as booleans, or a switch is not a boolean.
    """
    held = _checked_holds(holds)
    for name, value in (("build_dem", build_dem), ("delete_depth_maps", delete_depth_maps)):
        if not isinstance(value, bool):
            raise TypeError("%s must be true or false, not %s" % (name, type(value).__name__))
    rows = []
    for stage in START_STAGES:
        needs = [n for n in START_NEEDS[stage] if not (n == ELEVATION and not build_dem)]
        missing = [n for n in needs if not _met(n, held)]
        if stage == "texturing" and not delete_depth_maps:
            missing.append(DELETE_SETTING_OFF)
        rows.append({"stage": stage, "offered": not missing, "missing": missing})
    return rows
