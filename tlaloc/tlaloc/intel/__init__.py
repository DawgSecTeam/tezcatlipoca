"""Intel source selection (nakon when staged, blind otherwise) lives in this one loader — the single choke point."""

from pathlib import Path

from .base import Intel
from .blind import BlindIntel
from .nakon import NakonIntel

NAKON_MARKERS = ("nakon-config.json", "box_vulns.json", ".deploy_state.json",
                 "box_services.json")


def load_intel(comp_dir, force_blind=False):
    if force_blind:
        return BlindIntel(str(comp_dir))
    directory = Path(comp_dir or ".")
    if any((directory / name).exists() for name in NAKON_MARKERS):
        return NakonIntel(str(directory))
    return BlindIntel(str(directory))


__all__ = ["Intel", "BlindIntel", "NakonIntel", "load_intel", "NAKON_MARKERS"]
