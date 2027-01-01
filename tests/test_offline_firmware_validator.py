"""Offline regression test suite for esp_mosicrokey firmware validator and C++ core contracts."""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import firmware_validator as fv

# ============================================================================
# 1. Live Repository End-to-End Health Audit
# ============================================================================


def test_real_repo_passes_all_offline_checks() -> None:
    report = fv.run_full_validation(REPO_ROOT)
    assert report["overall_status"] == "PASS", [c for c in report["checks"] if not c["passed"]]
    assert report["health_score"] == 100.0
    assert report["summary"]["failed_checks"] == 0
    assert report["summary"]["allocated_gpios"] == 35
    assert report["summary"]["pc_actions"] == 12
    assert report["summary"]["partitions"] == 6
    assert report["summary"]["freertos_tasks"] == 7


def test_real_repo_extracted_pinout_and_keymap_truth() -> None:
    board = fv.parse_board_config(REPO_ROOT)
    assert board["keys"] == [38, 39, 40, 42, 49, 35, 2, 1, 4]
    assert board["scalars"]["encoder_a"] == 0
    assert board["scalars"]["encoder_b"] == 3
    assert board["tft_kconfig"]["MOSI_LCD_CLK"] == 43
    assert board["tft_kconfig"]["MOSI_LCD_BL"] == 48

    contracts = fv.parse_contracts_and_keymaps(REPO_ROOT)
    assert len(contracts["modes"]) == 10
    assert len(contracts["keys"]) == 9
    assert len(contracts["home_tiles"]) == 6
    assert contracts["media_actions"] == [
        "volume_up",
        "volume_down",
        "previous",
        "next",
        "play_pause",
        "mute",
    ]
    assert contracts["shortcut_actions"] == ["copy", "paste", "undo", "redo", "save", "tab"]

    parts = {p["name"]: p for p in fv.parse_partitions(REPO_ROOT)}
    assert parts["factory"]["offset"] == 0x20000
    assert parts["factory"]["size"] == 0x600000
    assert parts["assets"]["end"] == 0x1000000


# ============================================================================
# 2. Synthetic Fault-Injection Tests (prove validator catches real defects)
# ============================================================================


def test_pin_validator_catches_duplicate_strapping_and_reserved_conflicts() -> None:
    board = fv.parse_board_config(REPO_ROOT)

    # Duplicate GPIO collision
    dup_board = copy.deepcopy(board)
    dup_board["pins"].append({"gpio": 43, "subsystem": "keys", "signal": "DUP_KEY", "optional": False})
    checks = {c.check_id: c for c in fv.validate_pin_table(dup_board, 9)}
    assert checks["gpio_zero_conflicts"].passed is False

    # Forbidden strapping GPIO 36
    strap_board = copy.deepcopy(board)
    strap_board["pins"].append({"gpio": 36, "subsystem": "keys", "signal": "BAD_STRAP", "optional": False})
    checks = {c.check_id: c for c in fv.validate_pin_table(strap_board, 9)}
    assert checks["gpio_strapping_36_37_avoided"].passed is False

    # Out-of-range GPIO 70
    oob_board = copy.deepcopy(board)
    oob_board["pins"].append({"gpio": 70, "subsystem": "keys", "signal": "OOB_PIN", "optional": False})
    checks = {c.check_id: c for c in fv.validate_pin_table(oob_board, 9)}
    assert checks["gpio_range_esp32s31"].passed is False

    # Peripheral misusing board-reserved GPIO 61 (BOOT)
    res_board = copy.deepcopy(board)
    res_board["pins"].append({"gpio": 61, "subsystem": "tft", "signal": "TFT_BOOT", "optional": False})
    checks = {c.check_id: c for c in fv.validate_pin_table(res_board, 9)}
    assert checks["gpio_board_reserved_60_61_isolated"].passed is False


def test_keymap_and_pc_protocol_validator_catches_mismatch_and_bad_vk() -> None:
    contracts = fv.parse_contracts_and_keymaps(REPO_ROOT)

    # Missing action in pc_bridge.py whitelist
    missing_c = copy.deepcopy(contracts)
    missing_c["bridge_actions"].pop("save")
    checks = {c.check_id: c for c in fv.validate_keymaps_and_pc_protocol(missing_c, 500_000)}
    assert checks["pc_bridge_action_whitelist_parity"].passed is False

    # Out-of-bounds action table length (would crash Key::Back lookup)
    short_c = copy.deepcopy(contracts)
    short_c["media_actions"] = short_c["media_actions"][:-1]
    checks = {c.check_id: c for c in fv.validate_keymaps_and_pc_protocol(short_c, 500_000)}
    assert checks["pc_action_table_oob_guard"].passed is False

    # Invalid VK code 0x00 and duplicate key in chord
    bad_vk_c = copy.deepcopy(contracts)
    bad_vk_c["bridge_actions"]["copy"] = (0x00, 0x00)
    checks = {c.check_id: c for c in fv.validate_keymaps_and_pc_protocol(bad_vk_c, 500_000)}
    assert checks["win32_vk_codes_and_chords_valid"].passed is False

    # Broken lease hierarchy (ack timeout >= lease)
    bad_lease_c = copy.deepcopy(contracts)
    bad_lease_c["pc_ack_timeout_us"] = bad_lease_c["pc_lease_us"] + 1000
    checks = {c.check_id: c for c in fv.validate_keymaps_and_pc_protocol(bad_lease_c, 500_000)}
    assert checks["pc_protocol_frame_and_lease_hierarchy"].passed is False


def test_partition_validator_catches_overlap_alignment_and_overflow() -> None:
    parts = fv.parse_partitions(REPO_ROOT)

    # Overlap between factory and system
    overlap_parts = copy.deepcopy(parts)
    overlap_parts[4]["offset"] = overlap_parts[3]["offset"] + 0x10000
    checks = {c.check_id: c for c in fv.validate_partitions(overlap_parts)}
    assert checks["partition_alignment_and_zero_overlap"].passed is False

    # Misaligned app partition (not 64KiB aligned)
    unaligned_parts = copy.deepcopy(parts)
    unaligned_parts[3]["offset"] = 0x21000
    checks = {c.check_id: c for c in fv.validate_partitions(unaligned_parts)}
    assert checks["partition_alignment_and_zero_overlap"].passed is False

    # Exceeds 16MiB Flash boundary
    overflow_parts = copy.deepcopy(parts)
    overflow_parts[-1]["size"] += 0x100000
    overflow_parts[-1]["end"] = overflow_parts[-1]["offset"] + overflow_parts[-1]["size"]
    checks = {c.check_id: c for c in fv.validate_partitions(overflow_parts)}
    assert checks["partition_fits_16mb_flash_and_required_set"].passed is False


def test_task_and_buffer_validator_catches_stack_and_uart_overrun() -> None:
    board = fv.parse_board_config(REPO_ROOT)
    runtime = fv.parse_task_and_buffer_config(REPO_ROOT)

    # Undersized agent stack (<12288B)
    small_stack = copy.deepcopy(runtime)
    for t in small_stack["tasks"]:
        if t["name"] == "agent":
            t["stack_bytes"] = 2048
    checks = {c.check_id: c for c in fv.validate_tasks_and_buffers(small_stack, board)}
    assert checks["freertos_task_stack_and_core_budget"].passed is False

    # Console command line limit exceeding UART RX ring buffer
    small_uart = copy.deepcopy(runtime)
    small_uart["uart_rx_buffer_bytes"] = 1024
    checks = {c.check_id: c for c in fv.validate_tasks_and_buffers(small_uart, board)}
    assert checks["static_buffer_overflow_guards"].passed is False


def test_lua_sandbox_validator_rejects_bytecode_forbidden_apis_and_bad_literals() -> None:
    # Reject Lua binary bytecode header 0x1B
    res = {c.check_id: c for c in fv.validate_lua_game_source(b"\x1bLuaQ...", name="bad.lua")}
    assert res["lua_bounds_and_text_only:bad.lua"].passed is False

    # Reject missing draw() + forbidden string.gsub / os.execute + unknown game.shell + >0xFFFF color
    bad_lua = b"""
function init() os.execute("id") end
function update(dt, input)
    local s = string.gsub("abc", "a", "b")
    game.shell("nope")
    game.clear(0x1FFFF)
    game.text(0, 0, "\xe4\xb8\xad\xe6\x96\x87", 0xffff)
end
"""
    res = {c.check_id: c for c in fv.validate_lua_game_source(bad_lua, name="evil.lua")}
    assert res["lua_required_entrypoints:evil.lua"].passed is False
    assert res["lua_sandbox_api_compliance:evil.lua"].passed is False
    assert res["lua_draw_literal_bounds:evil.lua"].passed is False


# ============================================================================
# 3. Real Standalone C++ Host Unit Test Compilation & Execution
# ============================================================================


def test_standalone_cpp_contracts_and_raster_unit_tests(tmp_path: Path) -> None:
    gpp = shutil.which("g++")
    if not gpp:
        pytest.skip("g++ not available on PATH")

    exe = tmp_path / "test_contracts_standalone.exe"
    cmd = [
        gpp,
        "-std=c++20",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-I{(REPO_ROOT / 'components/board_support/include').as_posix()}",
        f"-I{(REPO_ROOT / 'components/mosicrokey_contracts/include').as_posix()}",
        f"-I{(REPO_ROOT / 'components/espclaw_compoment').as_posix()}",
        f"-I{(REPO_ROOT / 'components/game_service/include').as_posix()}",
        f"-I{(REPO_ROOT / 'components/game_service').as_posix()}",
        str(REPO_ROOT / "tests" / "test_contracts_standalone.cc"),
        str(REPO_ROOT / "components" / "game_service" / "raster.cc"),
        "-o",
        str(exe),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    run_res = subprocess.run([str(exe)], check=True, capture_output=True, text=True)
    assert "PASSED" in run_res.stdout
    match = re.search(r"\((\d+)\s+assertions\)", run_res.stdout)
    assert match is not None and int(match.group(1)) >= 110


# ============================================================================
# 4. Sanitized JSON + Zero-CDN Offline HTML Export Verification
# ============================================================================


def test_cli_json_and_zero_cdn_html_export_sanitized(tmp_path: Path) -> None:
    json_out = tmp_path / "health_report.json"
    html_out = tmp_path / "health_card.html"
    rc = fv.main(["--json-out", str(json_out), "--html-out", str(html_out)])
    assert rc == 0

    raw_json = json_out.read_text(encoding="utf-8")
    raw_html = html_out.read_text(encoding="utf-8")
    parsed = json.loads(raw_json)
    assert parsed["overall_status"] == "PASS"
    assert parsed["health_score"] == 100.0
    assert "MosiCrokey" in raw_html
    assert "IO38" in raw_html
    assert '"gpio": 38' in raw_html
    assert "避让脚" in raw_html

    for content in (raw_json, raw_html):
        assert not re.search(r"https?://", content, re.IGNORECASE)
        assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", content)
        assert not re.search(r"[A-Za-z]:\\", content)
        assert not re.search(r"(?:Users|home)/[A-Za-z0-9._-]+/", content)
        assert not re.search(r"(?:sk-|ghp_)[A-Za-z0-9]{10,}", content)
