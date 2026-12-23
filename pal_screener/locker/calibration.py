"""Normalized 1610x1006 layout calibration & resolution-independent coordinate scaling."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from pal_screener.paths import data_dir

DEFAULT_CALIBRATION_PATH = data_dir() / "calibration.json"


@dataclass
class CalibrationConfig:
    norm_width: int = 1610
    norm_height: int = 1006
    total_boxes: int = 32
    rows: int = 5
    cols: int = 6
    cols_x: list[int] = field(default_factory=lambda: [593, 660, 727, 794, 861, 928])
    rows_y: list[int] = field(default_factory=lambda: [256, 324, 391, 458, 525])
    neutral_point: list[int] = field(default_factory=lambda: [1380, 414])
    box_title_zone: list[int] = field(default_factory=lambda: [548, 162, 566, 180])
    right_detail_zone: list[int] = field(default_factory=lambda: [1035, 160, 1420, 830])
    lock_detail_zone: list[int] = field(default_factory=lambda: [1080, 165, 1145, 235])
    favorite_lock_detail: list[int] = field(default_factory=lambda: [1110, 202])
    cyan_hover_pixels_min: int = 500
    right_detail_bright_pixels_min: int = 2000
    lock_yellow_pixels_min: int = 50
    box_ocr_gray_threshold: int = 130
    box_ocr_min_score: float = 0.80
    box_ocr_min_margin: float = 0.03

    def cell_center_norm(self, row: int, col: int) -> tuple[int, int]:
        if not (1 <= row <= self.rows and 1 <= col <= self.cols):
            raise ValueError(f"Cell out of range: row={row}, col={col}")
        return self.cols_x[col - 1], self.rows_y[row - 1]

    def norm_to_client(
        self,
        nx: float,
        ny: float,
        client_left: int,
        client_top: int,
        client_w: int,
        client_h: int,
    ) -> tuple[int, int]:
        sx = client_w / float(self.norm_width)
        sy = client_h / float(self.norm_height)
        return int(round(client_left + nx * sx)), int(round(client_top + ny * sy))

    def client_to_norm(
        self,
        cx: float,
        cy: float,
        client_left: int,
        client_top: int,
        client_w: int,
        client_h: int,
    ) -> tuple[float, float]:
        sx = float(self.norm_width) / float(client_w)
        sy = float(self.norm_height) / float(client_h)
        return (cx - client_left) * sx, (cy - client_top) * sy

    def cell_center_screen(
        self,
        row: int,
        col: int,
        client_left: int,
        client_top: int,
        client_w: int,
        client_h: int,
    ) -> tuple[int, int]:
        nx, ny = self.cell_center_norm(row, col)
        return self.norm_to_client(nx, ny, client_left, client_top, client_w, client_h)

    def lock_point_screen(
        self,
        client_left: int,
        client_top: int,
        client_w: int,
        client_h: int,
    ) -> tuple[int, int]:
        nx, ny = self.favorite_lock_detail
        return self.norm_to_client(nx, ny, client_left, client_top, client_w, client_h)

    def neutral_point_screen(
        self,
        client_left: int,
        client_top: int,
        client_w: int,
        client_h: int,
    ) -> tuple[int, int]:
        nx, ny = self.neutral_point
        return self.norm_to_client(nx, ny, client_left, client_top, client_w, client_h)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_calibration(path: Optional[Path | str] = None) -> CalibrationConfig:
    p = Path(path) if path else DEFAULT_CALIBRATION_PATH
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8"))
        kwargs = {k: raw[k] for k in CalibrationConfig.__dataclass_fields__ if k in raw}
        return CalibrationConfig(**kwargs)
    return CalibrationConfig()


def save_calibration(cfg: CalibrationConfig, path: Optional[Path | str] = None) -> Path:
    p = Path(path) if path else DEFAULT_CALIBRATION_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return p
