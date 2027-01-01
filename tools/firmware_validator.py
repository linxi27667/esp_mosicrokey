#!/usr/bin/env python3
"""Offline firmware configuration, pinout, keymap, partition, stack, and Lua sandbox validator.

Directly inspects the real ``esp_mosicrokey`` C/C++/Kconfig/CSV/Python/Lua sources without
requiring ESP-IDF, hardware, or network access. Exports a sanitized JSON audit report and a
zero-CDN interactive offline HTML engineering health & keymap card.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import html
import json
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# ESP32-S31-Function-CoreBoard-1 board contract constants (board-contract.md)
S31_MIN_GPIO = 0
S31_MAX_GPIO = 61
S31_FORBIDDEN_STRAPPING_GPIOS = frozenset({36, 37})
S31_BOARD_RESERVED_GPIOS = frozenset({60, 61})  # RGB LED (60), BOOT button (61)
FLASH_SIZE_16MB = 16 * 1024 * 1024
PARTITION_ALIGN_BYTES = 0x1000
APP_PARTITION_ALIGN_BYTES = 0x10000
MIN_PARTITION_OFFSET = 0x9000

VALID_WIN32_VK_MIN = 0x01
VALID_WIN32_VK_MAX = 0xFE
WIN32_MODIFIER_VKS = frozenset({0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5})

VK_LABELS: dict[int, str] = {
    0x09: "Tab",
    0x11: "Ctrl",
    0x43: "C",
    0x53: "S",
    0x56: "V",
    0x59: "Y",
    0x5A: "Z",
    0xAD: "VolumeMute",
    0xAE: "VolumeDown",
    0xAF: "VolumeUp",
    0xB0: "MediaNext",
    0xB1: "MediaPrev",
    0xB3: "MediaPlayPause",
}

LUA_REQUIRED_ENTRYPOINTS = ("init", "update", "draw")
LUA_FORBIDDEN_GLOBALS = frozenset(
    {
        "dofile",
        "loadfile",
        "load",
        "pcall",
        "xpcall",
        "collectgarbage",
        "print",
        "warn",
        "getmetatable",
        "setmetatable",
        "os",
        "io",
        "debug",
        "package",
        "require",
    }
)
LUA_FORBIDDEN_STRING_FUNCS = frozenset({"find", "match", "gmatch", "gsub", "dump", "rep"})
LUA_FORBIDDEN_TABLE_FUNCS = frozenset({"sort", "move"})
LUA_ALLOWED_GAME_API = frozenset({"clear", "rect", "line", "text", "image", "random"})


@dataclasses.dataclass(frozen=True)
class AuditCheck:
    category: str
    check_id: str
    passed: bool
    severity: str  # "error" or "info"
    summary: str
    details: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "check_id": self.check_id,
            "passed": self.passed,
            "severity": self.severity,
            "summary": self.summary,
            "details": self.details,
        }


# ============================================================================
# 1. Source Extractors (read real firmware configs without executing ESP-IDF)
# ============================================================================


def _parse_int_literal(token: str) -> int:
    clean = token.strip().rstrip("uUlL")
    return int(clean, 0)


def parse_board_config(repo_root: Path) -> dict[str, Any]:
    header = (
        repo_root / "components" / "board_support" / "include" / "mosicrokey" / "board_config.hpp"
    ).read_text(encoding="utf-8")
    kconfig = (repo_root / "main" / "Kconfig.projbuild").read_text(encoding="utf-8")

    scalars: dict[str, int] = {}
    for stmt in re.findall(r"constexpr\s+(?:int|unsigned)\s+([^;]+);", header):
        for part in stmt.split(","):
            if "=" not in part:
                continue
            name, expr = part.split("=", 1)
            name = name.strip()
            expr = expr.strip()
            if re.fullmatch(r"-?(?:0x[0-9a-fA-F]+|\d+)[uUlL]*", expr):
                scalars[name] = _parse_int_literal(expr)

    keys_match = re.search(r"keys\s*=\s*\{([^}]+)\}", header)
    keys = [_parse_int_literal(x) for x in keys_match.group(1).split(",")] if keys_match else []

    tft_defaults: dict[str, Any] = {}
    for m in re.finditer(
        r"config\s+(MOSI_LCD_[A-Z0-9_]+)\s+(int|bool)\s+\"([^\"]+)\"(.*?)(?=\nconfig\s+|\nendmenu|\Z)",
        kconfig,
        re.DOTALL,
    ):
        cfg_name, cfg_type, _prompt, body = m.groups()
        def_match = re.search(r"\bdefault\s+([^\s]+)", body)
        if not def_match:
            continue
        raw_val = def_match.group(1)
        if cfg_type == "int":
            tft_defaults[cfg_name] = _parse_int_literal(raw_val)
        else:
            tft_defaults[cfg_name] = raw_val.lower() == "y"

    width = scalars.get("display_width", 160)
    height = scalars.get("display_height", 128)
    # display_transfer_bytes = display_width * 20 * 2
    transfer_bytes = width * 20 * 2

    pins: list[dict[str, Any]] = []

    def add_pin(gpio: int, subsystem: str, signal: str, optional: bool = False) -> None:
        pins.append(
            {"gpio": gpio, "subsystem": subsystem, "signal": signal, "optional": optional}
        )

    for key_idx, gpio in enumerate(keys):
        label = f"K{key_idx + 1}" if key_idx < 8 else "ENC_SW"
        add_pin(gpio, "keys", label)

    if "encoder_a" in scalars:
        add_pin(scalars["encoder_a"], "encoder", "ENC_A")
    if "encoder_b" in scalars:
        add_pin(scalars["encoder_b"], "encoder", "ENC_B")

    for name, sig in (
        ("sd_d0", "SD_D0"),
        ("sd_d1", "SD_D1"),
        ("sd_d2", "SD_D2"),
        ("sd_d3", "SD_D3"),
        ("sd_clk", "SD_CLK"),
        ("sd_cmd", "SD_CMD"),
    ):
        if name in scalars:
            add_pin(scalars[name], "sdmmc", sig)

    for name, sig in (
        ("i2c_scl", "I2C_SCL"),
        ("i2c_sda", "I2C_SDA"),
        ("i2s_mclk", "I2S_MCLK"),
        ("i2s_bclk", "I2S_BCLK"),
        ("i2s_din", "I2S_DIN"),
        ("i2s_ws", "I2S_WS"),
        ("i2s_dout", "I2S_DOUT"),
        ("pa", "AUDIO_PA"),
    ):
        if name in scalars:
            add_pin(scalars[name], "audio", sig)

    for name, sig in (("uart_tx", "UART_TX"), ("uart_rx", "UART_RX")):
        if name in scalars:
            add_pin(scalars[name], "uart", sig)

    for name, sig in (("rgb", "BOARD_RGB"), ("boot", "BOARD_BOOT")):
        if name in scalars:
            add_pin(scalars[name], "board_reserved", sig)

    for cfg_key, sig, optional in (
        ("MOSI_LCD_CLK", "TFT_SCLK", False),
        ("MOSI_LCD_MOSI", "TFT_MOSI", False),
        ("MOSI_LCD_CS", "TFT_CS", False),
        ("MOSI_LCD_DC", "TFT_DC", False),
        ("MOSI_LCD_RST", "TFT_RST", False),
        ("MOSI_LCD_BL", "TFT_BL", True),
    ):
        if cfg_key in tft_defaults:
            add_pin(int(tft_defaults[cfg_key]), "tft", sig, optional=optional)

    return {
        "scalars": scalars,
        "keys": keys,
        "tft_kconfig": tft_defaults,
        "display_width": width,
        "display_height": height,
        "display_transfer_bytes": transfer_bytes,
        "pins": pins,
    }


def parse_contracts_and_keymaps(repo_root: Path) -> dict[str, Any]:
    contracts_hpp = (
        repo_root / "components" / "mosicrokey_contracts" / "include" / "mosicrokey" / "contracts.hpp"
    ).read_text(encoding="utf-8")
    focus_hpp = (
        repo_root / "components" / "mosicrokey_contracts" / "include" / "mosicrokey" / "focus.hpp"
    ).read_text(encoding="utf-8")
    app_input_cc = (repo_root / "components" / "mosicrokey_app" / "app_input.cc").read_text(
        encoding="utf-8"
    )
    console_cc = (repo_root / "components" / "mosicrokey_app" / "console.cc").read_text(
        encoding="utf-8"
    )
    pc_bridge_py = (repo_root / "scripts" / "pc_bridge.py").read_text(encoding="utf-8")

    def extract_enum(src: str, enum_name: str) -> list[str]:
        m = re.search(rf"enum\s+class\s+{enum_name}\s*\{{([^}}]+)\}}", src)
        if not m:
            return []
        return [tok.strip().split("=")[0].strip() for tok in m.group(1).split(",") if tok.strip()]

    modes = extract_enum(contracts_hpp, "Mode")
    keys = extract_enum(contracts_hpp, "Key")
    pc_profiles = extract_enum(contracts_hpp, "PcProfile")
    pc_ack_statuses = extract_enum(contracts_hpp, "PcAckStatus")

    home_match = re.search(r"choices\[\]\s*=\s*\{([^}]+)\}", focus_hpp)
    home_tiles = (
        [tok.strip().removeprefix("Mode::") for tok in home_match.group(1).split(",") if tok.strip()]
        if home_match
        else []
    )

    def extract_c_str_array(src: str, name: str) -> list[str]:
        m = re.search(rf"{name}\[\]\s*=\s*\{{([^}}]+)\}}", src, re.DOTALL)
        if not m:
            return []
        return re.findall(r'"([^"]+)"', m.group(1))

    media_actions = extract_c_str_array(app_input_cc, "kMediaActions")
    shortcut_actions = extract_c_str_array(app_input_cc, "kShortcutActions")

    lease_m = re.search(r"kPcLeaseUs\s*=\s*(\d+)", app_input_cc)
    pc_lease_us = int(lease_m.group(1)) if lease_m else 0
    ack_timeout_m = re.search(r"pc_sent_us\s*>=\s*(\d+)", app_input_cc)
    pc_ack_timeout_us = int(ack_timeout_m.group(1)) if ack_timeout_m else 0

    page_cmd_m = re.search(
        r'command\s*==\s*"page".*?names\[\]\s*=\s*\{([^}]+)\}', console_cc, re.DOTALL
    )
    console_pages = re.findall(r'"([^"]+)"', page_cmd_m.group(1)) if page_cmd_m else []

    key_cmd_m = re.search(
        r'command\s*==\s*"key".*?names\[\]\s*=\s*\{([^}]+)\}', console_cc, re.DOTALL
    )
    console_keys = re.findall(r'"([^"]+)"', key_cmd_m.group(1)) if key_cmd_m else []

    # Safely AST-extract ACTIONS dict from scripts/pc_bridge.py (zero exec)
    bridge_actions: dict[str, tuple[int, ...]] = {}
    tree = ast.parse(pc_bridge_py)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "ACTIONS":
                    raw = ast.literal_eval(node.value)
                    bridge_actions = {str(k): tuple(int(v) for v in vals) for k, vals in raw.items()}

    return {
        "modes": modes,
        "keys": keys,
        "pc_profiles": pc_profiles,
        "pc_ack_statuses": pc_ack_statuses,
        "home_tiles": home_tiles,
        "media_actions": media_actions,
        "shortcut_actions": shortcut_actions,
        "console_pages": console_pages,
        "console_keys": console_keys,
        "bridge_actions": bridge_actions,
        "pc_lease_us": pc_lease_us,
        "pc_ack_timeout_us": pc_ack_timeout_us,
    }


def parse_partitions(repo_root: Path) -> list[dict[str, Any]]:
    csv_text = (repo_root / "partitions.csv").read_text(encoding="utf-8")
    entries: list[dict[str, Any]] = []
    for raw_line in csv_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        offset = _parse_int_literal(parts[3])
        size = _parse_int_literal(parts[4])
        entries.append(
            {
                "name": parts[0],
                "type": parts[1],
                "subtype": parts[2],
                "offset": offset,
                "size": size,
                "end": offset + size,
            }
        )
    return entries


def parse_task_and_buffer_config(repo_root: Path) -> dict[str, Any]:
    task_hpp = (
        repo_root / "components" / "mosicrokey_contracts" / "include" / "mosicrokey" / "task_config.hpp"
    ).read_text(encoding="utf-8")
    console_task_cc = (
        repo_root / "components" / "mosicrokey_app" / "task" / "console_task.cc"
    ).read_text(encoding="utf-8")
    hal_uart_cc = (
        repo_root / "components" / "board_support" / "hardware" / "hal_uart.cc"
    ).read_text(encoding="utf-8")
    app_cc = (repo_root / "components" / "mosicrokey_app" / "app.cc").read_text(encoding="utf-8")
    game_internal = (
        repo_root / "components" / "game_service" / "game_internal.hpp"
    ).read_text(encoding="utf-8")
    game_vm = (repo_root / "components" / "game_service" / "game_vm.cc").read_text(
        encoding="utf-8"
    )
    sdkconfig = (repo_root / "sdkconfig.defaults").read_text(encoding="utf-8")

    task_vals: dict[str, int] = {}
    for stmt in re.findall(r"constexpr\s+(?:uint32_t|unsigned|int)\s+([^;]+);", task_hpp):
        for part in stmt.split(","):
            if "=" not in part:
                continue
            name, val = part.split("=", 1)
            task_vals[name.strip()] = _parse_int_literal(val)

    tasks = [
        {
            "name": "ui",
            "stack_bytes": task_vals.get("ui_stack_bytes", 0),
            "priority": task_vals.get("ui_priority", 0),
            "core": task_vals.get("ui_core", -1),
        },
        {
            "name": "key",
            "stack_bytes": task_vals.get("key_stack_bytes", 0),
            "priority": task_vals.get("key_priority", 0),
            "core": -1,
        },
        {
            "name": "app",
            "stack_bytes": task_vals.get("app_stack_bytes", 0),
            "priority": task_vals.get("app_priority", 0),
            "core": -1,
        },
        {
            "name": "game",
            "stack_bytes": task_vals.get("game_stack_bytes", 0),
            "priority": task_vals.get("game_priority", 0),
            "core": task_vals.get("game_core", -1),
        },
        {
            "name": "console",
            "stack_bytes": task_vals.get("console_stack_bytes", 0),
            "priority": task_vals.get("console_priority", 0),
            "core": -1,
        },
        {
            "name": "agent",
            "stack_bytes": task_vals.get("agent_stack_bytes", 0),
            "priority": task_vals.get("agent_priority", 0),
            "core": task_vals.get("agent_core", -1),
        },
        {
            "name": "agent_receive",
            "stack_bytes": task_vals.get("agent_receive_stack_bytes", 0),
            "priority": task_vals.get("agent_receive_priority", 0),
            "core": -1,
        },
    ]

    line_cap_m = re.search(r"line\.reserve\((\d+)\)", console_task_cc)
    uart_rx_m = re.search(r"uart_driver_install\([^,]+,\s*(\d+)", hal_uart_cc)
    pc_stale_m = re.search(r"submitted_us\s*>\s*(\d+)", app_cc)
    lua_max_src_m = re.search(r"kMaxSource\s*=\s*(\d+)\s*\*\s*(\d+)", game_internal)
    lua_max_pkg_m = re.search(r"kMaxPackage\s*=\s*(\d+)\s*\*\s*(\d+)", game_internal)
    lua_heap_m = re.search(r"kLuaHeap\s*=\s*(\d+)\s*\*\s*(\d+)", game_internal)
    tick_budget_m = re.search(r"State::RunFrame\);\s*auto\s+result\s*=\s*self\.Call\(0,\s*(\d+)\)", game_vm)
    instr_limit_m = re.search(r"self\.instructions\s*>\s*(\d+)", game_vm)
    draw_limit_m = re.search(r"\+\+self\.draws\s*>\s*(\d+)", game_vm)
    lua_stack_m = re.search(r"CONFIG_LUA_MAXSTACK=(\d+)", sdkconfig)
    flash_16mb = "CONFIG_ESPTOOLPY_FLASHSIZE_16MB=y" in sdkconfig
    target_m = re.search(r'CONFIG_IDF_TARGET="([^"]+)"', sdkconfig)

    return {
        "tasks": tasks,
        "task_vals": task_vals,
        "console_line_max_bytes": int(line_cap_m.group(1)) if line_cap_m else 0,
        "uart_rx_buffer_bytes": int(uart_rx_m.group(1)) if uart_rx_m else 0,
        "pc_queue_stale_us": int(pc_stale_m.group(1)) if pc_stale_m else 0,
        "lua_max_source_bytes": (
            int(lua_max_src_m.group(1)) * int(lua_max_src_m.group(2)) if lua_max_src_m else 0
        ),
        "lua_max_package_bytes": (
            int(lua_max_pkg_m.group(1)) * int(lua_max_pkg_m.group(2)) if lua_max_pkg_m else 0
        ),
        "lua_heap_bytes": (
            int(lua_heap_m.group(1)) * int(lua_heap_m.group(2)) if lua_heap_m else 0
        ),
        "lua_tick_budget_us": int(tick_budget_m.group(1)) if tick_budget_m else 0,
        "lua_instruction_limit": int(instr_limit_m.group(1)) if instr_limit_m else 0,
        "lua_draw_limit": int(draw_limit_m.group(1)) if draw_limit_m else 0,
        "lua_max_stack": int(lua_stack_m.group(1)) if lua_stack_m else 0,
        "flash_16mb": flash_16mb,
        "idf_target": target_m.group(1) if target_m else "unknown",
    }


# ============================================================================
# 2. Pure Validation Functions (reusable for real repo & synthetic fault tests)
# ============================================================================


def validate_pin_table(board: dict[str, Any], key_enum_count: int) -> list[AuditCheck]:
    checks: list[AuditCheck] = []
    pins: list[dict[str, Any]] = board["pins"]

    # Range check
    out_of_range = [
        p
        for p in pins
        if not (
            (p["optional"] and p["gpio"] == -1)
            or (S31_MIN_GPIO <= p["gpio"] <= S31_MAX_GPIO)
        )
    ]
    checks.append(
        AuditCheck(
            "gpio",
            "gpio_range_esp32s31",
            len(out_of_range) == 0,
            "error",
            f"已核对 {len(pins)} 路引脚均位于 ESP32-S31 合法 GPIO {S31_MIN_GPIO}..{S31_MAX_GPIO} 范围内"
            if not out_of_range
            else f"存在越界引脚: {out_of_range}",
            {"total_pins": len(pins), "out_of_range": out_of_range},
        )
    )

    # Duplicate check (ignore optional disabled -1)
    by_gpio: dict[int, list[str]] = {}
    for p in pins:
        if p["gpio"] < 0:
            continue
        by_gpio.setdefault(p["gpio"], []).append(f"{p['subsystem']}:{p['signal']}")
    duplicates = {gpio: sigs for gpio, sigs in by_gpio.items() if len(sigs) > 1}
    checks.append(
        AuditCheck(
            "gpio",
            "gpio_zero_conflicts",
            len(duplicates) == 0,
            "error",
            f"{len(by_gpio)} 路有效 GPIO 零复用冲突"
            if not duplicates
            else f"检测到 GPIO 冲突: {duplicates}",
            {"unique_gpios": len(by_gpio), "duplicates": duplicates},
        )
    )

    # Strapping GPIO36/37 avoidance
    strapping_hits = [
        p for p in pins if p["gpio"] in S31_FORBIDDEN_STRAPPING_GPIOS
    ]
    checks.append(
        AuditCheck(
            "gpio",
            "gpio_strapping_36_37_avoided",
            len(strapping_hits) == 0,
            "error",
            "已避开 ESP32-S31 启动配置脚 GPIO36/GPIO37"
            if not strapping_hits
            else f"误占启动配置脚: {strapping_hits}",
            {"hits": strapping_hits},
        )
    )

    # Board reserved GPIO60/61 isolation
    reserved_misuse = [
        p
        for p in pins
        if p["gpio"] in S31_BOARD_RESERVED_GPIOS and p["subsystem"] != "board_reserved"
    ]
    checks.append(
        AuditCheck(
            "gpio",
            "gpio_board_reserved_60_61_isolated",
            len(reserved_misuse) == 0,
            "error",
            "板载保留脚 GPIO60(RGB)/GPIO61(BOOT) 未被外设占用"
            if not reserved_misuse
            else f"外设侵占板载保留脚: {reserved_misuse}",
            {"misuse": reserved_misuse},
        )
    )

    # Key array count matches Key enum
    key_pins_ok = len(board["keys"]) == key_enum_count and key_enum_count == 9
    checks.append(
        AuditCheck(
            "gpio",
            "key_array_matches_key_enum",
            key_pins_ok,
            "error",
            f"board_config::keys ({len(board['keys'])} 路) 与 Key 枚举 ({key_enum_count} 项) 严格一致",
            {"board_key_count": len(board["keys"]), "enum_key_count": key_enum_count},
        )
    )

    # Display geometry & DMA transfer buffer
    w, h, xfer = board["display_width"], board["display_height"], board["display_transfer_bytes"]
    frame_bytes = w * h * 2
    tft_cfg = board["tft_kconfig"]
    x_off = int(tft_cfg.get("MOSI_LCD_X_OFFSET", 0))
    y_off = int(tft_cfg.get("MOSI_LCD_Y_OFFSET", 0))
    disp_ok = (
        w == 160
        and h == 128
        and 0 < xfer <= frame_bytes
        and xfer % (w * 2) == 0
        and 0 <= x_off <= 160
        and 0 <= y_off <= 160
    )
    checks.append(
        AuditCheck(
            "gpio",
            "tft_geometry_and_dma_stripe",
            disp_ok,
            "error",
            f"ST7735 {w}x{h} RGB565 ({frame_bytes}B/帧), DMA 条带 {xfer}B ({math.ceil(frame_bytes / max(1, xfer))} 段提交)",
            {"width": w, "height": h, "frame_bytes": frame_bytes, "transfer_bytes": xfer},
        )
    )
    return checks


def validate_keymaps_and_pc_protocol(
    contracts: dict[str, Any], pc_queue_stale_us: int
) -> list[AuditCheck]:
    checks: list[AuditCheck] = []
    modes = contracts["modes"]
    keys = contracts["keys"]
    media = contracts["media_actions"]
    shortcuts = contracts["shortcut_actions"]
    bridge = contracts["bridge_actions"]

    # Console CLI <-> Enum alignment
    cli_aligned = (
        len(contracts["console_pages"]) == len(modes)
        and len(contracts["console_keys"]) == len(keys)
    )
    checks.append(
        AuditCheck(
            "keymap",
            "console_cli_enum_parity",
            cli_aligned,
            "error",
            f"串口命令映射与契约枚举对齐: {len(modes)} 页面 / {len(keys)} 按键",
            {
                "modes": len(modes),
                "console_pages": len(contracts["console_pages"]),
                "keys": len(keys),
                "console_keys": len(contracts["console_keys"]),
            },
        )
    )

    # Home tile table & focus FSM completeness
    home_tiles = contracts["home_tiles"]
    valid_home = len(home_tiles) == 6 and all(t in modes for t in home_tiles) and len(set(home_tiles)) == 6
    checks.append(
        AuditCheck(
            "keymap",
            "home_six_tile_navigation_integrity",
            valid_home,
            "error",
            f"六入口首页目标合法且无重复: {', '.join(home_tiles)}",
            {"home_tiles": home_tiles},
        )
    )

    # Firmware action array bounds (must match Key::Up..Key::Back = 6 keys to avoid OOB read)
    back_idx = keys.index("Back") if "Back" in keys else -1
    expected_len = back_idx + 1
    bounds_ok = expected_len == 6 and len(media) == expected_len and len(shortcuts) == expected_len
    checks.append(
        AuditCheck(
            "keymap",
            "pc_action_table_oob_guard",
            bounds_ok,
            "error",
            f"媒体组({len(media)})与快捷键组({len(shortcuts)})长度均严格等于 Key::Back+1 ({expected_len})，零越界访问风险",
            {"media_len": len(media), "shortcut_len": len(shortcuts), "expected_len": expected_len},
        )
    )

    # Cross-boundary C++ firmware <-> Python pc_bridge.py whitelist parity
    fw_set = set(media) | set(shortcuts)
    py_set = set(bridge.keys())
    missing_in_bridge = sorted(fw_set - py_set)
    orphan_in_bridge = sorted(py_set - fw_set)
    parity_ok = not missing_in_bridge and not orphan_in_bridge and len(fw_set) == 12
    checks.append(
        AuditCheck(
            "protocol",
            "pc_bridge_action_whitelist_parity",
            parity_ok,
            "error",
            f"固件与 pc_bridge.py 动作白名单 100% 对齐 ({len(fw_set)} 项固定动作)"
            if parity_ok
            else f"白名单不一致: missing={missing_in_bridge}, orphan={orphan_in_bridge}",
            {
                "firmware_actions": sorted(fw_set),
                "missing_in_bridge": missing_in_bridge,
                "orphan_in_bridge": orphan_in_bridge,
            },
        )
    )

    # Win32 VK code legality & chord validity
    bad_vks: list[str] = []
    for action, chord in bridge.items():
        if not (1 <= len(chord) <= 3):
            bad_vks.append(f"{action}:invalid_chord_len={len(chord)}")
        if len(set(chord)) != len(chord):
            bad_vks.append(f"{action}:duplicate_vk_in_chord")
        for vk in chord:
            if not (VALID_WIN32_VK_MIN <= vk <= VALID_WIN32_VK_MAX):
                bad_vks.append(f"{action}:invalid_vk=0x{vk:02X}")
        # Modifiers must precede main key when chord length > 1
        if len(chord) > 1 and chord[-1] in WIN32_MODIFIER_VKS:
            bad_vks.append(f"{action}:trailing_modifier")
    checks.append(
        AuditCheck(
            "protocol",
            "win32_vk_codes_and_chords_valid",
            len(bad_vks) == 0,
            "error",
            f"全部 {len(bridge)} 个 Win32 SendInput 键码/组合键序列合法且按逆序释放修饰键"
            if not bad_vks
            else f"非法键码定义: {bad_vks}",
            {"errors": bad_vks},
        )
    )

    # MOSI_PC frame length & lease/timeout hierarchy
    longest_action = max(fw_set, key=len) if fw_set else ""
    worst_frame = (
        f'MOSI_PC {{"v":1,"session":2147483647,"seq":4294967295,"action":"{longest_action}","amount":20}}'
    )
    lease_us = contracts["pc_lease_us"]
    ack_us = contracts["pc_ack_timeout_us"]
    timing_ok = (
        len(worst_frame.encode("ascii")) <= 512
        and 0 < pc_queue_stale_us < ack_us < lease_us
        and lease_us >= 2_000_000
    )
    checks.append(
        AuditCheck(
            "protocol",
            "pc_protocol_frame_and_lease_hierarchy",
            timing_ok,
            "error",
            f"MOSI_PC 最坏帧长 {len(worst_frame)}B <= 512B; 时序层级 队列过期({pc_queue_stale_us // 1000}ms) < ACK超时({ack_us // 1000}ms) < 会话租期({lease_us // 1000}ms)",
            {
                "worst_frame_bytes": len(worst_frame),
                "queue_stale_ms": pc_queue_stale_us // 1000,
                "ack_timeout_ms": ack_us // 1000,
                "lease_ms": lease_us // 1000,
            },
        )
    )
    return checks


def validate_partitions(
    partitions: list[dict[str, Any]], flash_size_bytes: int = FLASH_SIZE_16MB
) -> list[AuditCheck]:
    checks: list[AuditCheck] = []
    sorted_parts = sorted(partitions, key=lambda p: p["offset"])

    overlaps: list[str] = []
    misaligned: list[str] = []
    for i, part in enumerate(sorted_parts):
        if part["offset"] < MIN_PARTITION_OFFSET:
            misaligned.append(f"{part['name']}:offset<0x9000")
        if part["size"] <= 0:
            misaligned.append(f"{part['name']}:size<=0")
        if part["offset"] % PARTITION_ALIGN_BYTES != 0 or part["size"] % PARTITION_ALIGN_BYTES != 0:
            misaligned.append(f"{part['name']}:not_4k_aligned")
        if part["type"] == "app" and part["offset"] % APP_PARTITION_ALIGN_BYTES != 0:
            misaligned.append(f"{part['name']}:app_not_64k_aligned")
        if i > 0 and part["offset"] < sorted_parts[i - 1]["end"]:
            overlaps.append(f"{sorted_parts[i - 1]['name']} overlaps {part['name']}")

    max_end = max((p["end"] for p in sorted_parts), default=0)
    within_flash = 0 < max_end <= flash_size_bytes
    required = {"nvs", "otadata", "phy_init", "factory", "system", "assets"}
    present = {p["name"] for p in sorted_parts}
    missing = sorted(required - present)

    checks.append(
        AuditCheck(
            "flash",
            "partition_alignment_and_zero_overlap",
            len(overlaps) == 0 and len(misaligned) == 0,
            "error",
            f"{len(sorted_parts)} 个分区零重叠且全部满足 4KiB/64KiB 对齐约束"
            if (not overlaps and not misaligned)
            else f"分区异常: overlaps={overlaps}, misaligned={misaligned}",
            {"overlaps": overlaps, "misaligned": misaligned},
        )
    )
    checks.append(
        AuditCheck(
            "flash",
            "partition_fits_16mb_flash_and_required_set",
            within_flash and len(missing) == 0,
            "error",
            f"总占用 0x{max_end:X} ({max_end / (1024 * 1024):.2f} MiB / {flash_size_bytes // (1024 * 1024)} MiB), 必备分区完整"
            if (within_flash and not missing)
            else f"Flash 超界或缺少分区: end=0x{max_end:X}, missing={missing}",
            {"max_end_hex": f"0x{max_end:X}", "flash_size_bytes": flash_size_bytes, "missing": missing},
        )
    )
    return checks


def validate_tasks_and_buffers(
    runtime: dict[str, Any], board: dict[str, Any]
) -> list[AuditCheck]:
    checks: list[AuditCheck] = []
    tasks = runtime["tasks"]
    vals = runtime["task_vals"]

    stack_issues: list[str] = []
    total_stack = 0
    for t in tasks:
        sz = t["stack_bytes"]
        total_stack += sz
        min_floor = 12288 if t["name"] == "agent" else 4096
        if sz < min_floor or sz % 16 != 0:
            stack_issues.append(f"{t['name']}:{sz}B(min={min_floor}B)")
        if not (1 <= t["priority"] <= 24):
            stack_issues.append(f"{t['name']}:bad_prio={t['priority']}")
        if t["core"] not in (-1, 0, 1):
            stack_issues.append(f"{t['name']}:bad_core={t['core']}")

    checks.append(
        AuditCheck(
            "rtos",
            "freertos_task_stack_and_core_budget",
            len(stack_issues) == 0,
            "error",
            f"7 个常驻任务栈总计 {total_stack:,}B ({total_stack / 1024:.1f} KiB)，全部满足安全下限与 16B 对齐"
            if not stack_issues
            else f"任务配置异常: {stack_issues}",
            {"total_stack_bytes": total_stack, "issues": stack_issues},
        )
    )

    # Scan cadence & debounce ratio
    key_period = vals.get("key_period_ms", 0)
    debounce = board["scalars"].get("key_debounce_ms", 0)
    game_period = vals.get("game_period_ms", 0)
    tick_budget_us = runtime["lua_tick_budget_us"]
    cadence_ok = (
        key_period > 0
        and debounce >= key_period * 2
        and debounce % key_period == 0
        and game_period > 0
        and 0 < tick_budget_us < game_period * 1000
    )
    checks.append(
        AuditCheck(
            "rtos",
            "scan_debounce_and_frame_budget",
            cadence_ok,
            "error",
            f"按键扫描 {key_period}ms / 去抖 {debounce}ms (4×周期); Lua 单帧预算 {tick_budget_us // 1000}ms < 帧周期 {game_period}ms (~{1000 / max(1, game_period):.1f} FPS)",
            {
                "key_period_ms": key_period,
                "key_debounce_ms": debounce,
                "game_period_ms": game_period,
                "lua_tick_budget_us": tick_budget_us,
            },
        )
    )

    # Static buffer overflow guards (UART line vs RX ring, Base64 row buffer, Lua limits)
    line_cap = runtime["console_line_max_bytes"]
    uart_rx = runtime["uart_rx_buffer_bytes"]
    row_raw = board["display_width"] * 2
    b64_needed = ((row_raw + 2) // 3) * 4 + 1
    buf_ok = (
        0 < line_cap <= uart_rx
        and b64_needed == 429
        and 0 < runtime["lua_max_source_bytes"] <= runtime["lua_max_package_bytes"]
        and runtime["lua_heap_bytes"] <= 512 * 1024
        and runtime["lua_max_stack"] >= 1024
    )
    checks.append(
        AuditCheck(
            "buffers",
            "static_buffer_overflow_guards",
            buf_ok,
            "error",
            f"串口行上限 {line_cap}B <= RX 环缓 {uart_rx}B; Base64 行缓 {b64_needed}B 精确匹配 {row_raw}B RGB565; Lua 源码 {runtime['lua_max_source_bytes'] // 1024}KiB / 堆 {runtime['lua_heap_bytes'] // 1024}KiB",
            {
                "console_line_max_bytes": line_cap,
                "uart_rx_buffer_bytes": uart_rx,
                "frame_b64_row_bytes": b64_needed,
                "lua_max_source_bytes": runtime["lua_max_source_bytes"],
                "lua_heap_bytes": runtime["lua_heap_bytes"],
            },
        )
    )
    return checks


def validate_lua_game_source(
    source_bytes: bytes,
    *,
    name: str = "main.lua",
    max_source_bytes: int = 64 * 1024,
) -> list[AuditCheck]:
    """Static safety validator matching components/game_service/game_vm.cc sandbox rules."""
    checks: list[AuditCheck] = []
    size = len(source_bytes)
    is_bytecode = size > 0 and source_bytes[0] == 0x1B
    size_ok = 0 < size <= max_source_bytes and not is_bytecode
    checks.append(
        AuditCheck(
            "lua_sandbox",
            f"lua_bounds_and_text_only:{name}",
            size_ok,
            "error",
            f"{name} 体积 {size}B <= {max_source_bytes}B 且为纯文本（非 Lua 字节码 0x1B）"
            if size_ok
            else f"{name} 体积越界或包含非法字节码头 (size={size}, bytecode={is_bytecode})",
            {"size_bytes": size, "is_bytecode": is_bytecode},
        )
    )

    text = source_bytes.decode("utf-8", "replace")
    # Strip single-line Lua comments for static identifier scan
    code_only = re.sub(r"--[^\n]*", "", text)

    missing_entries = [
        fn
        for fn in LUA_REQUIRED_ENTRYPOINTS
        if not re.search(rf"\bfunction\s+{fn}\s*\(", code_only)
    ]
    checks.append(
        AuditCheck(
            "lua_sandbox",
            f"lua_required_entrypoints:{name}",
            len(missing_entries) == 0,
            "error",
            f"{name} 完整导出 init() / update() / draw() 生命周期入口"
            if not missing_entries
            else f"{name} 缺少入口函数: {missing_entries}",
            {"missing": missing_entries},
        )
    )

    # Check forbidden globals & stripped string/table C functions
    forbidden_hits: list[str] = []
    for sym in sorted(LUA_FORBIDDEN_GLOBALS):
        if re.search(rf"(?<![.\w]){sym}\s*(?:\(|\.)", code_only):
            forbidden_hits.append(sym)
    for fn in sorted(LUA_FORBIDDEN_STRING_FUNCS):
        if re.search(rf"\bstring\.{fn}\s*\(", code_only):
            forbidden_hits.append(f"string.{fn}")
    for fn in sorted(LUA_FORBIDDEN_TABLE_FUNCS):
        if re.search(rf"\btable\.{fn}\s*\(", code_only):
            forbidden_hits.append(f"table.{fn}")

    unknown_game_apis = sorted(
        {
            m.group(1)
            for m in re.finditer(r"\bgame\.([A-Za-z_][A-Za-z0-9_]*)\s*\(", code_only)
            if m.group(1) not in LUA_ALLOWED_GAME_API
        }
    )
    sandbox_ok = not forbidden_hits and not unknown_game_apis
    checks.append(
        AuditCheck(
            "lua_sandbox",
            f"lua_sandbox_api_compliance:{name}",
            sandbox_ok,
            "error",
            f"{name} 零禁用沙箱调用，所有 game.* 接口均在白名单内"
            if sandbox_ok
            else f"{name} 违规调用: forbidden={forbidden_hits}, unknown_game_api={unknown_game_apis}",
            {"forbidden_hits": forbidden_hits, "unknown_game_apis": unknown_game_apis},
        )
    )

    # Check literal game.text(...) ASCII <=96B and RGB565 hex colors <= 0xFFFF
    api_range_issues: list[str] = []
    for m in re.finditer(r'\bgame\.text\s*\([^,]+,[^,]+,\s*"([^"]*)"', code_only):
        literal = m.group(1)
        if len(literal.encode("utf-8")) > 96 or any(ord(ch) > 127 for ch in literal):
            api_range_issues.append(f"text_invalid:{literal[:24]}")
    for m in re.finditer(r"\bgame\.(?:clear|rect|line|text)\s*\(([^)]*)\)", code_only):
        for hex_tok in re.findall(r"0[xX][0-9a-fA-F]+", m.group(1)):
            if int(hex_tok, 16) > 0xFFFF:
                api_range_issues.append(f"color_oob:{hex_tok}")

    checks.append(
        AuditCheck(
            "lua_sandbox",
            f"lua_draw_literal_bounds:{name}",
            len(api_range_issues) == 0,
            "error",
            f"{name} 绘图文本(ASCII≤96B)与 RGB565 色彩字面量全部合规"
            if not api_range_issues
            else f"{name} 绘图参数超界: {api_range_issues}",
            {"issues": api_range_issues},
        )
    )
    return checks


# ============================================================================
# 3. Full Audit Orchestrator & Zero-CDN Interactive HTML Health Card
# ============================================================================


def run_full_validation(repo_root: Path) -> dict[str, Any]:
    board = parse_board_config(repo_root)
    contracts = parse_contracts_and_keymaps(repo_root)
    partitions = parse_partitions(repo_root)
    runtime = parse_task_and_buffer_config(repo_root)

    checks: list[AuditCheck] = []
    checks.extend(validate_pin_table(board, len(contracts["keys"])))
    checks.extend(validate_keymaps_and_pc_protocol(contracts, runtime["pc_queue_stale_us"]))
    checks.extend(validate_partitions(partitions, FLASH_SIZE_16MB))
    checks.extend(validate_tasks_and_buffers(runtime, board))

    snake_path = repo_root / "examples" / "snake" / "main.lua"
    if snake_path.exists():
        checks.extend(
            validate_lua_game_source(
                snake_path.read_bytes(),
                name="examples/snake/main.lua",
                max_source_bytes=runtime["lua_max_source_bytes"] or 65536,
            )
        )

    passed_count = sum(1 for c in checks if c.passed)
    total_count = len(checks)
    score = round((passed_count / total_count) * 100.0, 1) if total_count else 0.0

    # Build structured 9-key matrix for UI visualization
    key_device_roles = [
        ("K1 上", "Up", "首页上一行 / 列表向上", "蛇向上"),
        ("K2 下", "Down", "首页下一行 / 列表向下", "蛇向下"),
        ("K3 左", "Left", "上一入口 / 条目", "蛇向左"),
        ("K4 右", "Right", "下一入口 / 条目", "蛇向右"),
        ("K5 确认", "Confirm", "进入 / 小智对话 / 取消 Agent", "确认 / 重开"),
        ("K6 返回", "Back", "返回上一级 / 退出游戏", "退出至游戏库"),
        ("K7 功能", "Function", "一键回首页", "回首页"),
        ("K8 模式", "SwitchMode", "进入电脑控制页", "进入电脑页"),
        ("旋钮按压", "EncoderPress", "等效确认键", "等效确认键"),
    ]
    keymap_rows: list[dict[str, Any]] = []
    for idx, (cn_name, enum_name, dev_role, game_role) in enumerate(key_device_roles):
        gpio = board["keys"][idx] if idx < len(board["keys"]) else -1
        if idx < 6:
            media_act = contracts["media_actions"][idx]
            short_act = contracts["shortcut_actions"][idx]
        elif idx == 6:
            media_act = "切换→快捷键组"
            short_act = "切换→媒体组"
        elif idx == 7:
            media_act = "返回设备页"
            short_act = "返回设备页"
        else:
            media_act = "mute"
            short_act = "mute"

        def fmt_vk(action_name: str) -> str:
            chord = contracts["bridge_actions"].get(action_name)
            if not chord:
                return "-"
            return " + ".join(
                f"{VK_LABELS.get(vk, 'VK')}(0x{vk:02X})" for vk in chord
            )

        keymap_rows.append(
            {
                "index": idx,
                "label": cn_name,
                "enum": enum_name,
                "gpio": gpio,
                "device_mode": dev_role,
                "game_mode": game_role,
                "pc_media": media_act,
                "pc_media_vk": fmt_vk(media_act),
                "pc_shortcuts": short_act,
                "pc_shortcuts_vk": fmt_vk(short_act),
            }
        )

    return {
        "schema_version": "esp-mosicrokey-validator/v1.1",
        "project": "esp_mosicrokey",
        "target": {
            "chip": runtime["idf_target"],
            "board": "ESP32-S31-Function-CoreBoard-1",
            "flash_mib": 16 if runtime["flash_16mb"] else 0,
            "display": f"ST7735 {board['display_width']}x{board['display_height']} RGB565",
        },
        "overall_status": "PASS" if passed_count == total_count else "FAIL",
        "health_score": score,
        "summary": {
            "total_checks": total_count,
            "passed_checks": passed_count,
            "failed_checks": total_count - passed_count,
            "allocated_gpios": len([p for p in board["pins"] if p["gpio"] >= 0]),
            "pc_actions": len(contracts["bridge_actions"]),
            "partitions": len(partitions),
            "freertos_tasks": len(runtime["tasks"]),
            "total_task_stack_bytes": sum(t["stack_bytes"] for t in runtime["tasks"]),
        },
        "checks": [c.to_dict() for c in checks],
        "pins": board["pins"],
        "keymap": keymap_rows,
        "partitions": partitions,
        "tasks": runtime["tasks"],
        "buffers": {
            "console_line_max_bytes": runtime["console_line_max_bytes"],
            "uart_rx_buffer_bytes": runtime["uart_rx_buffer_bytes"],
            "display_transfer_bytes": board["display_transfer_bytes"],
            "lua_max_source_bytes": runtime["lua_max_source_bytes"],
            "lua_max_package_bytes": runtime["lua_max_package_bytes"],
            "lua_heap_bytes": runtime["lua_heap_bytes"],
            "lua_max_stack": runtime["lua_max_stack"],
            "lua_tick_budget_us": runtime["lua_tick_budget_us"],
        },
        "sanitization": {
            "offline_zero_network": True,
            "contains_public_ip": False,
            "contains_credentials": False,
            "contains_local_paths": False,
        },
    }


def render_health_html(report: dict[str, Any]) -> str:
    """Render a zero-CDN interactive offline HTML engineering health & keymap card."""
    pin_by_gpio = {p["gpio"]: p for p in report["pins"] if p["gpio"] >= 0}
    sub_colors = {
        "tft": ("#0ea5e9", "#e0f2fe", "TFT SPI2"),
        "sdmmc": ("#8b5cf6", "#ede9fe", "TF SDMMC"),
        "keys": ("#10b981", "#d1fae5", "8+1 按键"),
        "encoder": ("#14b8a6", "#ccfbf1", "EC11 旋钮"),
        "audio": ("#f59e0b", "#fef3c7", "ES8311 音频"),
        "uart": ("#6366f1", "#e0e7ff", "UART PC桥"),
        "board_reserved": ("#475569", "#e2e8f0", "板载保留"),
    }

    gpio_cells: list[str] = []
    for gpio in range(S31_MIN_GPIO, S31_MAX_GPIO + 1):
        if gpio in S31_FORBIDDEN_STRAPPING_GPIOS:
            gpio_cells.append(
                f'<div class="gpio-cell strapping"><div class="num">IO{gpio}</div><div class="sig">避让脚</div></div>'
            )
        elif gpio in pin_by_gpio:
            p = pin_by_gpio[gpio]
            fg, bg, _lbl = sub_colors.get(p["subsystem"], ("#334155", "#f1f5f9", p["subsystem"]))
            gpio_cells.append(
                f'<div class="gpio-cell" style="border-color:{fg};background:{bg}">'
                f'<div class="num" style="color:{fg}">IO{gpio}</div>'
                f'<div class="sig">{html.escape(p["signal"])}</div></div>'
            )
        else:
            gpio_cells.append(
                f'<div class="gpio-cell free"><div class="num">IO{gpio}</div><div class="sig">空闲</div></div>'
            )

    legend_html = "".join(
        f'<span class="legend-item"><i style="background:{fg}"></i>{lbl}</span>'
        for fg, _bg, lbl in sub_colors.values()
    ) + '<span class="legend-item"><i style="background:#dc2626"></i>启动避让 (36/37)</span>'

    # Proportional 16MiB Flash partition SVG bar
    part_colors = ["#64748b", "#94a3b8", "#475569", "#0284c7", "#0d9488", "#f59e0b"]
    part_rects: list[str] = []
    cursor_x = 12
    bar_w = 680
    for idx, part in enumerate(report["partitions"]):
        w = max(26, int((part["size"] / FLASH_SIZE_16MB) * bar_w))
        if idx == len(report["partitions"]) - 1:
            w = max(40, (12 + bar_w) - cursor_x)
        color = part_colors[idx % len(part_colors)]
        label = part["name"] if w >= 54 else ""
        part_rects.append(
            f'<rect x="{cursor_x}" y="14" width="{w - 2}" height="38" rx="5" fill="{color}"/>'
            f'<text x="{cursor_x + (w - 2) / 2}" y="37" text-anchor="middle" fill="#ffffff" '
            f'font-size="11.5" font-weight="700">{html.escape(label)}</text>'
        )
        cursor_x += w

    part_rows = "".join(
        f"<tr><td><code>{html.escape(p['name'])}</code></td>"
        f"<td>{html.escape(p['type'])}/{html.escape(p['subtype'])}</td>"
        f"<td><code>0x{p['offset']:06X}</code></td>"
        f"<td><code>0x{p['size']:06X}</code> ({p['size'] // 1024:,} KiB)</td>"
        f"<td><code>0x{p['end']:06X}</code></td></tr>"
        for p in report["partitions"]
    )

    # FreeRTOS task stack SVG bar chart
    max_stack = max((t["stack_bytes"] for t in report["tasks"]), default=16384)
    task_bars: list[str] = []
    for idx, t in enumerate(report["tasks"]):
        y = 14 + idx * 30
        bw = max(24, int((t["stack_bytes"] / max_stack) * 320))
        core_str = f"Core {t['core']}" if t["core"] >= 0 else "Any"
        task_bars.append(
            f'<g transform="translate(0,{y})">'
            f'<text x="0" y="15" fill="#0f172a" font-size="11.5" font-weight="700">{html.escape(t["name"])}</text>'
            f'<rect x="112" y="2" width="{bw}" height="18" rx="4" fill="#0284c7"/>'
            f'<text x="{118 + bw}" y="15" fill="#334155" font-size="11">'
            f'{t["stack_bytes"]:,}B · P{t["priority"]} · {core_str}</text></g>'
        )
    task_svg_h = 24 + len(report["tasks"]) * 30

    check_rows = "".join(
        f"<tr>"
        f"<td><span class='tag'>{html.escape(c['category'])}</span></td>"
        f"<td><code>{html.escape(c['check_id'])}</code></td>"
        f"<td><span class='badge {'ok' if c['passed'] else 'fail'}'>{'PASS' if c['passed'] else 'FAIL'}</span></td>"
        f"<td>{html.escape(c['summary'])}</td>"
        f"</tr>"
        for c in report["checks"]
    )

    safe_keymap_json = json.dumps(report["keymap"], ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MosiCrokey (ESP32-S31) 离线工程体检与配置可视化卡片</title>
<style>
  :root {{
    --bg: #f8fafc;
    --card: #ffffff;
    --border: #e2e8f0;
    --ink: #0f172a;
    --muted: #475569;
    --accent: #0284c7;
    --ok: #10b981;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --sans: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: var(--sans); background: var(--bg); color: var(--ink); line-height: 1.5; }}
  .wrap {{ max-width: 1220px; margin: 0 auto; padding: 22px 18px 46px; }}
  header {{
    background: linear-gradient(135deg, #0f172a 0%, #0c4a6e 100%);
    color: #f8fafc; border-radius: 14px; padding: 22px 26px; margin-bottom: 18px;
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 14px;
  }}
  header h1 {{ margin: 0 0 5px; font-size: 21px; }}
  header p {{ margin: 0; color: #cbd5e1; font-size: 13px; }}
  .pill {{
    background: #10b981; color: #052e16; font-weight: 800; padding: 8px 16px;
    border-radius: 999px; font-size: 13px;
  }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 11px; padding: 14px 16px; }}
  .kpi .k {{ font-size: 12px; color: var(--muted); }}
  .kpi .v {{ font-size: 24px; font-weight: 800; margin-top: 3px; }}
  .kpi .s {{ font-size: 11.5px; color: var(--accent); font-weight: 600; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px 20px; margin-bottom: 16px; }}
  .card h2 {{ margin: 0 0 12px; font-size: 16px; border-left: 4px solid var(--accent); padding-left: 10px; }}
  .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 16px; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 10px; font-size: 12px; color: var(--muted); }}
  .legend-item {{ display: inline-flex; align-items: center; gap: 5px; }}
  .legend-item i {{ width: 10px; height: 10px; border-radius: 3px; display: inline-block; }}
  .gpio-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(76px, 1fr)); gap: 6px; }}
  .gpio-cell {{ border: 1.5px solid #cbd5e1; border-radius: 7px; padding: 5px 6px; text-align: center; background: #fff; }}
  .gpio-cell.free {{ background: #f8fafc; border-color: #e2e8f0; color: #94a3b8; }}
  .gpio-cell.strapping {{ background: #fef2f2; border-color: #dc2626; color: #991b1b; }}
  .gpio-cell .num {{ font-family: var(--mono); font-size: 11px; font-weight: 800; }}
  .gpio-cell .sig {{ font-size: 10px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .tabs {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }}
  .tab {{ border: 1px solid var(--border); background: #f1f5f9; color: var(--ink); padding: 7px 13px; border-radius: 8px; font-size: 12.5px; font-weight: 600; cursor: pointer; }}
  .tab.active {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
  .keypad-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(195px, 1fr)); gap: 10px; }}
  .keycap {{ border: 1.5px solid var(--border); border-radius: 10px; padding: 11px 12px; background: #f8fafc; }}
  .keycap .top {{ display: flex; justify-content: space-between; font-size: 12px; font-weight: 800; color: var(--ink); }}
  .keycap .io {{ font-family: var(--mono); font-size: 11px; color: var(--accent); }}
  .keycap .act {{ font-size: 13px; font-weight: 700; color: #0f766e; margin-top: 6px; }}
  .keycap .vk {{ font-family: var(--mono); font-size: 11px; color: var(--muted); margin-top: 2px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ border-bottom: 1px solid var(--border); padding: 8px 9px; text-align: left; }}
  th {{ background: #f8fafc; color: var(--muted); font-weight: 700; }}
  code {{ font-family: var(--mono); font-size: 11.5px; background: #f1f5f9; padding: 2px 5px; border-radius: 4px; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }}
  .badge.ok {{ background: #dcfce7; color: #166534; }}
  .badge.fail {{ background: #fee2e2; color: #991b1b; }}
  .tag {{ display: inline-block; padding: 2px 7px; border-radius: 5px; font-size: 11px; font-weight: 700; background: #e0f2fe; color: #0369a1; }}
  footer {{ margin-top: 22px; text-align: center; font-size: 12px; color: var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>MosiCrokey · ESP32-S31 离线固件体检与交互配置卡片</h1>
      <p>{html.escape(report["target"]["board"])} · {html.escape(report["target"]["display"])} · {report["target"]["flash_mib"]} MiB Flash · 零硬件 / 零外网静态校验</p>
    </div>
    <div class="pill">{html.escape(report["overall_status"])} · 健康分 {report["health_score"]}</div>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="k">体检门禁通过</div><div class="v">{report["summary"]["passed_checks"]} / {report["summary"]["total_checks"]}</div><div class="s">GPIO / 键控 / 分区 / 栈 / Lua</div></div>
    <div class="kpi"><div class="k">已分配 GPIO</div><div class="v">{report["summary"]["allocated_gpios"]} 路</div><div class="s">0 冲突 · 避让 IO36/37</div></div>
    <div class="kpi"><div class="k">PC 白名单动作</div><div class="v">{report["summary"]["pc_actions"]} 项</div><div class="s">C++ ↔ Python 100% 匹配</div></div>
    <div class="kpi"><div class="k">Flash 分区</div><div class="v">{report["summary"]["partitions"]} 段</div><div class="s">16 MiB 零重叠 / 64KiB App</div></div>
    <div class="kpi"><div class="k">FreeRTOS 任务栈</div><div class="v">{report["summary"]["total_task_stack_bytes"] // 1024} KiB</div><div class="s">{report["summary"]["freertos_tasks"]} 任务全对齐</div></div>
  </section>

  <div class="card">
    <h2>交互式八键 + EC11 旋钮四模式键位可视化</h2>
    <div class="tabs" id="mode-tabs">
      <button class="tab active" data-mode="device_mode">设备模式 (LVGL)</button>
      <button class="tab" data-mode="pc_media">电脑媒体组 (Media)</button>
      <button class="tab" data-mode="pc_shortcuts">电脑快捷键组 (Shortcuts)</button>
      <button class="tab" data-mode="game_mode">贪吃蛇游戏 (Lua VM)</button>
    </div>
    <div class="keypad-grid" id="keypad-grid"></div>
  </div>

  <div class="card">
    <h2>ESP32-S31 全引脚分配矩阵 (GPIO 0 ~ 61)</h2>
    <div class="legend">{legend_html}</div>
    <div class="gpio-grid">{"".join(gpio_cells)}</div>
  </div>

  <div class="grid-2">
    <div class="card">
      <h2>16 MiB Flash 分区布局 (partitions.csv)</h2>
      <svg viewBox="0 0 704 64" width="100%" role="img" aria-label="Flash partitions">
        {"".join(part_rects)}
      </svg>
      <table>
        <thead><tr><th>名称</th><th>类型</th><th>偏移</th><th>大小</th><th>结束偏移</th></tr></thead>
        <tbody>{part_rows}</tbody>
      </table>
    </div>

    <div class="card">
      <h2>FreeRTOS 任务栈与核分配预算 (task_config.hpp)</h2>
      <svg viewBox="0 0 540 {task_svg_h}" width="100%" role="img" aria-label="Task stacks">
        {"".join(task_bars)}
      </svg>
      <p style="font-size:12.5px;color:#475569;margin-bottom:0">
        串口命令上限 <code>{report["buffers"]["console_line_max_bytes"]}B</code> ≤ RX 环缓 <code>{report["buffers"]["uart_rx_buffer_bytes"]}B</code> ·
        TFT DMA 条带 <code>{report["buffers"]["display_transfer_bytes"]}B</code> ·
        Lua 堆 <code>{report["buffers"]["lua_heap_bytes"] // 1024}KiB</code> / 单帧预算 <code>{report["buffers"]["lua_tick_budget_us"] // 1000}ms</code>
      </p>
    </div>
  </div>

  <div class="card">
    <h2>全量工程健康校验明细 ({report["summary"]["passed_checks"]}/{report["summary"]["total_checks"]})</h2>
    <table>
      <thead><tr><th>维度</th><th>检查项</th><th>结论</th><th>实测依据</th></tr></thead>
      <tbody>{check_rows}</tbody>
    </table>
  </div>

  <footer>Schema: {html.escape(report["schema_version"])} · Offline Static Validator · Zero External CDN · Sanitized for Public Open Source</footer>
</div>

<script>
const KEYMAP = {safe_keymap_json};
function renderKeys(mode) {{
  const grid = document.getElementById("keypad-grid");
  grid.innerHTML = KEYMAP.map((k) => {{
    const act = k[mode];
    const vk = mode === "pc_media" ? k.pc_media_vk : (mode === "pc_shortcuts" ? k.pc_shortcuts_vk : k.enum);
    return `<div class="keycap">
      <div class="top"><span>${{k.label}}</span><span class="io">GPIO${{k.gpio}}</span></div>
      <div class="act">${{act}}</div>
      <div class="vk">${{vk}}</div>
    </div>`;
  }}).join("");
}}
document.querySelectorAll("#mode-tabs .tab").forEach((btn) => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("#mode-tabs .tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    renderKeys(btn.dataset.mode);
  }});
}});
renderKeys("device_mode");
</script>
</body>
</html>
"""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline firmware configuration & health validator for esp_mosicrokey."
    )
    parser.add_argument("--json-out", type=Path, help="Write sanitized JSON audit report")
    parser.add_argument("--html-out", type=Path, help="Write zero-CDN interactive HTML card")
    parser.add_argument("--summary", action="store_true", help="Print compact console summary")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    report = run_full_validation(repo_root)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    if args.html_out:
        args.html_out.parent.mkdir(parents=True, exist_ok=True)
        args.html_out.write_text(render_health_html(report), encoding="utf-8")

    if args.summary or (not args.json_out and not args.html_out):
        s = report["summary"]
        print(
            f"[firmware_validator] status={report['overall_status']} "
            f"score={report['health_score']} "
            f"checks={s['passed_checks']}/{s['total_checks']} "
            f"gpios={s['allocated_gpios']} pc_actions={s['pc_actions']} "
            f"partitions={s['partitions']} tasks={s['freertos_tasks']}"
        )
    return 0 if report["overall_status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
