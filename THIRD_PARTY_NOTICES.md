# 第三方开源组件与数据致谢（Third-Party Notices）

本项目原创源代码采用 **[MIT License](./LICENSE)** 开源授权。

项目在运行或构建发行包时依赖以下优秀的第三方开源库与社区本地化词典数据，特此致谢并列出其对应开源协议：

## 一、Python 运行时依赖库

| 组件名称 | 用途说明 | 开源协议 | 项目主页 |
| :--- | :--- | :--- | :--- |
| `palworld-save-tools` | Unreal Engine GVAS 存档二进制结构解析 | **MIT License** | https://github.com/cheahjs/palworld-save-tools |
| `numpy` | 盒号字模与锁图标本地像素矩阵运算 | **BSD-3-Clause** | https://github.com/numpy/numpy |
| `Pillow` (`PIL`) | 窗口图像裁剪、缩放与校准预览绘制 | **MIT-CMU License** | https://github.com/python-pillow/Pillow |
| `mss` | 高性能本地窗口截图捕获 | **MIT License** | https://github.com/BoboTiG/python-mss |
| `pyooz` | 《幻兽帕鲁》新版 `PlM` (Oodle) 存档数据解压 | **GPL-3.0-or-later (GPLv3+)** | https://pypi.org/project/pyooz/ |

### 关于二进制发行包（`.exe`）的合规说明

- **源代码分发**：本仓库不包含 `pyooz` 的任何源代码，仅通过标准 Python `import ooz` 接口调用；本仓库内的全部原创源码以 **MIT License** 授权，MIT 与 GPLv3 协议官方双向兼容，无协议冲突。
- **预编译可执行文件（GitHub Releases `.exe` 压缩包）分发**：若通过 `PyInstaller` 将上述依赖（含 GPLv3+ 授权的 `pyooz` 二进制扩展）一并打包为免安装可执行发行包，则该**组合后的二进制发行包整体遵循 GPLv3 协议条款**分发；对应的完整构建源码与打包配置（`palworld_screener.spec`）均在本 GitHub 仓库公开提供。

## 二、游戏词典数据致谢

`pal_screener/data/` 下的物种与被动词条简体中文映射表整理参考了以下开源项目的数据资源：

- [oMaN-Rod/palstudio](https://github.com/oMaN-Rod/palstudio)（MIT License）
- [cheahjs/palworld-save-tools](https://github.com/cheahjs/palworld-save-tools) / [deafdudecomputers/PalworldSaveTools](https://github.com/deafdudecomputers/PalworldSaveTools)（MIT License）

《幻兽帕鲁》（Palworld）及相关物种、词条名称的知识产权归 **Pocketpair, Inc.** 所有。本项目为非营利玩家自制辅助工具，与 Pocketpair 官方无关。
