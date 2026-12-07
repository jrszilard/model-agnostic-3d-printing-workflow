"""Deterministic reactive CAD feedback primitives.

`worker_assist.strike1_hint` uses Python stdlib only.
`step_diff_summary`, `feature_inventory`, and `checked_cut` require CadQuery/OCP.
"""

from .worker_assist import strike1_hint

try:
    from .step_diff_summary import diff_steps, format_compact_diff
    from .feature_inventory import inspect_step, diff_inventory, format_compact_inventory
    from .checked_cut import MissedCutError, checked_cut
except ImportError:  # pragma: no cover - system python without cadquery-env
    diff_steps = format_compact_diff = None
    inspect_step = diff_inventory = format_compact_inventory = None
    MissedCutError = checked_cut = None

__all__ = [
    "strike1_hint",
    "diff_steps",
    "format_compact_diff",
    "inspect_step",
    "diff_inventory",
    "format_compact_inventory",
    "MissedCutError",
    "checked_cut",
]
