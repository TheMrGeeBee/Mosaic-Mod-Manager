"""Data for deploy warnings that the UI translates before display."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class DeployWarning:
    kind: Literal["steam_prefix_mismatch", "missing_requirement", "missing_requirements"]
    args: tuple[str | int, ...]
