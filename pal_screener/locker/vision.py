"""Local pixel-only vision helpers for Option 2 (zero LLM calls)."""
from __future__ import annotations

from collections import deque
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

import numpy as np
from PIL import Image, ImageDraw, ImageGrab

from pal_screener.locker.calibration import CalibrationConfig, load_calibration
from pal_screener.locker.win_input import WindowInfo, find_palworld_window
from pal_screener.models import ScreenerError
from pal_screener.paths import data_dir

TEMPLATES_PATH = data_dir() / "box_number_templates.json"
DIGITS_2X_PATH = data_dir() / "box_digits_2x.json"
_TEMPLATES_CACHE: Optional[dict[int, np.ndarray]] = None
_DIGIT_TEMPLATES_2X_CACHE: Optional[dict[str, dict[int, list[np.ndarray]]]] = None
_NATIVE_DIGITS_2X_CACHE: Optional[dict[int, tuple[np.ndarray, np.ndarray]]] = None
_NATIVE_DIGITS_LOADED: bool = False

_BOX_PAD_L = 3
_BOX_PAD_R = 4
_BOX_PAD_T = 2
_BOX_PAD_B = 2
_BOX_SCALE = 2
_BOX_CANVAS_W = (15 + _BOX_PAD_L + _BOX_PAD_R) * _BOX_SCALE  # 44
_BOX_CANVAS_H = (18 + _BOX_PAD_T + _BOX_PAD_B) * _BOX_SCALE  # 44


def _load_templates() -> dict[int, np.ndarray]:
    global _TEMPLATES_CACHE
    if _TEMPLATES_CACHE is None:
        if not TEMPLATES_PATH.exists():
            raise ScreenerError("TEMPLATES_MISSING", f"缺少盒号字模文件: {TEMPLATES_PATH}")
        raw = json.loads(TEMPLATES_PATH.read_text(encoding="utf-8"))
        _TEMPLATES_CACHE = {
            int(k): np.array([[int(ch) for ch in row] for row in v["rows"]], dtype=bool)
            for k, v in raw.items()
        }
    return _TEMPLATES_CACHE


def _upscale_mask_2x(mask: np.ndarray) -> np.ndarray:
    return np.repeat(np.repeat(mask, _BOX_SCALE, axis=0), _BOX_SCALE, axis=1)


def _dedupe_masks(masks: list[np.ndarray]) -> list[np.ndarray]:
    out: list[np.ndarray] = []
    seen: set[bytes] = set()
    for m in masks:
        key = m.tobytes()
        if key not in seen:
            seen.add(key)
            out.append(m)
    return out


def _get_digit_templates_2x() -> dict[str, dict[int, list[np.ndarray]]]:
    global _DIGIT_TEMPLATES_2X_CACHE
    if _DIGIT_TEMPLATES_2X_CACHE is not None:
        return _DIGIT_TEMPLATES_2X_CACHE
    tpls = _load_templates()
    single: dict[int, list[np.ndarray]] = {}
    tens: dict[int, list[np.ndarray]] = {}
    ones: dict[int, list[np.ndarray]] = {}
    for k, tpl in sorted(tpls.items()):
        if k < 10:
            single.setdefault(k, []).append(_upscale_mask_2x(tpl[5:14, :7]))
        else:
            t, o = k // 10, k % 10
            tens.setdefault(t, []).append(_upscale_mask_2x(tpl[5:14, :7]))
            ones.setdefault(o, []).append(_upscale_mask_2x(tpl[5:14, 8:15]))
    # Deduplicate identical variants while preserving distinct anti-aliased forms
    _DIGIT_TEMPLATES_2X_CACHE = {
        "single": {d: _dedupe_masks(ms) for d, ms in single.items()},
        "tens": {d: _dedupe_masks(ms) for d, ms in tens.items()},
        "ones": {d: _dedupe_masks(ms) for d, ms in ones.items()},
    }
    return _DIGIT_TEMPLATES_2X_CACHE


def _dice_bool(a: np.ndarray, b: np.ndarray) -> float:
    denom = int(a.sum()) + int(b.sum())
    if denom == 0:
        return 0.0
    return float(2 * int((a & b).sum()) / denom)


def _load_native_digits_2x() -> Optional[dict[int, tuple[np.ndarray, np.ndarray]]]:
    global _NATIVE_DIGITS_2X_CACHE, _NATIVE_DIGITS_LOADED
    if _NATIVE_DIGITS_LOADED:
        return _NATIVE_DIGITS_2X_CACHE
    _NATIVE_DIGITS_LOADED = True
    if not DIGITS_2X_PATH.exists():
        _NATIVE_DIGITS_2X_CACHE = None
        return None
    raw = json.loads(DIGITS_2X_PATH.read_text(encoding="utf-8"))
    loaded: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for k, v in raw.items():
        mask = np.array([[int(ch) for ch in row] for row in v["mask"]], dtype=bool)
        gray = np.array(v["gray"], dtype=float) / 255.0
        centered = gray - float(gray.mean())
        norm_g = float(np.linalg.norm(centered))
        unit = (centered / norm_g) if norm_g > 1e-6 else np.zeros_like(centered)
        loaded[int(k)] = (mask, unit)
    _NATIVE_DIGITS_2X_CACHE = loaded
    return _NATIVE_DIGITS_2X_CACHE


def _ncc_score(obs_gray: np.ndarray, tpl_unit: np.ndarray) -> float:
    x = obs_gray - float(obs_gray.mean())
    norm_x = float(np.linalg.norm(x))
    if norm_x < 1e-6:
        return 0.0
    return max(0.0, float((x * tpl_unit).sum()) / norm_x)


def _digit_hybrid_score(
    obs_gray: np.ndarray,
    obs_bin: np.ndarray,
    digit: int,
    native_digits: dict[int, tuple[np.ndarray, np.ndarray]],
) -> float:
    mask, unit = native_digits[digit]
    return 0.30 * _dice_bool(obs_bin, mask) + 0.70 * _ncc_score(obs_gray, unit)


def _extract_box_canvas_2x(
    rgb_1610: np.ndarray,
    cfg: CalibrationConfig,
    raw_img: Optional[Image.Image] = None,
) -> tuple[np.ndarray, str]:
    """Crop padded box-title region at highest available resolution and resize to 2x norm canvas."""
    x0, y0, _x1, y1 = cfg.box_title_zone
    nx0 = x0 - _BOX_PAD_L
    ny0 = y0 - _BOX_PAD_T
    nx1 = x0 + 15 + _BOX_PAD_R
    ny1 = y1 + _BOX_PAD_B
    if raw_img is not None:
        w, h = raw_img.size
        sx = w / float(cfg.norm_width)
        sy = h / float(cfg.norm_height)
        cx0 = max(0, int(round(nx0 * sx)))
        cy0 = max(0, int(round(ny0 * sy)))
        cx1 = min(w, int(round(nx1 * sx)))
        cy1 = min(h, int(round(ny1 * sy)))
        if cx1 > cx0 and cy1 > cy0:
            crop = raw_img.crop((cx0, cy0, cx1, cy1)).convert("L")
            resized = crop.resize((_BOX_CANVAS_W, _BOX_CANVAS_H), Image.Resampling.BILINEAR)
            return np.asarray(resized, dtype=float), "native"
    # Fallback: extract padded patch from normalized 1610x1006 array
    H, W = rgb_1610.shape[:2]
    src_h = ny1 - ny0
    src_w = nx1 - nx0
    buf = np.zeros((src_h, src_w), dtype=float)
    sx0, sy0 = max(0, nx0), max(0, ny0)
    sx1, sy1 = min(W, nx1), min(H, ny1)
    if sx1 > sx0 and sy1 > sy0:
        buf[sy0 - ny0 : sy1 - ny0, sx0 - nx0 : sx1 - nx0] = rgb_1610[sy0:sy1, sx0:sx1].astype(float).mean(axis=2)
    pil = Image.fromarray(np.clip(buf, 0, 255).astype(np.uint8), mode="L")
    resized = pil.resize((_BOX_CANVAS_W, _BOX_CANVAS_H), Image.Resampling.BILINEAR)
    return np.asarray(resized, dtype=float), "norm1610"


def _best_mask_score(obs_patch: np.ndarray, variants: list[np.ndarray]) -> float:
    return max((_dice_bool(obs_patch, tpl) for tpl in variants), default=0.0)


def recognize_box(
    rgb_1610: np.ndarray,
    cfg: CalibrationConfig,
    raw_img: Optional[Image.Image] = None,
) -> dict[str, Any]:
    hi_gray, source = _extract_box_canvas_2x(rgb_1610, cfg, raw_img=raw_img)
    obs_hi = hi_gray > cfg.box_ocr_gray_threshold

    base_x = _BOX_PAD_L * _BOX_SCALE  # 6
    base_y = _BOX_PAD_T * _BOX_SCALE  # 4
    digit_h = 9 * _BOX_SCALE          # 18
    digit_w = 7 * _BOX_SCALE          # 14
    ones_off_x = 8 * _BOX_SCALE       # 16
    row_top_off = 5 * _BOX_SCALE      # 10

    native_digits = _load_native_digits_2x()
    dtpls = _get_digit_templates_2x() if native_digits is None else None
    tpls = _load_templates()

    # Estimate vertical alignment (best_dy) and horizontal shift (best_dx) from the left digit (1..9),
    # then check the right slot at that exact alignment to distinguish "1..9 + 号" vs 2-digit numbers.
    # "号" has its top horizontal box in hi rows [8, 13) above the digit baseline; digits start at hi row 14.
    est_score = -1.0
    est_dx = 0
    est_dy = 0
    for dy_e in (0, -1, 1, -2, 2):
        oy_e = base_y + row_top_off + dy_e
        for dx_e in (0, -1, 1, -2, 2):
            ox_e = base_x + dx_e
            patch_e = obs_hi[oy_e : oy_e + digit_h, ox_e : ox_e + digit_w]
            if native_digits is not None:
                patch_eg = hi_gray[oy_e : oy_e + digit_h, ox_e : ox_e + digit_w]
                for d_e in range(1, 10):
                    if d_e not in native_digits:
                        continue
                    s_e = _digit_hybrid_score(patch_eg, patch_e, d_e, native_digits) - 0.004 * (abs(dx_e) + abs(dy_e))
                    if s_e > est_score:
                        est_score = s_e
                        est_dx = dx_e
                        est_dy = dy_e
            else:
                assert dtpls is not None
                for d_e in range(1, 10):
                    s_e = _best_mask_score(patch_e, dtpls["single"].get(d_e, [])) - 0.004 * (abs(dx_e) + abs(dy_e))
                    if s_e > est_score:
                        est_score = s_e
                        est_dx = dx_e
                        est_dy = dy_e

    x0_r = base_x + ones_off_x
    x1_r = base_x + 15 * _BOX_SCALE
    best_right_top = int(obs_hi[base_y + est_dy + 4 : base_y + est_dy + 9, x0_r : x1_r].sum())
    best_right_mid = int(obs_hi[base_y + est_dy + 10 : base_y + est_dy + 28, x0_r : x1_r].sum())
    has_second_digit = (best_right_mid >= 32) and (best_right_top <= 8)

    # Also check right-shifted case (e.g. +1 norm-px = +2 2x-px) where right edge enters col 15..16
    if not has_second_digit and est_dx > 0:
        rx0_s = max(0, x0_r + est_dx)
        rx1_s = min(obs_hi.shape[1], x1_r + est_dx)
        rt_s = int(obs_hi[base_y + est_dy + 4 : base_y + est_dy + 9, rx0_s : rx1_s].sum())
        rm_s = int(obs_hi[base_y + est_dy + 10 : base_y + est_dy + 28, rx0_s : rx1_s].sum())
        if rm_s >= 32 and rt_s <= 8:
            has_second_digit = True
            best_right_top, best_right_mid = rt_s, rm_s

    scores: dict[int, float] = {}
    shifts: dict[int, tuple[int, int]] = {}
    digit_detail: dict[int, tuple[float, float]] = {}

    if not has_second_digit:
        for k in range(1, 10):
            if native_digits is not None and k not in native_digits:
                scores[k] = 0.0
                continue
            variants = dtpls["single"].get(k) if dtpls is not None else None
            if native_digits is None and not variants:
                scores[k] = 0.0
                continue
            best_s = -1.0
            best_raw = 0.0
            best_sh = (0, 0)
            for dy in (0, -1, 1, -2, 2):
                oy = base_y + row_top_off + dy
                for dx in (0, -1, 1, -2, 2):
                    ox = base_x + dx
                    patch = obs_hi[oy : oy + digit_h, ox : ox + digit_w]
                    if native_digits is not None:
                        patch_g = hi_gray[oy : oy + digit_h, ox : ox + digit_w]
                        raw_s = _digit_hybrid_score(patch_g, patch, k, native_digits)
                    else:
                        raw_s = _best_mask_score(patch, variants or [])
                    adj_s = raw_s - 0.004 * (abs(dx) + abs(dy))
                    if adj_s > best_s:
                        best_s = adj_s
                        best_raw = raw_s
                        best_sh = (dx, dy)
            scores[k] = best_raw
            shifts[k] = best_sh
            digit_detail[k] = (best_raw, best_raw)
        for k in range(10, 33):
            scores[k] = 0.0
    else:
        for k in range(1, 10):
            scores[k] = 0.0
        # Precompute best tens match per (dx_t, dy) so ones digit can align independently
        # up to +/-2 (2x-px = +/-1 norm-px) to handle narrow "1" kerning offsets.
        tens_best_by_d: dict[int, tuple[float, int, int]] = {}
        for t in (1, 2, 3):
            variants_t = dtpls["tens"].get(t, []) if dtpls is not None else []
            best_adj = -1.0
            best_raw_t = 0.0
            best_dt = (0, 0)
            for dy in (0, -1, 1, -2, 2):
                oy = base_y + row_top_off + dy
                for dx in (0, -1, 1, -2, 2):
                    ox = base_x + dx
                    patch_t = obs_hi[oy : oy + digit_h, ox : ox + digit_w]
                    if native_digits is not None and t in native_digits:
                        patch_tg = hi_gray[oy : oy + digit_h, ox : ox + digit_w]
                        raw_st = _digit_hybrid_score(patch_tg, patch_t, t, native_digits)
                    else:
                        raw_st = _best_mask_score(patch_t, variants_t)
                    adj_st = raw_st - 0.004 * (abs(dx) + abs(dy))
                    if adj_st > best_adj:
                        best_adj = adj_st
                        best_raw_t = raw_st
                        best_dt = (dx, dy)
            tens_best_by_d[t] = (best_raw_t, best_dt[0], best_dt[1])

        # Precompute best ones match per (o, dx_o, dy_o)
        ones_scores_at: dict[tuple[int, int, int], float] = {}
        for o in range(10):
            variants_o = dtpls["ones"].get(o, []) if dtpls is not None else []
            for dy_o in (-2, -1, 0, 1, 2):
                oy = base_y + row_top_off + dy_o
                for dx_o in (-5, -4, -3, -2, -1, 0, 1, 2, 3, 4, 5):
                    ox = base_x + ones_off_x + dx_o
                    if ox < 0 or ox + digit_w > obs_hi.shape[1] or oy < 0 or oy + digit_h > obs_hi.shape[0]:
                        continue
                    patch_o = obs_hi[oy : oy + digit_h, ox : ox + digit_w]
                    if native_digits is not None and o in native_digits:
                        patch_og = hi_gray[oy : oy + digit_h, ox : ox + digit_w]
                        ones_scores_at[(o, dx_o, dy_o)] = _digit_hybrid_score(patch_og, patch_o, o, native_digits)
                    else:
                        ones_scores_at[(o, dx_o, dy_o)] = _best_mask_score(patch_o, variants_o)

        for k in range(10, 33):
            if k not in tpls:
                scores[k] = 0.0
                continue
            t, o = k // 10, k % 10
            best_t, bdx_t, bdy_t = tens_best_by_d[t]
            # Evaluate ones around tens alignment with +/-3 2x-px kerning freedom & +/-1 vertical
            # using a small relative-shift penalty so wrong digits cannot drift to steal overlap.
            best_o_adj = -1.0
            best_o_raw = 0.0
            best_dx_o = bdx_t
            for dy_o in range(max(-2, bdy_t - 1), min(2, bdy_t + 1) + 1):
                for dx_o in range(bdx_t - 3, bdx_t + 4):
                    raw_so = ones_scores_at.get((o, dx_o, dy_o), 0.0)
                    adj_so = raw_so - 0.008 * (abs(dx_o - bdx_t) + abs(dy_o - bdy_t))
                    if adj_so > best_o_adj:
                        best_o_adj = adj_so
                        best_o_raw = raw_so
                        best_dx_o = dx_o
            # Weight ones digit higher (0.65) so shared tens digits ("1"/"2") never dilute
            # 15 vs 16, 10 vs 18, or 28 vs 29 margins.
            combined = 0.35 * best_t + 0.65 * best_o_raw
            scores[k] = combined
            shifts[k] = (bdx_t, bdy_t) if best_dx_o == bdx_t else (best_dx_o, bdy_t)
            digit_detail[k] = (best_t, best_o_raw)

    order = sorted(scores.items(), key=lambda kv: -kv[1])
    best, best_score = order[0]
    second_cand, second_score = order[1]
    margin = best_score - second_score
    accepted = best_score >= cfg.box_ocr_min_score and margin >= cfg.box_ocr_min_margin
    best_t_s, best_o_s = digit_detail.get(best, (0.0, 0.0))
    return {
        "box": best if accepted else None,
        "best_candidate": best,
        "best_score": round(best_score, 4),
        "second_candidate": second_cand,
        "second_score": round(second_score, 4),
        "margin": round(margin, 4),
        "has_second_digit": has_second_digit,
        "right_top": best_right_top,
        "right_mid": best_right_mid,
        "tens_score": round(best_t_s, 4),
        "ones_score": round(best_o_s, 4),
        "best_shift": list(shifts.get(best, (0, 0))),
        "source": source,
    }


def format_box_diag(obs: dict[str, Any]) -> str:
    """Format concise human-readable diagnostic info for BOX_UNVERIFIED / BOX_MISMATCH."""
    parts = [
        f"best_candidate={obs.get('best_candidate')}",
        f"best_score={obs.get('best_score')}",
        f"second_candidate={obs.get('second_candidate')}",
        f"second_score={obs.get('second_score')}",
        f"margin={obs.get('margin')}",
        f"has_second_digit={obs.get('has_second_digit')}",
    ]
    if "tens_score" in obs or "ones_score" in obs:
        parts.append(f"t/o={obs.get('tens_score')}/{obs.get('ones_score')}")
    if "best_shift" in obs:
        parts.append(f"shift={obs.get('best_shift')}")
    if "source" in obs:
        parts.append(f"src={obs.get('source')}")
    return ", ".join(parts)


def make_box_title_crop(raw_img: Image.Image, cfg: CalibrationConfig, zoom: int = 4) -> Image.Image:
    """Crop a clear zoomed diagnostic image of the Palbox title number + '号盒' area."""
    w, h = raw_img.size
    sx = w / float(cfg.norm_width)
    sy = h / float(cfg.norm_height)
    x0, y0, _x1, y1 = cfg.box_title_zone
    cx0 = max(0, int(round((x0 - 4) * sx)))
    cy0 = max(0, int(round((y0 - 4) * sy)))
    cx1 = min(w, int(round((x0 + 48) * sx)))
    cy1 = min(h, int(round((y1 + 4) * sy)))
    crop = raw_img.crop((cx0, cy0, cx1, cy1)).convert("RGB")
    if zoom > 1:
        crop = crop.resize((crop.width * zoom, crop.height * zoom), Image.Resampling.NEAREST)
    return crop


def check_hover_ring(rgb_1610: np.ndarray, row: int, col: int, cfg: CalibrationConfig) -> tuple[bool, int]:
    ex, ey = cfg.cell_center_norm(row, col)
    y0, y1 = max(0, ey - 45), min(rgb_1610.shape[0], ey + 46)
    x0, x1 = max(0, ex - 45), min(rgb_1610.shape[1], ex + 46)
    roi = rgb_1610[y0:y1, x0:x1].astype(int)
    R = roi[:, :, 0]
    G = roi[:, :, 1]
    B = roi[:, :, 2]
    cyan = (B > 200) & (G > 120) & (R < 90)
    count = int(cyan.sum())
    return count >= cfg.cyan_hover_pixels_min, count


def right_panel_thumb(rgb_1610: np.ndarray, cfg: CalibrationConfig) -> np.ndarray:
    """Return a BOX-downsampled (48x32) uint8 grayscale thumbnail of right_detail_zone."""
    rx0, ry0, rx1, ry1 = cfg.right_detail_zone
    reg = rgb_1610[ry0:ry1, rx0:rx1].astype(float).mean(axis=2)
    gray_u8 = np.clip(reg, 0, 255).astype(np.uint8)
    small = Image.fromarray(gray_u8).resize((32, 48), Image.Resampling.BOX)
    return np.asarray(small, dtype=np.uint8)


def check_right_panel(rgb_1610: np.ndarray, cfg: CalibrationConfig) -> tuple[bool, str, int]:
    rx0, ry0, rx1, ry1 = cfg.right_detail_zone
    reg = rgb_1610[ry0:ry1, rx0:rx1].astype(float).mean(axis=2)
    bright = int((reg > 150).sum())
    gray_u8 = np.clip(reg, 0, 255).astype(np.uint8)
    small = Image.fromarray(gray_u8).resize((32, 48), Image.Resampling.BOX)
    quant = (np.asarray(small, dtype=np.uint8) // 32).astype(np.uint8)
    digest = hashlib.sha256(quant.tobytes()).hexdigest()[:24]
    return bright >= cfg.right_detail_bright_pixels_min, digest, bright


def _largest_component_bbox(mask: np.ndarray) -> tuple[int, Optional[tuple[int, int, int, int]]]:
    """Find largest 4-connected foreground component in a small binary mask."""
    h, w = mask.shape
    visited = np.zeros((h, w), dtype=bool)
    best_count = 0
    best_bbox: Optional[tuple[int, int, int, int]] = None
    for y in range(h):
        for x in range(w):
            if mask[y, x] and not visited[y, x]:
                q = deque([(y, x)])
                visited[y, x] = True
                cnt = 0
                y0 = y1 = y
                x0 = x1 = x
                while q:
                    cy, cx = q.popleft()
                    cnt += 1
                    if cy < y0:
                        y0 = cy
                    if cy > y1:
                        y1 = cy
                    if cx < x0:
                        x0 = cx
                    if cx > x1:
                        x1 = cx
                    if cy > 0 and mask[cy - 1, cx] and not visited[cy - 1, cx]:
                        visited[cy - 1, cx] = True
                        q.append((cy - 1, cx))
                    if cy + 1 < h and mask[cy + 1, cx] and not visited[cy + 1, cx]:
                        visited[cy + 1, cx] = True
                        q.append((cy + 1, cx))
                    if cx > 0 and mask[cy, cx - 1] and not visited[cy, cx - 1]:
                        visited[cy, cx - 1] = True
                        q.append((cy, cx - 1))
                    if cx + 1 < w and mask[cy, cx + 1] and not visited[cy, cx + 1]:
                        visited[cy, cx + 1] = True
                        q.append((cy, cx + 1))
                if cnt > best_count:
                    best_count = cnt
                    best_bbox = (y0, y1, x0, x1)
    return best_count, best_bbox


def detect_detail_lock_level(
    im_rgb: Image.Image,
    cfg: CalibrationConfig,
    arr_1610: Optional[np.ndarray] = None,
) -> dict[str, Any]:
    """Detect exact favorite lock level (0/1/2/3) gated by independent PAL STATUS anchors."""
    w, h = im_rgb.size
    sx = w / float(cfg.norm_width)
    sy = h / float(cfg.norm_height)
    if arr_1610 is None:
        arr_1610 = np.asarray(im_rgb.resize((cfg.norm_width, cfg.norm_height), Image.Resampling.BILINEAR))

    x0, y0, x1, y1 = cfg.lock_detail_zone
    hash_crop = arr_1610[y0:y1, x0:x1].astype(float)
    quant = (hash_crop.mean(axis=2) // 32).astype(np.uint8)
    lock_hash = hashlib.sha256(quant.tobytes()).hexdigest()[:20]

    box_detected = recognize_box(arr_1610, cfg)["box"]

    # Independent PAL STATUS anchors: cyan IV icons + green HP bar / orange hunger bar
    iv_reg = arr_1610[240:328, 1035:1080].astype(int)
    iv_cyan = int(((iv_reg[:, :, 2] > 165) & (iv_reg[:, :, 1] > 135) & (iv_reg[:, :, 0] < 165)).sum())
    hp_reg = arr_1610[215:255, 1160:1475].astype(int)
    hp_green = int(((hp_reg[:, :, 1] > 135) & (hp_reg[:, :, 0] < 105) & (hp_reg[:, :, 2] < 135)).sum())
    hg_reg = arr_1610[245:285, 1160:1475].astype(int)
    hg_orange = int(
        ((hg_reg[:, :, 0] > 165) & (hg_reg[:, :, 1] > 75) & (hg_reg[:, :, 1] < 175) & (hg_reg[:, :, 2] < 85)).sum()
    )
    anchors_ok = (iv_cyan >= 50) and (hp_green >= 150 or hg_orange >= 150)

    if box_detected is not None or not anchors_ok:
        return {
            "in_detail_screen": False,
            "lock_level": -1,
            "yellow_pixels": 0,
            "grey_pixels": 0,
            "dark_bars": 0,
            "is_yellow": False,
            "lock_hash": lock_hash,
            "anchors_ok": anchors_ok,
        }

    # Wider vertical window tolerates +/-8px shifts; connected-component isolation drops text below
    rx0 = max(0, int(round((x0 + 10) * sx)))
    ry0 = max(0, int(round((y0 + 10) * sy)))
    rx1 = min(w, int(round((x1 - 8) * sx)))
    ry1 = min(h, int(round((y0 + 60) * sy)))
    crop = np.asarray(im_rgb.crop((rx0, ry0, rx1, ry1)))
    R = crop[:, :, 0].astype(int)
    G = crop[:, :, 1].astype(int)
    B = crop[:, :, 2].astype(int)

    yellow = (R > 165) & (G > 115) & (B < 100)
    grey = (
        (R >= 60)
        & (R <= 145)
        & (G >= 70)
        & (G <= 155)
        & (B >= 75)
        & (B <= 165)
        & (np.abs(R - G) <= 25)
        & (np.abs(G - B) <= 25)
    )
    yellow_px = int(yellow.sum())
    grey_px = int(grey.sum())
    min_yellow = max(30, int(round(80 * sx * sy)))
    min_grey = max(50, int(round(120 * sx * sy)))

    bars = 0
    in_detail_screen = True
    lock_level = -1

    y_cnt, y_box = _largest_component_bbox(yellow)
    if y_cnt >= min_yellow and y_box is not None:
        py0, py1, px0, px1 = y_box
        ph = py1 - py0 + 1
        pw = px1 - px0 + 1
        norm_pw, norm_ph = pw / sx, ph / sy
        if 13.0 <= norm_pw <= 28.0 and 15.0 <= norm_ph <= 30.0:
            by0 = py0 + int(round(ph * 0.54))
            by1 = max(by0 + 1, py0 + int(round(ph * 0.80)))
            bx0 = px0 + int(round(pw * 0.14))
            bx1 = max(bx0 + 1, px0 + int(round(pw * 0.86)))
            band = crop[by0:by1, bx0:bx1]
            col_mean = band.mean(axis=2).mean(axis=0)
            thr = min(145.0, float(col_mean.max()) - 25.0)
            dark = col_mean < thr
            in_run = False
            for d in dark:
                if d and not in_run:
                    bars += 1
                    in_run = True
                elif not d and in_run:
                    in_run = False
            lock_level = bars if bars in (1, 2, 3) else -1
    else:
        g_cnt, g_box = _largest_component_bbox(grey)
        if g_cnt >= min_grey and g_box is not None:
            py0, py1, px0, px1 = g_box
            norm_pw = (px1 - px0 + 1) / sx
            norm_ph = (py1 - py0 + 1) / sy
            if 13.0 <= norm_pw <= 28.0 and 15.0 <= norm_ph <= 30.0:
                lock_level = 0

    return {
        "in_detail_screen": in_detail_screen,
        "lock_level": lock_level,
        "yellow_pixels": yellow_px,
        "grey_pixels": grey_px,
        "dark_bars": bars,
        "is_yellow": lock_level > 0,
        "lock_hash": lock_hash,
        "anchors_ok": anchors_ok,
    }


def check_detail_lock(rgb_1610: np.ndarray, cfg: CalibrationConfig) -> dict[str, Any]:
    return detect_detail_lock_level(Image.fromarray(rgb_1610), cfg, arr_1610=rgb_1610)


def make_compact_evidence_card(raw_img: Image.Image, cfg: CalibrationConfig) -> Image.Image:
    """Crop species, passives, and lock+IV regions from PAL STATUS into a compact RGB card."""
    w, h = raw_img.size
    sx = w / float(cfg.norm_width)
    sy = h / float(cfg.norm_height)

    def _crop_norm(box: tuple[int, int, int, int]) -> Image.Image:
        nx0, ny0, nx1, ny1 = box
        cx0 = max(0, int(round(nx0 * sx)))
        cy0 = max(0, int(round(ny0 * sy)))
        cx1 = min(w, int(round(nx1 * sx)))
        cy1 = min(h, int(round(ny1 * sy)))
        return raw_img.crop((cx0, cy0, cx1, cy1)).resize((nx1 - nx0, ny1 - ny0), Image.Resampling.BILINEAR)

    species_crop = _crop_norm((120, 150, 660, 265))   # 540x115
    passives_crop = _crop_norm((120, 710, 585, 815))  # 465x105
    lock_iv_crop = _crop_norm((1020, 155, 1185, 325)) # 165x170

    card = Image.new("RGB", (729, 244), (15, 23, 42))
    card.paste(species_crop, (8, 8))
    card.paste(passives_crop, (8, 131))
    card.paste(lock_iv_crop, (556, 8))
    return card


_TOOL_EVIDENCE_RE = re.compile(
    r"^(?:B\d{2}-R\d{2}-C\d{2}_(?:before|after_\d+)|error_[\w\-]+)\.(?:jpg|png)$",
    re.IGNORECASE,
)


def _is_tool_evidence_file(p: Path, keep_errors: bool = False) -> bool:
    if not p.is_file():
        return False
    if not _TOOL_EVIDENCE_RE.match(p.name):
        return False
    if keep_errors and p.name.lower().startswith("error_"):
        return False
    return True


def clear_evidence_dir(evidence_dir: Path, keep_errors: bool = True) -> tuple[int, int]:
    """Remove only tool-generated evidence images inside evidence_dir (optionally keeping error_*.png)."""
    if not evidence_dir.exists() or not evidence_dir.is_dir():
        return 0, 0
    removed = 0
    freed = 0
    for p in evidence_dir.iterdir():
        if _is_tool_evidence_file(p, keep_errors=keep_errors):
            try:
                size = p.stat().st_size
                p.unlink()
                removed += 1
                freed += size
            except OSError:
                pass
    return removed, freed


def scan_evidence_stats(output_root: Path) -> tuple[int, int, list[Path]]:
    """Find only tool-generated evidence images under output/*/evidence/* and output/calibration_check.png."""
    if not output_root.exists():
        return 0, 0, []
    paths: list[Path] = []
    total_bytes = 0
    for ev_dir in output_root.glob("*/evidence"):
        if ev_dir.is_dir():
            for p in ev_dir.iterdir():
                if _is_tool_evidence_file(p, keep_errors=False):
                    try:
                        total_bytes += p.stat().st_size
                        paths.append(p)
                    except OSError:
                        pass
    cal_path = output_root / "calibration_check.png"
    if cal_path.is_file():
        try:
            total_bytes += cal_path.stat().st_size
            paths.append(cal_path)
        except OSError:
            pass
    return len(paths), total_bytes, paths


def capture_window_rgb_1610(win: WindowInfo, cfg: CalibrationConfig) -> tuple[Image.Image, np.ndarray]:
    if win.is_minimized or win.client_w <= 0 or win.client_h <= 0:
        raise ScreenerError("WINDOW_MINIMIZED", "《幻兽帕鲁》窗口处于最小化状态，无法截图。")
    region = (win.client_left, win.client_top, win.client_left + win.client_w, win.client_top + win.client_h)
    img: Optional[Image.Image] = None
    try:
        import mss

        with mss.mss() as sct:
            mon = {
                "left": win.client_left,
                "top": win.client_top,
                "width": win.client_w,
                "height": win.client_h,
            }
            shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    except Exception:
        img = ImageGrab.grab(bbox=region).convert("RGB")

    norm_img = img.resize((cfg.norm_width, cfg.norm_height), Image.Resampling.BILINEAR)
    return img, np.asarray(norm_img)


class LocalVisionDriver:
    """Real local screen-capture & pixel-probe driver (no LLM)."""

    def __init__(self, cfg: Optional[CalibrationConfig] = None):
        self.cfg = cfg or load_calibration()

    def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]:
        raw_img, arr = capture_window_rgb_1610(win, self.cfg)
        box_info = recognize_box(arr, self.cfg, raw_img=raw_img)
        visible, fp, bright = check_right_panel(arr, self.cfg)
        out: dict[str, Any] = {
            **box_info,
            "details_visible": visible,
            "detail_fingerprint": fp,
            "detail_bright_pixels": bright,
            "detail_thumb": right_panel_thumb(arr, self.cfg),
        }
        if expected_cell is not None:
            r, c = expected_cell
            hover_ok, cyan_px = check_hover_ring(arr, r, c, self.cfg)
            out["hover_ring"] = hover_ok
            out["cyan_pixels"] = cyan_px
        return out

    def probe_detail_lock(self, win: WindowInfo) -> dict[str, Any]:
        raw_img, arr = capture_window_rgb_1610(win, self.cfg)
        return detect_detail_lock_level(raw_img, self.cfg, arr_1610=arr)

    def save_screenshot(self, win: WindowInfo, dest: Path) -> Path:
        raw_img, _arr = capture_window_rgb_1610(win, self.cfg)
        dest.parent.mkdir(parents=True, exist_ok=True)
        raw_img.save(dest)
        return dest

    def save_box_crop(self, win: WindowInfo, dest: Path, zoom: int = 4) -> Path:
        raw_img, _arr = capture_window_rgb_1610(win, self.cfg)
        crop = make_box_title_crop(raw_img, self.cfg, zoom=zoom)
        dest.parent.mkdir(parents=True, exist_ok=True)
        crop.save(dest)
        return dest

    def save_evidence_compact(self, win: WindowInfo, dest: Path) -> Path:
        raw_img, _arr = capture_window_rgb_1610(win, self.cfg)
        card = make_compact_evidence_card(raw_img, self.cfg)
        dest.parent.mkdir(parents=True, exist_ok=True)
        card.save(dest, format="JPEG", quality=85, optimize=True)
        return dest


@dataclass
class CalibrationReport:
    window_found: bool
    window_title: str
    client_size: list[int]
    is_minimized: bool
    is_foreground: bool
    aspect_ratio_ok: bool
    detected_box: Optional[int]
    best_candidate: Optional[int]
    best_score: float
    margin: float
    details_visible: bool
    preview_path: str
    note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def calibrate_live(out_path: Path | str, cfg: Optional[CalibrationConfig] = None) -> CalibrationReport:
    """Strictly read-only live calibration check. Sends ZERO mouse/keyboard input."""
    c = cfg or load_calibration()
    win = find_palworld_window()
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    if win is None:
        return CalibrationReport(
            window_found=False,
            window_title="",
            client_size=[0, 0],
            is_minimized=False,
            is_foreground=False,
            aspect_ratio_ok=False,
            detected_box=None,
            best_candidate=None,
            best_score=0.0,
            margin=0.0,
            details_visible=False,
            preview_path="",
            note="未找到《幻兽帕鲁》窗口，请先打开游戏。",
        )

    target_ratio = c.norm_width / c.norm_height
    cur_ratio = win.client_w / max(1, win.client_h)
    ratio_ok = abs(cur_ratio - target_ratio) < 0.03

    if win.is_minimized:
        return CalibrationReport(
            window_found=True,
            window_title=win.title,
            client_size=[win.client_w, win.client_h],
            is_minimized=True,
            is_foreground=win.is_foreground,
            aspect_ratio_ok=ratio_ok,
            detected_box=None,
            best_candidate=None,
            best_score=0.0,
            margin=0.0,
            details_visible=False,
            preview_path="",
            note="已找到窗口，但游戏当前处于最小化状态；请打开帕鲁终端后重试。",
        )

    raw_img, arr = capture_window_rgb_1610(win, c)
    box_info = recognize_box(arr, c, raw_img=raw_img)
    visible, _fp, _bright = check_right_panel(arr, c)

    # Draw calibration overlay onto normalized 1610x1006 preview
    preview = Image.fromarray(arr)
    draw = ImageDraw.Draw(preview)
    for r in range(1, c.rows + 1):
        for col in range(1, c.cols + 1):
            cx, cy = c.cell_center_norm(r, col)
            draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), outline=(56, 189, 248), width=2)
    draw.rectangle(c.box_title_zone, outline=(250, 204, 21), width=2)
    draw.rectangle(c.right_detail_zone, outline=(74, 222, 128), width=2)
    draw.rectangle(c.lock_detail_zone, outline=(244, 114, 182), width=2)
    lx, ly = c.favorite_lock_detail
    draw.ellipse((lx - 6, ly - 6, lx + 6, ly + 6), outline=(244, 63, 94), width=2)
    preview.save(out)

    if not ratio_ok:
        note = (
            f"窗口宽高比不匹配（当前 {win.client_w}×{win.client_h}，比例 {cur_ratio:.3f}，期望约 {target_ratio:.3f}）。"
            "搜索、筛选、盒位图与报告导出支持全分辨率；自动加锁功能当前仅适配 16:10 分辨率窗口（如 2560×1600、1920×1200、1280×800），16:9 适配将在后续版本更新。"
        )
    elif box_info["box"] is not None:
        note = (
            f"校准成功！识别到当前为第 {box_info['box']} 盒"
            f"（置信度 {box_info['best_score']:.3f}，分差 {box_info['margin']:.3f}，比例匹配）。"
        )
    else:
        note = (
            f"窗口已捕获（{win.client_w}×{win.client_h}，比例匹配），但当前画面未识别到帕鲁终端盒号"
            f"（{format_box_diag(box_info)}）。"
            "如果游戏目前未打开帕鲁终端界面，这是正常的；打开终端后再点一次校准检测即可。"
        )
    return CalibrationReport(
        window_found=True,
        window_title=win.title,
        client_size=[win.client_w, win.client_h],
        is_minimized=False,
        is_foreground=win.is_foreground,
        aspect_ratio_ok=ratio_ok,
        detected_box=box_info["box"],
        best_candidate=box_info["best_candidate"],
        best_score=box_info["best_score"],
        margin=box_info["margin"],
        details_visible=visible,
        preview_path=str(out),
        note=note,
    )
