from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Optional

from pal_screener.models import Snapshot

ProgressCallback = Callable[[int, int, str], None]


class PalSource(ABC):
    """Pluggable read-only data source interface (save file, screenshot, etc.)."""

    @abstractmethod
    def load_snapshot(self, on_progress: Optional[ProgressCallback] = None) -> Snapshot:
        """Load all available Pals into a unified Snapshot without mutating game data."""
