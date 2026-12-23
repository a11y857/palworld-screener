"""Export ScreeningResult to JSON, CSV (UTF-8-SIG), dry-run lock plan, and offline visual HTML report."""
from __future__ import annotations

import csv
import html
import json
import os
from pathlib import Path
from typing import Any

from pal_screener.models import PalRecord, PassiveInfo, ScreeningResult

TIER_LABELS = {
    "rainbow": "彩",
    "gold": "金",
    "white": "白",
    "red": "红",
    "unknown": "?",
}
LOCK_LABELS = {0: "未锁", 1: "I", 2: "II", 3: "III"}


def _write_text_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding=encoding)
    os.replace(tmp, path)


def _format_passives(passives: list[PassiveInfo]) -> str:
    return " | ".join(p.name_zh for p in passives)


def _passive_badges_html(passives: list[PassiveInfo]) -> str:
    if not passives:
        return '<span class="muted">无</span>'
    parts = []
    for p in passives:
        tier = p.tier if p.tier in ("rainbow", "gold", "white", "red") else "unknown"
        title = html.escape(f"{p.id} ({TIER_LABELS.get(tier, '?')}) {p.effect_zh}".strip())
        parts.append(f'<span class="badge tier-{tier}" title="{title}">{html.escape(p.name_zh)}</span>')
    return " ".join(parts)


def _build_box_grids_html(result: ScreeningResult) -> str:
    sel_by_id = {x.pal.instance_id: x for x in result.selected}
    flag_by_id = {x.pal.instance_id: x for x in result.special_flagged}
    in_scope_ids = {p.instance_id for p in result.all_scope_pals}
    source_pals = result.box_occupancy_pals if result.box_occupancy_pals else result.all_scope_pals
    pals_by_box: dict[int, dict[tuple[int, int], PalRecord]] = {}
    for p in source_pals:
        pals_by_box.setdefault(p.box, {})[(p.row, p.col)] = p

    boxes = sorted(set(result.spec.boxes or pals_by_box.keys()))
    if not boxes:
        return '<p class="muted">当前范围内无帕鲁。</p>'

    cards: list[str] = []
    for b in boxes:
        grid = pals_by_box.get(b, {})
        cells: list[str] = []
        for r in range(1, 6):
            for c in range(1, 7):
                p = grid.get((r, c))
                if p is None:
                    cells.append(f'<div class="cell empty"><span class="pos">R{r}C{c}</span></div>')
                    continue
                lock_txt = LOCK_LABELS.get(p.favorite_level, str(p.favorite_level))
                lock_display = "未收藏" if p.favorite_level == 0 else f"锁{lock_txt}"
                if p.instance_id not in in_scope_ids:
                    tip = (
                        f"B{b:02d}-R{r}C{c} {p.species_zh} [范围外]\n"
                        f"三维: {p.hp_iv}/{p.atk_iv}/{p.def_iv} | {lock_display}"
                    )
                    cells.append(
                        f'<div class="cell out-of-scope" title="{html.escape(tip)}">'
                        f'<div class="cell-top"><span class="pos">R{r}C{c}</span>'
                        f'<span class="tag-muted">范围外</span></div>'
                        f'<div class="iv muted">{p.hp_iv}/{p.atk_iv}/{p.def_iv}</div>'
                        f'<div class="meta-line">{html.escape(p.species_zh[:4])} · {html.escape(lock_display)}</div>'
                        f'</div>'
                    )
                    continue
                sel = sel_by_id.get(p.instance_id)
                flg = flag_by_id.get(p.instance_id)
                classes = ["cell", "occupied"]
                tag = ""
                if sel and sel.pal.is_alpha:
                    classes.append("sel-alpha")
                    tag = f"#{sel.rank} 首"
                elif sel:
                    classes.append("sel")
                    tag = f"#{sel.rank}"
                if flg:
                    classes.append("flagged")
                    if not tag:
                        tag = "彩★"
                    else:
                        tag += " 彩"
                tip = (
                    f"B{b:02d}-R{r}C{c} {p.species_zh}"
                    f"{' [首领]' if p.is_alpha else ''} Lv{p.level}\n"
                    f"三维: {p.hp_iv}/{p.atk_iv}/{p.def_iv} | {lock_display}\n"
                    f"词条: {_format_passives(p.passives) or '无'}"
                )
                cells.append(
                    f'<div class="{" ".join(classes)}" title="{html.escape(tip)}">'
                    f'<div class="cell-top"><span class="pos">R{r}C{c}</span>'
                    f'<span class="tag">{html.escape(tag)}</span></div>'
                    f'<div class="iv">{p.hp_iv}/{p.atk_iv}/{p.def_iv}</div>'
                    f'<div class="meta-line">{html.escape(p.species_zh[:4])} · {html.escape(lock_display)}</div>'
                    f'</div>'
                )
        cards.append(
            f'<section class="box-card"><h3>第 {b} 盒</h3>'
            f'<div class="box-grid">{"".join(cells)}</div></section>'
        )
    return "".join(cards)


def build_html_report(result: ScreeningResult) -> str:
    s = result.to_dict()["summary"]
    spec = result.spec
    meta = result.meta

    sel_rows = []
    for x in result.selected:
        p = x.pal
        special_html = _passive_badges_html(x.special_traits) if x.special_traits else '<span class="muted">-</span>'
        alpha_badge = '<span class="badge alpha">首领</span>' if p.is_alpha else '<span class="muted">普通</span>'
        lock_txt = LOCK_LABELS.get(p.favorite_level, str(p.favorite_level))
        tgt_txt = LOCK_LABELS.get(x.target_lock, "-") if x.target_lock is not None else "-"
        clicks_txt = f"{x.clicks_needed} 下" if x.target_lock is not None else "-"
        sel_rows.append(
            "<tr>"
            f"<td><b>{x.rank}</b></td>"
            f"<td>{html.escape(x.group)}</td>"
            f"<td><code>B{p.box:02d}-R{p.row:02d}-C{p.col:02d}</code></td>"
            f"<td>{html.escape(p.species_zh)}</td>"
            f"<td>{alpha_badge}</td>"
            f"<td>{p.level}</td>"
            f"<td><b>{p.hp_iv}</b> / <b>{p.atk_iv}</b> / <b>{p.def_iv}</b></td>"
            f"<td>{html.escape(x.score)}</td>"
            f"<td>{html.escape(lock_txt)}</td>"
            f"<td>{html.escape(tgt_txt)}</td>"
            f"<td>{html.escape(clicks_txt)}</td>"
            f"<td>{_passive_badges_html(p.passives)}</td>"
            f"<td>{special_html}</td>"
            "</tr>"
        )

    flag_rows = []
    for f in result.special_flagged:
        p = f.pal
        alpha_badge = '<span class="badge alpha">首领</span>' if p.is_alpha else '<span class="muted">普通</span>'
        in_sel = f"已入选 (#{f.selected_rank})" if f.in_selected else "未入选"
        lock_txt = LOCK_LABELS.get(p.favorite_level, str(p.favorite_level))
        flag_rows.append(
            "<tr>"
            f"<td><code>B{p.box:02d}-R{p.row:02d}-C{p.col:02d}</code></td>"
            f"<td>{html.escape(p.species_zh)}</td>"
            f"<td>{alpha_badge}</td>"
            f"<td>{p.hp_iv} / {p.atk_iv} / {p.def_iv}</td>"
            f"<td>{html.escape(lock_txt)}</td>"
            f"<td>{_passive_badges_html(f.special_traits)}</td>"
            f"<td>{_passive_badges_html(p.passives)}</td>"
            f"<td>{html.escape(in_sel)}</td>"
            "</tr>"
        )

    box_text = "全部盒子" if spec.boxes is None else f"第 {min(spec.boxes)}~{max(spec.boxes)} 盒（共 {len(spec.boxes)} 盒）"
    species_text = spec.species or "全部物种"
    except_text = "、".join(spec.flag_rainbow_except) if spec.flag_rainbow_except else "无"
    score_mode_labels = {
        "none": "不启用权重（按盒位顺序）",
        "sum": "纯看三维总和",
        "weighted": f"加权评分（生{spec.weights.get('hp', 0.25)}/攻{spec.weights.get('atk', 0.5)}/防{spec.weights.get('def', 0.25)}）",
    }
    score_mode_text = score_mode_labels.get(spec.score_mode, str(spec.score_mode))
    grid_html = _build_box_grids_html(result)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>帕鲁筛选报告 - {html.escape(species_text)}</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155; --text: #f1f5f9;
    --muted: #94a3b8; --accent: #38bdf8; --sel: #166534; --sel-alpha: #b45309;
    --flag: #a855f7;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px; background: var(--bg); color: var(--text);
         font-family: "Microsoft YaHei UI", "Segoe UI", system-ui, sans-serif; line-height: 1.5; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  h2 {{ margin: 28px 0 12px; font-size: 18px; border-left: 4px solid var(--accent); padding-left: 10px; }}
  .subtitle {{ color: var(--muted); font-size: 13px; margin-bottom: 18px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; }}
  .card .num {{ font-size: 26px; font-weight: 700; color: var(--accent); }}
  .card .lbl {{ font-size: 12px; color: var(--muted); }}
  .table-wrap {{ overflow-x: auto; background: var(--card); border: 1px solid var(--border); border-radius: 10px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }}
  th {{ background: #0b1220; position: sticky; top: 0; white-space: nowrap; color: #cbd5e1; }}
  tr:hover td {{ background: rgba(56, 189, 248, 0.08); }}
  code {{ background: #0b1220; padding: 2px 6px; border-radius: 4px; font-size: 12px; }}
  .badge {{ display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 12px; margin: 1px; white-space: nowrap; }}
  .tier-rainbow {{ background: linear-gradient(90deg, #06b6d4, #8b5cf6, #ec4899); color: #fff; font-weight: 600; }}
  .tier-gold {{ background: #b45309; color: #fef3c7; }}
  .tier-white {{ background: #475569; color: #f8fafc; }}
  .tier-red {{ background: #991b1b; color: #fee2e2; }}
  .tier-unknown {{ background: #334155; color: #cbd5e1; }}
  .alpha {{ background: #dc2626; color: #fff; font-weight: 600; }}
  .muted {{ color: var(--muted); }}
  .legend {{ display: flex; gap: 14px; flex-wrap: wrap; font-size: 12px; color: var(--muted); margin-bottom: 12px; }}
  .legend i {{ display: inline-block; width: 14px; height: 14px; border-radius: 3px; vertical-align: middle; margin-right: 4px; }}
  .grids {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 16px; }}
  .box-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px; }}
  .box-card h3 {{ margin: 0 0 8px; font-size: 15px; }}
  .box-grid {{ display: grid; grid-template-columns: repeat(6, 1fr); gap: 5px; }}
  .cell {{ border: 1px solid var(--border); border-radius: 6px; padding: 4px; min-height: 54px; font-size: 11px; background: #0f172a; }}
  .cell.empty {{ opacity: 0.35; }}
  .cell.occupied {{ background: #172033; }}
  .cell.out-of-scope {{ background: #141c2c; border-color: #263248; opacity: 0.65; }}
  .cell.sel {{ background: var(--sel); border-color: #4ade80; }}
  .cell.sel-alpha {{ background: var(--sel-alpha); border-color: #fbbf24; }}
  .cell.flagged {{ box-shadow: inset 0 0 0 2px var(--flag); }}
  .cell-top {{ display: flex; justify-content: space-between; font-size: 10px; color: #e2e8f0; }}
  .tag {{ font-weight: 700; color: #fef08a; }}
  .tag-muted {{ color: #64748b; font-size: 10px; }}
  .iv {{ font-weight: 700; margin-top: 2px; font-size: 11px; }}
  .meta-line {{ color: #cbd5e1; font-size: 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
</style>
</head>
<body>
  <h1>帕鲁批量筛选报告</h1>
  <div class="subtitle">
    范围：{html.escape(box_text)} ｜ 物种：{html.escape(species_text)} ｜
    三维下限：{spec.min_hp}/{spec.min_atk}/{spec.min_def} ｜
    评分：{html.escape(score_mode_text)} ｜
    排除彩色例外：{html.escape(except_text)} ｜
    存档时间：{html.escape(meta.save_mtime_iso)} ｜ 解析耗时：{meta.parse_elapsed_sec:.2f}s
  </div>

  <div class="cards">
    <div class="card"><div class="num">{s['scope_count']}</div><div class="lbl">范围总帕鲁</div></div>
    <div class="card"><div class="num">{s['qualified_count']}</div><div class="lbl">符合条件</div></div>
    <div class="card"><div class="num">{s['selected_count']}</div><div class="lbl">最终入选</div></div>
    <div class="card"><div class="num">{s['selected_alpha_count']}</div><div class="lbl">入选首领</div></div>
    <div class="card"><div class="num">{s['special_flagged_count']}</div><div class="lbl">特殊彩色核验</div></div>
    <div class="card"><div class="num">{s['lock_actions_needing_clicks']}</div><div class="lbl">需加锁只数</div></div>
  </div>

  <h2>入选名单（{len(result.selected)} 只）</h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>排名</th><th>分组</th><th>位置</th><th>物种</th><th>首领</th><th>等级</th>
          <th>三维 (生/攻/防)</th><th>评分</th><th>当前锁</th><th>目标锁</th><th>需点</th><th>全部被动词条</th><th>额外标记词条</th>
        </tr>
      </thead>
      <tbody>
        {"".join(sel_rows) if sel_rows else '<tr><td colspan="13" class="muted">没有符合条件的帕鲁</td></tr>'}
      </tbody>
    </table>
  </div>

  <h2>额外彩色词条核验（共 {len(result.special_flagged)} 只，排除：{html.escape(except_text)}）</h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>位置</th><th>物种</th><th>首领</th><th>三维</th><th>当前锁</th>
          <th>触发标记的彩色词条</th><th>全部被动词条</th><th>是否入选</th>
        </tr>
      </thead>
      <tbody>
        {"".join(flag_rows) if flag_rows else '<tr><td colspan="8" class="muted">范围内未发现例外之外的特殊彩色词条</td></tr>'}
      </tbody>
    </table>
  </div>

  <h2>5×6 盒位可视化图（悬停格子看详情）</h2>
  <div class="legend">
    <span><i style="background:#166534;border:1px solid #4ade80"></i>入选（普通）</span>
    <span><i style="background:#b45309;border:1px solid #fbbf24"></i>入选（首领）</span>
    <span><i style="background:#172033;box-shadow:inset 0 0 0 2px #a855f7"></i>含特殊彩色词条（紫框）</span>
    <span><i style="background:#172033;border:1px solid #334155"></i>范围内其他帕鲁</span>
    <span><i style="background:#141c2c;border:1px solid #263248;opacity:0.7"></i>范围外其他帕鲁</span>
    <span><i style="background:#0f172a;border:1px solid #334155;opacity:0.35"></i>空位</span>
  </div>
  <div class="grids">{grid_html}</div>
</body>
</html>
"""


def export_result(result: ScreeningResult, out_dir: Path | str) -> dict[str, Path]:
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}

    # 1. JSON
    json_path = dest / "screening_result.json"
    _write_text_atomic(json_path, json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    paths["json"] = json_path

    # 2. Selected CSV (UTF-8-SIG for Excel)
    sel_csv = dest / "selected_list.csv"
    with sel_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["排名", "分组", "位置", "盒号", "行", "列", "物种", "首领", "等级", "生命", "攻击", "防御", "评分", "当前锁", "目标锁", "需点击", "全部词条", "特殊彩色词条"])
        for x in result.selected:
            p = x.pal
            tgt_txt = LOCK_LABELS.get(x.target_lock, "") if x.target_lock is not None else ""
            w.writerow([
                x.rank, x.group, p.pos_code, p.box, p.row, p.col,
                p.species_zh, "是" if p.is_alpha else "否", p.level,
                p.hp_iv, p.atk_iv, p.def_iv, x.score,
                LOCK_LABELS.get(p.favorite_level, str(p.favorite_level)),
                tgt_txt,
                x.clicks_needed if x.target_lock is not None else "",
                _format_passives(p.passives),
                _format_passives(x.special_traits),
            ])
    paths["selected_csv"] = sel_csv

    # 3. Special flagged CSV
    flag_csv = dest / "special_flagged.csv"
    with flag_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["位置", "盒号", "行", "列", "物种", "首领", "生命", "攻击", "防御", "当前锁", "标记的特殊词条", "全部词条", "是否入选", "入选排名"])
        for item in result.special_flagged:
            p = item.pal
            w.writerow([
                p.pos_code, p.box, p.row, p.col,
                p.species_zh, "是" if p.is_alpha else "否",
                p.hp_iv, p.atk_iv, p.def_iv,
                LOCK_LABELS.get(p.favorite_level, str(p.favorite_level)),
                _format_passives(item.special_traits),
                _format_passives(p.passives),
                "是" if item.in_selected else "否",
                item.selected_rank or "",
            ])
    paths["flagged_csv"] = flag_csv

    # 4. Dry-run lock plan JSON (Option 2)
    lock_json = dest / "lock_plan.json"
    by_level: dict[str, dict[str, int]] = {}
    for a in result.lock_plan:
        key = f"level_{a.target_lock}"
        stat = by_level.setdefault(key, {"count": 0, "needing_clicks": 0, "clicks": 0})
        stat["count"] += 1
        if a.clicks_needed > 0:
            stat["needing_clicks"] += 1
            stat["clicks"] += a.clicks_needed
    _write_text_atomic(
        lock_json,
        json.dumps(
            {
                "mode": "dry_run_only",
                "note": "仅预演计划，不会自动点击游戏或修改存档。",
                "storage_container_id": result.meta.storage_container_id,
                "world_label": result.meta.world_label,
                "ledger_key": result.ledger_key,
                "sync_notes": list(result.sync_notes),
                "target_lock": result.spec.target_lock,
                "main_target_lock": result.spec.main_target_lock,
                "reserve_target_lock": result.spec.reserve_target_lock,
                "by_target_level": by_level,
                "total_actions": len(result.lock_plan),
                "needing_clicks": sum(1 for a in result.lock_plan if a.clicks_needed > 0),
                "total_clicks_needed": sum(a.clicks_needed for a in result.lock_plan),
                "actions": [a.to_dict() for a in result.lock_plan],
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    paths["lock_plan"] = lock_json

    # 5. Offline HTML report
    html_path = dest / "report.html"
    _write_text_atomic(html_path, build_html_report(result))
    paths["html"] = html_path

    return paths
