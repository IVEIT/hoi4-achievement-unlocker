# HOI4 Achievement Unlocker

让启用 Mod 的《钢铁雄心 IV》在**铁人模式 + 单人游戏**中继续正常解锁 Steam 成就。
只解除游戏对“文件校验和被修改”的限制，不改变游戏规则，也不绕过铁人/单人要求。

A clean, bilingual desktop utility for Windows that lifts the checksum gate in
`hoi4.exe` so achievements still unlock when mods are active. Ironman and
single-player are still required. Gameplay rules are not changed.

![界面预览 / Preview](preview.png)

[![Latest release](https://img.shields.io/github/v/release/IVEIT/hoi4-achievement-unlocker)](https://github.com/IVEIT/hoi4-achievement-unlocker/releases/latest)
[![License](https://img.shields.io/github/license/IVEIT/hoi4-achievement-unlocker)](LICENSE)

## 下载 / Download

- **Windows 独立版（推荐，无需 Python）**：  
  [Latest Release](https://github.com/IVEIT/hoi4-achievement-unlocker/releases/latest) → 下载 `Hoi4AchievementUnlocker.exe`
- **源码**：本仓库，可直接运行 `python hoi4_unlocker.py`

> 独立版 exe 作为 Release 附件发布，不提交进仓库。
> The standalone exe is published as a release asset rather than committed to the repository.

## 快速开始 / Quick start

1. 完全退出游戏（包括启动器和后台进程）。  
   Close the game completely, including the launcher and background processes.
2. 从 Releases 下载并双击 **`Hoi4AchievementUnlocker.exe`**；或者用源码运行 `python hoi4_unlocker.py`。  
   Download and double-click **`Hoi4AchievementUnlocker.exe`** from Releases, or run the source with `python hoi4_unlocker.py`.
3. 点击 **解除限制 / Lift restriction**。
4. 启动游戏，选择铁人模式 + 单人游戏。
5. 想恢复原版时，点击 **还原原版 / Restore original**。

> 独立版 exe 由本仓库的 `hoi4_unlocker.py` 通过 PyInstaller 构建，逻辑与源码完全一致。
> The standalone exe is built from `hoi4_unlocker.py` with PyInstaller and contains the same logic.

## 界面 / Interface

- **当前版本 / Current version**：从 `launcher-settings.json` 读取并显示完整版本号。
- **解除限制状态 / Achievement status**：
  - `已开启 / Unlocked`：补丁已生效，Mod 环境下成就可用。
  - `未开启 / Restricted`：原版状态，启用 Mod 时成就受限。
  - `暂不支持 / Unsupported`：当前游戏版本无法通过特征码唯一定位校验点，工具会拒绝写入。
- **解除限制 / Lift restriction**：自动备份 `hoi4.exe` 为 `hoi4.exe.unlocker.bak`，
  修改校验点的一个字节并重新验证。
- **还原原版 / Restore original**：把该字节改回原值，不依赖备份文件是否存在。
- **说明 / Guide**：中英双语说明窗口。
- **切换语言 / Switch language**：即时在中文与 English 之间切换。
- **更改目录 / Change folder**：Steam 库不在默认位置时可手动选择包含 `hoi4.exe` 的目录。
- **退出 / Exit**：关闭程序。

## 工作原理 / How it works

游戏启动时会计算文件校验和，并在 `hoi4.exe` 中判断安装是否被修改；启用 Mod
会改变校验和，从而使成就被禁用。本工具不依赖固定偏移，而是：

1. 在可执行文件中找到字符串锚点 `Active Mod Count:`；
2. 找到引用该字符串的 x64 函数（结合 `.pdata` 函数表）；
3. 在这些函数内唯一匹配校验点特征 `85 C0 0F 94 ?? E8`（已解锁状态为
   `31 C0 0F 94 ?? E8`）；
4. 把 `85 C0` 改为 `31 C0`，即只修改一个字节 `0x85 → 0x31`；
5. 写入前备份，写入后重新扫描并验证。

还原操作执行相反的 `0x31 → 0x85` 修改。两次操作都只触碰那一个字节。

## 注意事项 / Notes

- 修改前必须完全退出游戏；检测到 `hoi4.exe` 正在运行时，工具会拒绝操作。
- Steam 更新、验证文件完整性或重装游戏会覆盖 `hoi4.exe`，之后需要重新解除限制。
- 备份文件为 `hoi4.exe.unlocker.bak`，仅用于手动应急恢复，可由工具直接还原。
- 修改可执行文件可能被杀毒软件或安全策略拦截；请确认你了解风险后再使用。
- 本工具不影响多人游戏成就（多人本来就不提供成就），也不解除铁人/单人限制。
- 若游戏版本过新导致特征无法唯一匹配，工具不会修改任何文件。
- 使用后果自负。 / Use at your own risk.

## 文件 / Files

| File | Description |
|---|---|
| `hoi4_unlocker.py` | Python 源码 / Source code (standard library only) |
| `Launch.bat` | 启动器：优先运行 exe，否则寻找 Python / Launcher |
| `icon.ico` | 程序图标 / Application icon |
| `preview.png` | 界面预览 / UI preview |
| `README.md` | 本说明 / This document |
| `LICENSE` | MIT 许可证 / MIT license |
| `config.json` | 运行后生成：记住语言与手动选择的游戏目录 / Created at runtime |

## 用源码运行 / Run from source

需要 Python 3.10+（Windows 官方安装包自带 tkinter）。

```powershell
python hoi4_unlocker.py
```

代码只使用标准库，不依赖第三方 Python 包。

## 自行打包 exe / Build the exe

```powershell
pip install pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed `
  --name Hoi4AchievementUnlocker --icon icon.ico hoi4_unlocker.py
```

## 许可 / License

本项目采用 [MIT License](LICENSE)。

This project is licensed under the [MIT License](LICENSE).

## 免责声明 / Disclaimer

本项目与 Paradox Interactive、Steam 或 Valve 没有关联；相关游戏名称与商标归其各自所有者。
本工具会修改本地 `hoi4.exe`，请自行评估风险并遵守你所在地区的法律法规及服务条款。

This project is not affiliated with Paradox Interactive, Steam, or Valve. Game names and
trademarks belong to their respective owners. The tool modifies the local `hoi4.exe`;
use it at your own risk and in accordance with applicable laws and terms of service.
