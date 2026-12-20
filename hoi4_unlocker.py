#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HOI4 Achievement Unlocker.

A small, dependency-free Tkinter utility for Windows.  It locates the
checksum gate inside hoi4.exe by signature (never by a hard-coded offset),
can flip the single byte that enables achievements with mods, and can flip
it back again.

Only the Python standard library is required.
"""

from __future__ import annotations

import bisect
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


APP_NAME = "HOI4 Achievement Unlocker"
APP_VERSION = "1.0.0"

ANCHOR = b"Active Mod Count:"
BACKUP_SUFFIX = ".unlocker.bak"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Gate signature, taken from the anchored function (not from a fixed file
# offset):  test eax, eax ; setz r8b ; call ...
UNPATCHED_GATE = re.compile(rb"\x85\xc0\x0f\x94[\x00-\xff]\xe8")
PATCHED_GATE = re.compile(rb"\x31\xc0\x0f\x94[\x00-\xff]\xe8")
RIP_LEA = re.compile(rb"[\x48-\x4f]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d]")

FONT_FAMILY_FALLBACKS = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "Segoe UI",
    "Arial",
)


# --------------------------------------------------------------------------
# Errors and data
# --------------------------------------------------------------------------

class UnlockerError(RuntimeError):
    """Base class for all expected failures."""


class GameRunningError(UnlockerError):
    """The game process is running."""


class UnsupportedError(UnlockerError):
    """The checksum gate could not be located unambiguously."""


@dataclass(frozen=True)
class Section:
    name: str
    va: int
    vsize: int
    raw_size: int
    raw_ptr: int


@dataclass(frozen=True)
class GateReport:
    state: str  # unlocked | restricted | unsupported | error
    offset: int = -1
    detail: str = ""


@dataclass
class GameState:
    game_dir: Optional[Path]
    exe_path: Optional[Path] = None
    version: str = ""
    version_full: str = ""
    gate_state: str = "missing"
    gate_offset: int = -1
    detail: str = ""


# --------------------------------------------------------------------------
# Paths and configuration
# --------------------------------------------------------------------------

def app_dir() -> Path:
    """Directory that holds the script (or the frozen executable)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


CONFIG_PATH = app_dir() / "config.json"
ICON_PATH = app_dir() / "icon.ico"


def load_config() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


# --------------------------------------------------------------------------
# Game discovery
# --------------------------------------------------------------------------

def _valid_game_dir(path: Optional[Path]) -> Optional[Path]:
    if not path:
        return None
    try:
        candidate = Path(path).expanduser()
        if (candidate / "hoi4.exe").is_file():
            return candidate.resolve()
    except OSError:
        pass
    return None


def _reg_value(root, subkey: str, value_name: str) -> Optional[str]:
    try:
        import winreg  # type: ignore

        with winreg.OpenKey(root, subkey) as key:
            value, _kind = winreg.QueryValueEx(key, value_name)
            return str(value) if value else None
    except Exception:
        return None


def _vdf_paths(vdf: Path) -> list[Path]:
    result: list[Path] = []
    try:
        text = vdf.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return result
    for match in re.finditer(r'"path"\s+"([^"]+)"', text):
        raw = match.group(1).replace("\\\\", "\\")
        try:
            result.append(Path(raw))
        except (OSError, ValueError):
            continue
    return result


def _steam_libraries() -> list[Path]:
    roots: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore
        except Exception:
            winreg = None  # type: ignore
        if winreg is not None:
            for hive, key, name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                value = _reg_value(hive, key, name)
                if value:
                    roots.append(Path(value))
    program_files = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    for fallback in (
        Path(program_files) / "Steam",
        Path(r"C:\Program Files\Steam"),
    ):
        roots.append(fallback)

    libraries: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            libraries.append(path)

    for root in roots:
        add(root)
        for extra in _vdf_paths(root / "steamapps" / "libraryfolders.vdf"):
            add(extra)
    return libraries


def _game_from_library(library: Path) -> Optional[Path]:
    steamapps = library / "steamapps"
    names = ["Hearts of Iron IV"]
    manifest = steamapps / "appmanifest_394360.acf"
    try:
        text = manifest.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r'"installdir"\s+"([^"]+)"', text)
        if match:
            names.insert(0, match.group(1))
    except OSError:
        pass
    for name in names:
        game = steamapps / "common" / name
        if (game / "hoi4.exe").is_file():
            return game.resolve()
    return None


def _uninstall_locations() -> list[Path]:
    locations: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore
        except Exception:
            winreg = None  # type: ignore
        if winreg is not None:
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                value = _reg_value(
                    hive,
                    r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Steam App 394360",
                    "InstallLocation",
                )
                if value:
                    locations.append(Path(value))
    return locations


def find_game_dir(config: Optional[dict] = None) -> Optional[Path]:
    """Return the HOI4 folder, preferring the user's saved choice."""
    config = config or {}
    saved = config.get("game_dir")
    if saved:
        found = _valid_game_dir(Path(saved))
        if found:
            return found

    for library in _steam_libraries():
        found = _game_from_library(library)
        if found:
            return found

    for location in _uninstall_locations():
        found = _valid_game_dir(location)
        if found:
            return found
    return None


# --------------------------------------------------------------------------
# PE inspection and gate location
# --------------------------------------------------------------------------

def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def read_sections(data: bytes) -> list[Section]:
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise UnlockerError("not a Windows executable")
    pe = _u32(data, 0x3C)
    if pe + 24 > len(data) or data[pe:pe + 4] != b"PE\x00\x00":
        raise UnlockerError("not a PE file")
    coff = pe + 4
    machine = _u16(data, coff)
    if machine != 0x8664:
        raise UnlockerError("unexpected executable architecture")
    section_count = _u16(data, coff + 2)
    optional_size = _u16(data, coff + 16)
    optional = coff + 20
    if optional + optional_size > len(data):
        raise UnlockerError("truncated PE optional header")
    if _u16(data, optional) != 0x20B:
        raise UnlockerError("not a 64-bit PE file")

    table = optional + optional_size
    if table + section_count * 40 > len(data):
        raise UnlockerError("truncated section table")
    sections: list[Section] = []
    for index in range(section_count):
        base = table + index * 40
        raw_name = data[base:base + 8].split(b"\x00", 1)[0]
        try:
            name = raw_name.decode("ascii")
        except UnicodeDecodeError:
            name = ""
        vsize, va, raw_size, raw_ptr = struct.unpack_from("<IIII", data, base + 8)
        sections.append(Section(name, va, vsize, raw_size, raw_ptr))
    return sections


def _rva_to_offset(sections: list[Section], rva: int) -> int:
    for section in sections:
        span = max(section.vsize, section.raw_size)
        if section.va <= rva < section.va + span:
            offset = section.raw_ptr + (rva - section.va)
            if section.raw_ptr <= offset < section.raw_ptr + section.raw_size:
                return offset
    return -1


def locate_gate(data: bytes) -> GateReport:
    """Find the checksum gate in a memory image of hoi4.exe.

    Strategy:
      1. Find the anchor string and remember its RVAs.
      2. Find x64 RIP-relative LEA instructions that reference the anchor.
      3. Map those instructions to functions listed in .pdata.
      4. Search only inside those functions for the gate byte pattern.
    """
    try:
        sections = read_sections(data)
    except UnlockerError as exc:
        return GateReport("error", detail=str(exc))

    text = next((s for s in sections if s.name == ".text"), None)
    pdata = next((s for s in sections if s.name == ".pdata"), None)
    if text is None:
        return GateReport("unsupported", detail="missing .text section")
    if pdata is None:
        return GateReport("unsupported", detail="missing .pdata section")

    anchor_rvas: set[int] = set()
    for section in sections:
        start = section.raw_ptr
        end = min(len(data), start + section.raw_size)
        position = start
        while position < end:
            hit = data.find(ANCHOR, position, end)
            if hit < 0:
                break
            if hit == start or data[hit - 1] == 0:
                anchor_rvas.add(section.va + (hit - start))
            position = hit + 1
    if not anchor_rvas:
        return GateReport("unsupported", detail="anchor string not found")

    functions: list[tuple[int, int]] = []
    pdata_start = pdata.raw_ptr
    pdata_end = min(len(data), pdata_start + pdata.raw_size)
    for offset in range(pdata_start, pdata_end - 11, 12):
        begin, end, _unwind = struct.unpack_from("<III", data, offset)
        if 0 < begin < end:
            functions.append((begin, end))
    if not functions:
        return GateReport("unsupported", detail="no function table entries")
    functions.sort()
    begins = [begin for begin, _end in functions]

    text_start = text.raw_ptr
    text_size = min(text.raw_size, len(data) - text_start)
    if text_size <= 0:
        return GateReport("unsupported", detail="empty .text section")
    text_bytes = data[text_start:text_start + text_size]

    anchored_functions: set[tuple[int, int]] = set()
    for match in RIP_LEA.finditer(text_bytes):
        index = match.start()
        if index + 7 > text_size:
            continue
        displacement = struct.unpack_from("<i", text_bytes, index + 3)[0]
        target_rva = text.va + index + 7 + displacement
        if target_rva not in anchor_rvas:
            continue
        instruction_rva = text.va + index
        func_index = bisect.bisect_right(begins, instruction_rva) - 1
        if func_index >= 0:
            begin, end = functions[func_index]
            if begin <= instruction_rva < end:
                anchored_functions.add((begin, end))
    if not anchored_functions:
        return GateReport("unsupported", detail="anchor has no anchored function")

    unpatched: list[int] = []
    patched: list[int] = []
    for begin, end in anchored_functions:
        start_rva = max(begin, text.va)
        end_rva = min(end, text.va + text_size)
        if start_rva >= end_rva:
            continue
        start = text_start + (start_rva - text.va)
        stop = text_start + (end_rva - text.va)
        chunk = data[start:stop]
        unpatched.extend(start + m.start() for m in UNPATCHED_GATE.finditer(chunk))
        patched.extend(start + m.start() for m in PATCHED_GATE.finditer(chunk))

    if len(patched) == 1 and not unpatched:
        return GateReport("unlocked", patched[0])
    if len(unpatched) == 1 and not patched:
        return GateReport("restricted", unpatched[0])
    if not unpatched and not patched:
        return GateReport("unsupported", detail="gate signature not found")
    return GateReport(
        "unsupported",
        detail=(
            f"gate signature not unique (patched={len(patched)}, "
            f"unpatched={len(unpatched)})"
        ),
    )


# --------------------------------------------------------------------------
# Version and state
# --------------------------------------------------------------------------

def read_version(game_dir: Path, data: Optional[bytes] = None) -> tuple[str, str]:
    """Return (short display version, full launcher version string)."""
    raw_version = ""
    full_version = ""
    try:
        settings = json.loads(
            (game_dir / "launcher-settings.json").read_text(encoding="utf-8-sig")
        )
        raw_version = str(settings.get("rawVersion") or "").strip()
        full_version = str(settings.get("version") or "").strip()
    except (OSError, ValueError):
        pass

    display = ""
    if full_version:
        match = re.search(r"v([0-9][0-9A-Za-z.]*)", full_version)
        if match:
            display = match.group(1)
    if not display:
        display = raw_version or full_version

    if not display and data is not None:
        tokens = re.findall(rb"Operation Postern v([0-9][0-9A-Za-z.]{2,40})", data)
        if tokens:
            display = Counter(tokens).most_common(1)[0][0].decode("ascii", "ignore")
    return display, full_version


def scan_game(game_dir: Optional[Path]) -> GameState:
    if not game_dir:
        return GameState(None, gate_state="missing")
    exe = game_dir / "hoi4.exe"
    if not exe.is_file():
        return GameState(game_dir, exe, gate_state="missing")
    try:
        data = exe.read_bytes()
    except OSError as exc:
        return GameState(game_dir, exe, gate_state="error", detail=str(exc))

    version, version_full = read_version(game_dir, data)
    report = locate_gate(data)
    return GameState(
        game_dir=game_dir,
        exe_path=exe,
        version=version,
        version_full=version_full,
        gate_state=report.state,
        gate_offset=report.offset,
        detail=report.detail,
    )


# --------------------------------------------------------------------------
# Game process check and patching
# --------------------------------------------------------------------------

def is_game_running() -> bool:
    if sys.platform != "win32":
        return False
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq hoi4.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return "hoi4.exe" in completed.stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return False


def _backup_path(exe: Path) -> Path:
    return exe.with_name(exe.name + BACKUP_SUFFIX)


def _write_gate_byte(exe: Path, offset: int, expected: bytes, new_byte: bytes) -> None:
    """Verify the two gate bytes and flip exactly one byte in place."""
    if len(expected) != 2 or len(new_byte) != 1:
        raise UnlockerError("invalid gate write request")
    try:
        with open(exe, "r+b", buffering=0) as handle:
            handle.seek(offset)
            current = handle.read(2)
            if current != expected:
                raise UnlockerError("gate bytes changed unexpectedly")
            handle.seek(offset)
            handle.write(new_byte)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    except PermissionError as exc:
        raise UnlockerError("hoi4.exe is in use or cannot be written") from exc


def unlock_game(game_dir: Path) -> str:
    """Apply the single-byte gate change. Returns an outcome code."""
    if is_game_running():
        raise GameRunningError("hoi4.exe is running")
    exe = game_dir / "hoi4.exe"
    if not exe.is_file():
        raise UnlockerError("hoi4.exe not found")
    try:
        data = exe.read_bytes()
    except OSError as exc:
        raise UnlockerError(f"cannot read hoi4.exe: {exc}") from exc

    report = locate_gate(data)
    if report.state == "unlocked":
        return "already_unlocked"
    if report.state != "restricted":
        raise UnsupportedError(report.detail or "checksum gate not found")

    backup = _backup_path(exe)
    try:
        shutil.copy2(exe, backup)
    except OSError as exc:
        raise UnlockerError(f"cannot create backup: {exc}") from exc

    try:
        _write_gate_byte(exe, report.offset, b"\x85\xc0", b"\x31")
        after = locate_gate(exe.read_bytes())
        if after.state != "unlocked" or after.offset != report.offset:
            raise UnlockerError("post-patch verification failed")
    except Exception:
        # Best-effort rollback of the only byte we touched.
        try:
            _write_gate_byte(exe, report.offset, b"\x31\xc0", b"\x85")
        except Exception:
            pass
        raise
    return "unlocked"


def restore_game(game_dir: Path) -> str:
    """Undo the single-byte gate change. Returns an outcome code."""
    if is_game_running():
        raise GameRunningError("hoi4.exe is running")
    exe = game_dir / "hoi4.exe"
    if not exe.is_file():
        raise UnlockerError("hoi4.exe not found")
    try:
        data = exe.read_bytes()
    except OSError as exc:
        raise UnlockerError(f"cannot read hoi4.exe: {exc}") from exc

    report = locate_gate(data)
    if report.state == "restricted":
        return "already_restored"
    if report.state != "unlocked":
        raise UnsupportedError(report.detail or "checksum gate not found")

    try:
        _write_gate_byte(exe, report.offset, b"\x31\xc0", b"\x85")
        after = locate_gate(exe.read_bytes())
        if after.state != "restricted" or after.offset != report.offset:
            raise UnlockerError("post-restore verification failed")
    except Exception:
        try:
            _write_gate_byte(exe, report.offset, b"\x85\xc0", b"\x31")
        except Exception:
            pass
        raise
    return "restored"


# --------------------------------------------------------------------------
# UI text
# --------------------------------------------------------------------------

TEXT = {
    "zh": {
        "window_title": "HOI4 成就解锁器",
        "title": "HOI4 成就解锁器",
        "subtitle": "在 Mod 环境中保留铁人成就",
        "version_title": "当前版本",
        "status_title": "解除限制状态",
        "path_caption": "游戏目录",
        "change_dir": "更改目录",
        "btn_unlock": "解除限制",
        "btn_restore": "还原原版",
        "btn_guide": "说明",
        "btn_language": "切换语言",
        "btn_exit": "退出",
        "status_unlocked": "已开启",
        "status_restricted": "未开启",
        "status_unsupported": "暂不支持",
        "status_error": "读取失败",
        "status_missing": "未检测到",
        "status_checking": "检查中…",
        "status_unlocked_sub": "Mod 环境中成就可用",
        "status_restricted_sub": "启用 Mod 时成就受限",
        "status_unsupported_sub": "当前版本无法匹配校验点",
        "status_error_sub": "无法读取 hoi4.exe",
        "status_missing_sub": "未检测到游戏安装",
        "status_checking_sub": "正在读取 hoi4.exe",
        "version_sub_default": "Steam · Hearts of Iron IV",
        "version_sub_missing": "未检测到游戏安装",
        "msg_ready": "准备就绪 · 修改前请先完全退出游戏",
        "msg_scanning": "正在读取 hoi4.exe 并检查状态…",
        "msg_working": "正在处理，请稍候…",
        "msg_unlocked": "已解除限制。请重新启动游戏，以铁人模式 + 单人游戏进行。",
        "msg_already_unlocked": "当前已经是解除状态，无需重复操作。",
        "msg_restored": "已还原原版。启用 Mod 时成就将再次被禁用。",
        "msg_already_restored": "当前已经是原版状态，无需还原。",
        "msg_game_running": "检测到 hoi4.exe 正在运行，请先完全退出游戏再操作。",
        "msg_unsupported": "无法识别当前版本的校验点，已取消修改。",
        "msg_unlock_failed": "解除限制失败：{detail}",
        "msg_restore_failed": "还原失败：{detail}",
        "msg_scan_failed": "读取游戏文件失败：{detail}",
        "msg_not_found": "未检测到游戏，请点击“更改目录”或先安装游戏。",
        "msg_need_game": "操作前请先选择包含 hoi4.exe 的游戏目录。",
        "msg_dir_invalid": "所选目录中没有 hoi4.exe。",
        "msg_dir_selected": "已更新游戏目录。",
        "dialog_pick_folder": "选择包含 hoi4.exe 的游戏目录",
        "guide_title": "使用说明 · Guide",
        "guide_subtitle": "中英双语 · Bilingual",
        "guide_close": "关闭 / Close",
    },
    "en": {
        "window_title": "HOI4 Achievement Unlocker",
        "title": "HOI4 Achievement Unlocker",
        "subtitle": "Keep Ironman achievements with mods enabled",
        "version_title": "CURRENT VERSION",
        "status_title": "ACHIEVEMENT STATUS",
        "path_caption": "GAME FOLDER",
        "change_dir": "Change folder",
        "btn_unlock": "Lift restriction",
        "btn_restore": "Restore original",
        "btn_guide": "Guide",
        "btn_language": "Switch language",
        "btn_exit": "Exit",
        "status_unlocked": "Unlocked",
        "status_restricted": "Restricted",
        "status_unsupported": "Unsupported",
        "status_error": "Read error",
        "status_missing": "Not found",
        "status_checking": "Checking…",
        "status_unlocked_sub": "Achievements work with mods",
        "status_restricted_sub": "Achievements blocked when modded",
        "status_unsupported_sub": "No matching checksum gate",
        "status_error_sub": "Could not read hoi4.exe",
        "status_missing_sub": "No game installation found",
        "status_checking_sub": "Reading hoi4.exe",
        "version_sub_default": "Steam · Hearts of Iron IV",
        "version_sub_missing": "No game installation found",
        "msg_ready": "Ready · Close the game completely before making changes",
        "msg_scanning": "Reading hoi4.exe and checking its status…",
        "msg_working": "Working, please wait…",
        "msg_unlocked": "Restriction lifted. Restart the game and play Ironman single-player.",
        "msg_already_unlocked": "Already unlocked. Nothing to do.",
        "msg_restored": "Original restored. Achievements are blocked with mods again.",
        "msg_already_restored": "Already original. Nothing to restore.",
        "msg_game_running": "hoi4.exe is running. Close the game completely first.",
        "msg_unsupported": "Could not locate the checksum gate for this version. Nothing was changed.",
        "msg_unlock_failed": "Could not lift the restriction: {detail}",
        "msg_restore_failed": "Could not restore: {detail}",
        "msg_scan_failed": "Could not read the game files: {detail}",
        "msg_not_found": "Game not found. Use “Change folder” or install the game first.",
        "msg_need_game": "Choose the game folder containing hoi4.exe first.",
        "msg_dir_invalid": "That folder doesn't contain hoi4.exe.",
        "msg_dir_selected": "Game folder updated.",
        "dialog_pick_folder": "Select the folder containing hoi4.exe",
        "guide_title": "Guide · 使用说明",
        "guide_subtitle": "Bilingual · 中英双语",
        "guide_close": "Close / 关闭",
    },
}

GUIDE_CONTENT = {
    "zh": [
        ("h1", "中文"),
        ("h2", "功能"),
        ("body", "在《钢铁雄心 IV》启用 Mod 的铁人模式单人游戏中恢复 Steam 成就解锁。只解除游戏对“文件校验和被修改”的限制，不改变游戏规则，也不绕过铁人或单人要求。"),
        ("h2", "原理"),
        ("body", "游戏会检查 hoi4.exe 内的校验和判断点。本工具用特征码和函数边界定位该判断点，并把其中一个字节从 0x85 改为 0x31，使 Mod 环境仍被视为“未修改”。还原时把该字节改回 0x85。定位不依赖硬编码的文件偏移。"),
        ("h2", "使用步骤"),
        ("body", "1. 完全退出游戏，包括启动器和后台进程。\n2. 点击“解除限制”。工具会先把 hoi4.exe 备份为 hoi4.exe.unlocker.bak，再应用修改并复核。\n3. 启动游戏，选择铁人模式 + 单人游戏，即可在启用 Mod 时解锁成就。\n4. 如需恢复原版，点击“还原原版”。还原只撤销这一个字节的修改，不依赖备份文件。"),
        ("h2", "注意事项"),
        ("body", "· 检测到 hoi4.exe 正在运行时，工具会拒绝修改。\n· Steam 更新、验证文件完整性或重装游戏会覆盖 hoi4.exe，之后需要重新点击“解除限制”。\n· 修改可执行文件可能被杀毒软件或安全策略拦截；请仅在了解风险后使用。\n· 不支持多人模式；使用时仍需铁人模式和单人游戏。\n· 当前版本无法匹配特征时，工具不会写入任何内容。"),
    ],
    "en": [
        ("h1", "English"),
        ("h2", "What it does"),
        ("body", "Restores Steam achievement unlocking for Hearts of Iron IV when mods are enabled, while keeping the Ironman and single-player requirements. It only lifts the game's “files were modified” checksum restriction. It does not change gameplay rules or bypass Ironman or single-player requirements."),
        ("h2", "How it works"),
        ("body", "The game evaluates a checksum check inside hoi4.exe. This tool locates that check using a byte signature and function boundaries, then changes one byte from 0x85 to 0x31 so a modded install is still treated as unmodified. Restoring changes the byte back to 0x85. No fixed file offsets are used."),
        ("h2", "Using it"),
        ("body", "1. Close the game completely, including the launcher and background processes.\n2. Click “Lift restriction”. The tool first backs up hoi4.exe as hoi4.exe.unlocker.bak, then applies the change and verifies it.\n3. Start the game and choose Ironman single-player. With the change applied, achievements can unlock while mods are enabled.\n4. Click “Restore original” to undo the change. Restore only reverses that single byte and does not depend on the backup."),
        ("h2", "Good to know"),
        ("body", "· The tool refuses to modify files while hoi4.exe is running.\n· Steam updates, file-integrity checks, or reinstalling the game overwrite hoi4.exe; apply the change again afterward.\n· Editing an executable may trigger antivirus or security notifications. Use it only if you understand the risk.\n· Multiplayer achievements are not supported; Ironman and single-player are still required.\n· If the current version doesn't match the signature, nothing is written."),
    ],
}


# --------------------------------------------------------------------------
# Tkinter widgets
# --------------------------------------------------------------------------

import tkinter as tk  # noqa: E402
import tkinter.font as tkfont  # noqa: E402
from tkinter import filedialog  # noqa: E402


BG = "#0B1220"
CARD = "#131C2E"
CARD_BORDER = "#24324A"
TEXT_MAIN = "#F1F5F9"
TEXT_MUTED = "#8FA1BD"
TEXT_BODY = "#CBDAEC"
ACCENT = "#3B82F6"
ACCENT_LIGHT = "#93C5FD"
GREEN = "#34D399"
AMBER = "#FBBF24"
RED = "#F87171"

TONE_COLORS = {
    "info": ACCENT_LIGHT,
    "success": GREEN,
    "error": RED,
    "muted": TEXT_MUTED,
}


def draw_round_rect(canvas: tk.Canvas, x1: float, y1: float, x2: float, y2: float,
                    radius: float, **kwargs):
    radius = min(radius, (x2 - x1) / 2, (y2 - y1) / 2)
    points = (
        x1 + radius, y1, x2 - radius, y1, x2, y1, x2, y1 + radius,
        x2, y2 - radius, x2, y2, x2 - radius, y2, x1 + radius, y2,
        x1, y2, x1, y2 - radius, x1, y1 + radius, x1, y1,
    )
    return canvas.create_polygon(points, smooth=True, splinesteps=36, **kwargs)


class RoundButton(tk.Canvas):
    def __init__(self, parent, text: str, command, *, width: int, height: int,
                 fill: str, hover: str, fg: str, font, canvas_bg: str,
                 radius: Optional[float] = None, outline: str = "",
                 disabled_fill: str = "#1B2638", disabled_fg: str = "#5B6B82"):
        super().__init__(parent, width=width, height=height, bg=canvas_bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._command = command
        self._fill = fill
        self._hover = hover
        self._fg = fg
        self._disabled_fill = disabled_fill
        self._disabled_fg = disabled_fg
        self._enabled = True
        self._radius = radius if radius is not None else height / 2
        self._shape = draw_round_rect(
            self, 1, 1, width - 1, height - 1, self._radius,
            fill=fill, outline=outline, width=1 if outline else 0,
        )
        self._label = self.create_text(
            width / 2, height / 2, text=text, fill=fg, font=font
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonRelease-1>", self._on_click)

    def _on_enter(self, _event=None):
        if self._enabled:
            self.itemconfigure(self._shape, fill=self._hover)

    def _on_leave(self, _event=None):
        if self._enabled:
            self.itemconfigure(self._shape, fill=self._fill)

    def _on_click(self, event):
        if not self._enabled:
            return
        if 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self._command()

    def set_text(self, text: str) -> None:
        self.itemconfigure(self._label, text=text)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        color = self._fill if enabled else self._disabled_fill
        text_color = self._fg if enabled else self._disabled_fg
        self.itemconfigure(self._shape, fill=color)
        self.itemconfigure(self._label, fill=text_color)
        self.configure(cursor="hand2" if enabled else "arrow")


class InfoCard(tk.Canvas):
    def __init__(self, parent, *, width: int, height: int, bg: str,
                 title: str, accent: str, title_font, value_font, sub_font):
        super().__init__(parent, width=width, height=height, bg=bg,
                         highlightthickness=0, bd=0)
        self._width = width
        draw_round_rect(
            self, 0.5, 0.5, width - 0.5, height - 0.5, 18,
            fill=CARD, outline=CARD_BORDER, width=1,
        )
        self._dot = self.create_oval(24, 22, 33, 31, fill=accent, outline="")
        self._title = self.create_text(
            42, 27, text=title, anchor="w", fill=TEXT_MUTED, font=title_font
        )
        self._value = self.create_text(
            24, 56, text="", anchor="nw", fill=TEXT_MAIN, font=value_font
        )
        self._sub = self.create_text(
            24, 106, text="", anchor="nw", fill=TEXT_MUTED, font=sub_font,
            width=width - 48,
        )

    def set_title(self, text: str) -> None:
        self.itemconfigure(self._title, text=text)

    def set_value(self, text: str, color: str = TEXT_MAIN) -> None:
        self.itemconfigure(self._value, text=text, fill=color)

    def set_sub(self, text: str) -> None:
        self.itemconfigure(self._sub, text=text)

    def set_accent(self, color: str) -> None:
        self.itemconfigure(self._dot, fill=color)


class UnlockerApp:
    WINDOW_WIDTH = 760
    CONTENT_WIDTH = 696  # 760 - 2 * 32
    CARD_WIDTH = 340
    CARD_HEIGHT = 160
    PRIMARY_HEIGHT = 54
    SECONDARY_HEIGHT = 44

    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_config()
        language = self.cfg.get("language", "zh")
        self.lang = language if language in ("zh", "en") else "zh"
        self.game_dir = find_game_dir(self.cfg)
        self.state = GameState(self.game_dir, gate_state="checking")
        self.busy = False
        self.events: queue.Queue = queue.Queue()
        self.guide_window: Optional[tk.Toplevel] = None
        self._message_key = "msg_ready"
        self._message_args: dict = {}
        self._message_tone = "muted"

        self.font_family = self._pick_font_family()
        self._configure_root()
        self._build_ui()
        self._apply_language()
        self._finalize_window()

        # Initial scan runs off the UI thread so the window appears at once.
        self._set_busy(True)
        self._set_message("msg_scanning", "info")
        self.root.after(80, self._poll_events)
        threading.Thread(target=self._scan_worker, daemon=True).start()

    # ------------------------------------------------------------------ setup

    def _pick_font_family(self) -> str:
        try:
            available = set(tkfont.families(self.root))
            for family in FONT_FAMILY_FALLBACKS:
                if family in available:
                    return family
        except tk.TclError:
            pass
        return "TkDefaultFont"

    def _font(self, size: int, weight: str = "normal"):
        if weight == "normal":
            return (self.font_family, size)
        return (self.font_family, size, weight)

    def _configure_root(self) -> None:
        self.root.configure(bg=BG)
        self.root.title("HOI4 Achievement Unlocker")
        self.root.resizable(False, False)
        if ICON_PATH.is_file():
            try:
                self.root.iconbitmap(str(ICON_PATH))
            except tk.TclError:
                pass
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        self.outer = tk.Frame(self.root, bg=BG)
        self.outer.pack(padx=32, pady=26, fill="both")

        # Header ---------------------------------------------------------
        header = tk.Frame(self.outer, bg=BG)
        header.pack(fill="x")

        logo = tk.Canvas(header, width=46, height=46, bg=BG,
                         highlightthickness=0, bd=0)
        logo.pack(side="left")
        draw_round_rect(logo, 1, 1, 45, 45, 12, fill=ACCENT, outline="")
        logo.create_line(13, 24, 20, 31, 33, 16, fill="#FFFFFF", width=4,
                         capstyle="round", joinstyle="round")

        heading = tk.Frame(header, bg=BG)
        heading.pack(side="left", padx=(14, 0), fill="x", expand=True)
        self.title_label = tk.Label(
            heading, text="", bg=BG, fg=TEXT_MAIN,
            font=self._font(21, "bold"), anchor="w",
        )
        self.title_label.pack(anchor="w")
        self.subtitle_label = tk.Label(
            heading, text="", bg=BG, fg=TEXT_MUTED,
            font=self._font(10), anchor="w",
        )
        self.subtitle_label.pack(anchor="w", pady=(2, 0))

        # Info cards -----------------------------------------------------
        cards = tk.Frame(self.outer, bg=BG)
        cards.pack(fill="x", pady=(22, 0))
        self.version_card = InfoCard(
            cards, width=self.CARD_WIDTH, height=self.CARD_HEIGHT, bg=BG,
            title="", accent=ACCENT_LIGHT,
            title_font=self._font(9, "bold"),
            value_font=self._font(21, "bold"),
            sub_font=self._font(9),
        )
        self.version_card.pack(side="left")
        self.status_card = InfoCard(
            cards, width=self.CARD_WIDTH, height=self.CARD_HEIGHT, bg=BG,
            title="", accent=TEXT_MUTED,
            title_font=self._font(9, "bold"),
            value_font=self._font(21, "bold"),
            sub_font=self._font(9),
        )
        self.status_card.pack(side="left", padx=(16, 0))

        # Game folder row -------------------------------------------------
        path_row = tk.Frame(self.outer, bg=BG)
        path_row.pack(fill="x", pady=(12, 0))
        self.path_caption_var = tk.StringVar()
        self.path_var = tk.StringVar()
        tk.Label(
            path_row, textvariable=self.path_caption_var, bg=BG,
            fg=TEXT_MUTED, font=self._font(9),
        ).pack(side="left")
        self.path_label = tk.Label(
            path_row, textvariable=self.path_var, bg=BG,
            fg=TEXT_BODY, font=self._font(9), anchor="w",
        )
        self.path_label.pack(side="left", padx=(10, 0))
        self.change_var = tk.StringVar()
        self.change_link = tk.Label(
            path_row, textvariable=self.change_var, bg=BG,
            fg=ACCENT_LIGHT, font=self._font(9), cursor="hand2",
        )
        self.change_link.pack(side="right")
        self.change_link.bind("<Button-1>", lambda _e: self._on_change_folder())
        self.change_link.bind("<Enter>", lambda _e: self._hover_link(True))
        self.change_link.bind("<Leave>", lambda _e: self._hover_link(False))

        # Message line -----------------------------------------------------
        self.message_var = tk.StringVar()
        self.message_label = tk.Label(
            self.outer, textvariable=self.message_var, bg=BG, fg=TEXT_MUTED,
            font=self._font(9), anchor="w", justify="left",
            wraplength=self.CONTENT_WIDTH, height=2,
        )
        self.message_label.pack(fill="x", pady=(10, 0))

        # Primary actions -------------------------------------------------
        primary = tk.Frame(self.outer, bg=BG)
        primary.pack(fill="x", pady=(8, 0))
        self.btn_unlock = RoundButton(
            primary, "", self._on_unlock,
            width=340, height=self.PRIMARY_HEIGHT,
            fill=ACCENT, hover="#60A5FA", fg="#FFFFFF",
            font=self._font(12, "bold"), canvas_bg=BG,
        )
        self.btn_unlock.pack(side="left")
        self.btn_restore = RoundButton(
            primary, "", self._on_restore,
            width=340, height=self.PRIMARY_HEIGHT,
            fill="#1B263B", hover="#26344D", fg="#E2E8F0",
            font=self._font(12, "bold"), canvas_bg=BG,
            outline=CARD_BORDER,
        )
        self.btn_restore.pack(side="left", padx=(16, 0))

        # Secondary actions ------------------------------------------------
        secondary = tk.Frame(self.outer, bg=BG)
        secondary.pack(fill="x", pady=(14, 0))
        self.btn_guide = RoundButton(
            secondary, "", self._show_guide,
            width=224, height=self.SECONDARY_HEIGHT,
            fill=CARD, hover="#1B2942", fg=TEXT_BODY,
            font=self._font(10), canvas_bg=BG, outline=CARD_BORDER,
        )
        self.btn_guide.pack(side="left")
        self.btn_language = RoundButton(
            secondary, "", self._toggle_language,
            width=224, height=self.SECONDARY_HEIGHT,
            fill=CARD, hover="#1B2942", fg=TEXT_BODY,
            font=self._font(10), canvas_bg=BG, outline=CARD_BORDER,
        )
        self.btn_language.pack(side="left", padx=(12, 0))
        self.btn_exit = RoundButton(
            secondary, "", self._on_close,
            width=224, height=self.SECONDARY_HEIGHT,
            fill=CARD, hover="#2A1B28", fg="#FCA5A5",
            font=self._font(10), canvas_bg=BG, outline=CARD_BORDER,
        )
        self.btn_exit.pack(side="left", padx=(12, 0))

    def _finalize_window(self) -> None:
        self.root.update_idletasks()
        height = max(520, self.root.winfo_reqheight())
        x = max(0, (self.root.winfo_screenwidth() - self.WINDOW_WIDTH) // 2)
        y = max(0, (self.root.winfo_screenheight() - height) // 2)
        self.root.geometry(f"{self.WINDOW_WIDTH}x{height}+{x}+{y}")

    # -------------------------------------------------------------- language

    def t(self, key: str, **kwargs) -> str:
        text = TEXT[self.lang].get(key, key)
        if kwargs:
            try:
                return text.format(**kwargs)
            except (KeyError, ValueError):
                return text
        return text

    def _apply_language(self) -> None:
        self.root.title(self.t("window_title"))
        self.title_label.configure(text=self.t("title"))
        self.subtitle_label.configure(text=self.t("subtitle"))
        self.version_card.set_title(self.t("version_title"))
        self.status_card.set_title(self.t("status_title"))
        self.path_caption_var.set(self.t("path_caption"))
        self.change_var.set(self.t("change_dir"))
        self.btn_unlock.set_text(self.t("btn_unlock"))
        self.btn_restore.set_text(self.t("btn_restore"))
        self.btn_guide.set_text(self.t("btn_guide"))
        self.btn_language.set_text(self.t("btn_language"))
        self.btn_exit.set_text(self.t("btn_exit"))
        self._render_state()
        self._render_message()

    def _toggle_language(self) -> None:
        self.lang = "en" if self.lang == "zh" else "zh"
        self.cfg["language"] = self.lang
        save_config(self.cfg)
        self._apply_language()

    # ---------------------------------------------------------------- state

    def _render_state(self) -> None:
        state = self.state
        status = state.gate_state
        if status == "unlocked":
            value, color = self.t("status_unlocked"), GREEN
            sub = self.t("status_unlocked_sub")
        elif status == "restricted":
            value, color = self.t("status_restricted"), AMBER
            sub = self.t("status_restricted_sub")
        elif status == "unsupported":
            value, color = self.t("status_unsupported"), RED
            sub = self.t("status_unsupported_sub")
        elif status == "error":
            value, color = self.t("status_error"), RED
            sub = self.t("status_error_sub")
        elif status == "checking":
            value, color = self.t("status_checking"), TEXT_MUTED
            sub = self.t("status_checking_sub")
        else:
            value, color = self.t("status_missing"), TEXT_MUTED
            sub = self.t("status_missing_sub")

        self.status_card.set_value(value, color)
        self.status_card.set_sub(sub)
        self.status_card.set_accent(color)

        if state.game_dir:
            version_text = state.version or "—"
            version_sub = state.version_full or self.t("version_sub_default")
            path_text = str(state.game_dir)
        else:
            version_text = "—"
            version_sub = self.t("version_sub_missing")
            path_text = "—"
        self.version_card.set_value(version_text)
        self.version_card.set_sub(version_sub)
        self.path_var.set(self._shorten_path(path_text, 72))

    @staticmethod
    def _shorten_path(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        keep = max(8, limit - 3)
        head = keep // 2
        tail = keep - head
        return text[:head] + "..." + text[-tail:]

    # -------------------------------------------------------------- messages

    def _set_message(self, key: str, tone: str = "muted", **kwargs) -> None:
        self._message_key = key
        self._message_args = kwargs
        self._message_tone = tone
        self._render_message()

    def _render_message(self) -> None:
        self.message_var.set(self.t(self._message_key, **self._message_args))
        self.message_label.configure(fg=TONE_COLORS.get(self._message_tone, TEXT_MUTED))

    def _message_for_state(self, state: GameState) -> tuple[str, dict, str]:
        if state.gate_state == "missing":
            return "msg_not_found", {}, "muted"
        if state.gate_state == "unsupported":
            return "msg_unsupported", {}, "error"
        if state.gate_state == "error":
            return "msg_scan_failed", {"detail": state.detail or "-"}, "error"
        return "msg_ready", {}, "muted"

    # ------------------------------------------------------------- threading

    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "state":
                    self._on_scan_result(event[1])
                elif kind == "action":
                    self._on_action_result(*event[1:])
        except queue.Empty:
            pass
        self.root.after(60, self._poll_events)

    def _scan_worker(self) -> None:
        try:
            state = scan_game(self.game_dir)
        except Exception as exc:  # last line of defence
            state = GameState(self.game_dir, gate_state="error", detail=str(exc))
        self.events.put(("state", state))

    def _start_scan(self) -> None:
        if self.busy:
            return
        self._set_busy(True)
        self._set_message("msg_scanning", "info")
        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _on_scan_result(self, state: GameState) -> None:
        self._set_busy(False)
        self.state = state
        self._render_state()
        key, args, tone = self._message_for_state(state)
        self._set_message(key, tone, **args)

    def _action_worker(self, action: str, game_dir: Path) -> None:
        outcome_key = "msg_unlock_failed"
        detail = ""
        tone = "error"
        try:
            if is_game_running():
                raise GameRunningError("hoi4.exe is running")
            if action == "unlock":
                code = unlock_game(game_dir)
                mapping = {
                    "unlocked": ("msg_unlocked", "success"),
                    "already_unlocked": ("msg_already_unlocked", "muted"),
                }
            else:
                code = restore_game(game_dir)
                mapping = {
                    "restored": ("msg_restored", "success"),
                    "already_restored": ("msg_already_restored", "muted"),
                }
            outcome_key, tone = mapping[code]
        except GameRunningError:
            outcome_key, tone = "msg_game_running", "error"
        except UnsupportedError:
            outcome_key, tone = "msg_unsupported", "error"
        except Exception as exc:
            outcome_key = (
                "msg_unlock_failed" if action == "unlock" else "msg_restore_failed"
            )
            detail = str(exc)
            tone = "error"
        try:
            state = scan_game(game_dir)
        except Exception as exc:
            state = GameState(game_dir, gate_state="error", detail=str(exc))
        self.events.put(("action", outcome_key, detail, tone, state))

    def _on_action_result(self, key: str, detail: str, tone: str,
                          state: GameState) -> None:
        self._set_busy(False)
        self.state = state
        self._render_state()
        args = {"detail": detail} if detail else {}
        self._set_message(key, tone, **args)

    # --------------------------------------------------------------- actions

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        for button in (self.btn_unlock, self.btn_restore, self.btn_exit):
            button.set_enabled(not busy)
        self.change_link.configure(
            fg=ACCENT_LIGHT if not busy else "#3B4A60",
            cursor="hand2" if not busy else "arrow",
        )

    def _hover_link(self, entering: bool) -> None:
        if self.busy:
            return
        self.change_link.configure(fg="#BFDBFE" if entering else ACCENT_LIGHT)

    def _on_unlock(self) -> None:
        self._start_action("unlock")

    def _on_restore(self) -> None:
        self._start_action("restore")

    def _start_action(self, action: str) -> None:
        if self.busy:
            return
        if not self.game_dir or not (self.game_dir / "hoi4.exe").is_file():
            if not self._choose_game_dir(start_scan=False):
                self._set_message("msg_need_game", "error")
                return
        self._set_busy(True)
        self._set_message("msg_working", "info")
        threading.Thread(
            target=self._action_worker, args=(action, self.game_dir), daemon=True
        ).start()

    def _choose_game_dir(self, *, start_scan: bool = True) -> bool:
        if self.busy:
            return False
        initial = self.game_dir if self.game_dir else Path.home()
        chosen = filedialog.askdirectory(
            parent=self.root, title=self.t("dialog_pick_folder"),
            initialdir=str(initial),
        )
        if not chosen:
            return False
        path = Path(chosen)
        if not (path / "hoi4.exe").is_file():
            self._set_message("msg_dir_invalid", "error")
            return False
        self.game_dir = path.resolve()
        self.cfg["game_dir"] = str(self.game_dir)
        save_config(self.cfg)
        self._set_message("msg_dir_selected", "success")
        if start_scan:
            self._start_scan()
        return True

    def _on_change_folder(self) -> None:
        self._choose_game_dir(start_scan=True)

    def _on_close(self) -> None:
        if self.busy:
            self._set_message("msg_working", "info")
            return
        self.root.destroy()

    # ----------------------------------------------------------------- guide

    def _show_guide(self) -> None:
        if self.guide_window is not None:
            try:
                if self.guide_window.winfo_exists():
                    self.guide_window.lift()
                    self.guide_window.focus_force()
                    return
            except tk.TclError:
                pass
            self.guide_window = None

        window = tk.Toplevel(self.root)
        self.guide_window = window
        window.title(self.t("guide_title"))
        window.configure(bg=BG)
        window.resizable(False, False)
        window.transient(self.root)
        if ICON_PATH.is_file():
            try:
                window.iconbitmap(str(ICON_PATH))
            except tk.TclError:
                pass

        width, height = 700, 640
        window.update_idletasks()
        root_x, root_y = self.root.winfo_rootx(), self.root.winfo_rooty()
        root_w, root_h = self.root.winfo_width(), self.root.winfo_height()
        x = root_x + (root_w - width) // 2
        y = root_y + (root_h - height) // 2
        window.geometry(f"{width}x{height}+{max(0, x)}+{max(0, y)}")

        frame = tk.Frame(window, bg=BG)
        frame.pack(fill="both", expand=True, padx=26, pady=22)
        tk.Label(
            frame, text=self.t("guide_title"), bg=BG, fg=TEXT_MAIN,
            font=self._font(16, "bold"), anchor="w",
        ).pack(anchor="w")
        tk.Label(
            frame, text=self.t("guide_subtitle"), bg=BG, fg=TEXT_MUTED,
            font=self._font(9), anchor="w",
        ).pack(anchor="w", pady=(2, 12))

        body = tk.Frame(frame, bg=BG)
        body.pack(fill="both", expand=True)
        text = tk.Text(
            body, bg=CARD, fg=TEXT_BODY, relief="flat", bd=0, height=1,
            width=1, highlightthickness=0, padx=20, pady=16, wrap="word",
            font=self._font(10), insertbackground=TEXT_MAIN,
            selectbackground="#1D4ED8", spacing1=1, spacing3=5,
        )
        scrollbar = tk.Scrollbar(
            body, orient="vertical", command=text.yview, bg="#172033",
            troughcolor=BG, activebackground="#334155", highlightthickness=0,
            bd=0, relief="flat", width=12,
        )
        text.configure(yscrollcommand=scrollbar.set)
        text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        text.tag_configure("h1", font=self._font(15, "bold"), foreground=TEXT_MAIN,
                           spacing1=2, spacing3=8)
        text.tag_configure("h2", font=self._font(10, "bold"), foreground=ACCENT_LIGHT,
                           spacing1=10, spacing3=3)
        text.tag_configure("body", font=self._font(10), foreground=TEXT_BODY,
                           spacing3=5)

        first = True
        for block in ("zh", "en"):
            if not first:
                text.insert("end", "\n\n")
            first = False
            for tag, content in GUIDE_CONTENT[block]:
                text.insert("end", content + "\n", tag)
        text.configure(state="disabled")

        def on_wheel(event):
            text.yview_scroll(int(-event.delta / 120), "units")

        text.bind("<MouseWheel>", on_wheel)

        close_button = RoundButton(
            frame, self.t("guide_close"), self._close_guide,
            width=180, height=42, fill=ACCENT, hover="#60A5FA", fg="#FFFFFF",
            font=self._font(10, "bold"), canvas_bg=BG,
        )
        close_button.pack(pady=(14, 0))

        window.protocol("WM_DELETE_WINDOW", self._close_guide)
        window.bind("<Escape>", lambda _e: self._close_guide())
        window.grab_set()
        window.focus_force()

    def _close_guide(self) -> None:
        window = self.guide_window
        self.guide_window = None
        if window is None:
            return
        try:
            window.grab_release()
        except tk.TclError:
            pass
        try:
            if window.winfo_exists():
                window.destroy()
        except tk.TclError:
            pass


def main() -> None:
    root = tk.Tk()
    UnlockerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
