---
name: palworld-screener
description: 只读解析《幻兽帕鲁》Steam 单机存档，按自然语言要求筛选帕鲁并生成结果表、彩色词条核验清单、5×6 盒位可视化 HTML 报告与预演加锁计划；支持方案二本地零大模型自动加锁（需用户明确授权）。
---

# 《幻兽帕鲁》智能批量筛选 Skill

当用户用自然语言提出帕鲁筛选要求时（例如：“从第3盒到第10盒中，筛选22只生命、攻击、防御潜力全部为100的贝菈露洁，首领优先。如果发现魔女以外的彩色词条，额外标记供我核验。”），**不要逐格截图或调用视觉模型**，直接把意图转为 `FilterSpec` JSON 并调用本地 `pal_screener` 命令行执行。

## 运行环境约定

请在项目根目录下执行以下命令（假设已在项目根目录创建虚拟环境 `venv` 或 `.venv`）：

- 虚拟环境解释器（Windows）：`.\venv\Scripts\python.exe`（或 `.\.venv\Scripts\python.exe`）
- 也可直接使用已配置好依赖的 `python` 命令。

## 常用命令

1. 刷新存档并筛选：

```powershell
.\venv\Scripts\python.exe -m pal_screener screen --refresh --spec output/spec.json --out output/latest
```

2. 只读检测游戏窗口与盒号校准（不发键鼠）：

```powershell
.\venv\Scripts\python.exe -m pal_screener calibrate --out output/calibration_check.png
```

3. 方案二：预演定位（默认 `--dry-run`，不按 F、不点锁）：

```powershell
.\venv\Scripts\python.exe -m pal_screener lock --plan output/latest/lock_plan.json --dry-run --out output/lock_dryrun
```

## 安全原则

- 全程**只读**复制 `Level.sav` 与玩家存档副本，绝不修改原存档。
- `--apply` 正式自动加锁**必须获得用户明确授权**，并且先通过 `calibrate` 确认终端画面盒号识别正常。
- 运行期间按 **`F8`** 或**手动甩开鼠标**立即急停。
