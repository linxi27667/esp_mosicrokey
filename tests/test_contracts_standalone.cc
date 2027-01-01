/*
 * Standalone zero-ESP-IDF host C++ unit tests for MosiCrokey core headers & rasterizer.
 * Compiles with zero warnings under g++ -std=c++20 -Wall -Wextra -Werror.
 */

#include "mosicrokey/board_config.hpp"
#include "mosicrokey/contracts.hpp"
#include "mosicrokey/focus.hpp"
#include "mosicrokey/task_config.hpp"
#include "game_internal.hpp"
#include "redaction.hpp"

#include <algorithm>
#include <array>
#include <cassert>
#include <cstdio>
#include <set>
#include <string>
#include <vector>

namespace {

int g_assertions = 0;

#define CHECK(expr)                                                               \
    do {                                                                          \
        ++g_assertions;                                                           \
        if (!(expr)) {                                                            \
            std::fprintf(stderr, "FAIL [%s:%d]: %s\n", __FILE__, __LINE__, #expr);\
            return 1;                                                             \
        }                                                                         \
    } while (0)

int TestBoardConfigInvariants() {
    using namespace mosicrokey::board::config;
    CHECK(keys.size() == static_cast<size_t>(mosicrokey::Key::EncoderPress) + 1);
    CHECK(keys.size() == 9);
    CHECK(display_width == mosicrokey::kWidth);
    CHECK(display_height == mosicrokey::kHeight);
    CHECK(display_transfer_bytes == display_width * 20 * 2);
    CHECK(encoder_edges_per_detent == 4);
    CHECK(key_debounce_ms >= 20);

    std::vector<int> all_pins = {
        i2c_scl, i2c_sda, i2s_mclk, i2s_bclk, i2s_din, i2s_ws, i2s_dout, pa,
        uart_tx, uart_rx, rgb, boot, encoder_a, encoder_b,
        sd_d0, sd_d1, sd_d2, sd_d3, sd_clk, sd_cmd
    };
    for (int k : keys) {
        all_pins.push_back(k);
    }

    std::set<int> unique_pins;
    for (int pin : all_pins) {
        CHECK(pin >= 0 && pin <= 61);
        CHECK(pin != 36 && pin != 37);
        CHECK(unique_pins.insert(pin).second);
    }
    return 0;
}

int TestTaskConfigInvariants() {
    using namespace mosicrokey::task_config;
    const std::array<uint32_t, 7> stacks = {
        ui_stack_bytes, key_stack_bytes, app_stack_bytes, game_stack_bytes,
        console_stack_bytes, agent_stack_bytes, agent_receive_stack_bytes
    };
    for (uint32_t s : stacks) {
        CHECK(s >= 4096);
        CHECK(s % 16 == 0);
    }
    CHECK(agent_stack_bytes >= 16384);
    CHECK(mosicrokey::board::config::key_debounce_ms % key_period_ms == 0);
    CHECK(game_period_ms > 0 && game_period_ms <= 50);
    CHECK(command_queue_capacity >= 8);
    CHECK(ui_core == 0 || ui_core == 1);
    CHECK(game_core == 0 || game_core == 1);
    CHECK(agent_core == 0 || agent_core == 1);
    return 0;
}

int TestFocusStateMachine() {
    using mosicrokey::BackDestination;
    using mosicrokey::ChangeFocus;
    using mosicrokey::HomeDestination;
    using mosicrokey::Mode;

    // Audio acquisition & release exclusively tied to Xiaozhi mode
    auto enter_voice = ChangeFocus(Mode::Home, Mode::Xiaozhi);
    CHECK(!enter_voice.release_audio && enter_voice.acquire_audio && !enter_voice.stop_game);

    auto leave_voice = ChangeFocus(Mode::Xiaozhi, Mode::Computer);
    CHECK(leave_voice.release_audio && !leave_voice.acquire_audio && !leave_voice.stop_game);

    auto leave_game = ChangeFocus(Mode::Game, Mode::Computer);
    CHECK(!leave_game.release_audio && !leave_game.acquire_audio && leave_game.stop_game);

    auto stay_game = ChangeFocus(Mode::Game, Mode::Game);
    CHECK(!stay_game.stop_game);

    // Back navigation graph guarantees escape from every screen
    CHECK(BackDestination(Mode::Game) == Mode::Library);
    CHECK(BackDestination(Mode::InputTest) == Mode::Settings);
    CHECK(BackDestination(Mode::DisplayTest) == Mode::Settings);
    CHECK(BackDestination(Mode::Computer) == Mode::Home);
    CHECK(BackDestination(Mode::Settings) == Mode::Home);

    // Six-tile Home menu + out-of-range clamping fallback to Home
    CHECK(HomeDestination(0) == Mode::Xiaozhi);
    CHECK(HomeDestination(1) == Mode::Agent);
    CHECK(HomeDestination(2) == Mode::Library);
    CHECK(HomeDestination(3) == Mode::Computer);
    CHECK(HomeDestination(4) == Mode::Settings);
    CHECK(HomeDestination(5) == Mode::Diagnostics);
    CHECK(HomeDestination(6) == Mode::Home);
    CHECK(HomeDestination(999) == Mode::Home);
    return 0;
}

int TestSecretRedaction() {
    using mosicrokey::RedactSecret;
    CHECK(RedactSecret("hello world", "") == "hello world");
    CHECK(RedactSecret("token=abc123; repeat=abc123", "abc123") ==
          "token=[redacted]; repeat=[redacted]");
    CHECK(RedactSecret("clean log line", "not-present") == "clean log line");
    return 0;
}

int TestRasterClippingSafety() {
    using namespace mosicrokey;
    std::vector<uint16_t> fb(static_cast<size_t>(kWidth * kHeight), 0x0000);

    // Out-of-bounds single pixels must be silently clipped without OOB writes
    RasterPixel(fb, -10, -10, 0xFFFF);
    RasterPixel(fb, kWidth, 0, 0xFFFF);
    RasterPixel(fb, 0, kHeight, 0xFFFF);
    CHECK(std::all_of(fb.begin(), fb.end(), [](uint16_t p) { return p == 0; }));

    // Partial clipping rectangle spanning top-left corner
    RasterRect(fb, -4, -4, 8, 8, 0xF800);
    size_t lit = static_cast<size_t>(std::count(fb.begin(), fb.end(), static_cast<uint16_t>(0xF800)));
    CHECK(lit == 16);

    // Diagonal clipped line + HUD text at screen edge
    RasterLine(fb, -5, -5, 10, 10, 0x07E0);
    CHECK(fb[0] == 0x07E0);
    CHECK(fb[10 * kWidth + 10] == 0x07E0);

    RasterText(fb, kWidth - 4, kHeight - 5, "OK\nZ", 0xFFFF);
    CHECK(std::count(fb.begin(), fb.end(), static_cast<uint16_t>(0xFFFF)) > 0);
    return 0;
}

}  // namespace

int main() {
    if (TestBoardConfigInvariants() != 0) return 1;
    if (TestTaskConfigInvariants() != 0) return 1;
    if (TestFocusStateMachine() != 0) return 1;
    if (TestSecretRedaction() != 0) return 1;
    if (TestRasterClippingSafety() != 0) return 1;
    std::printf("test_contracts_standalone: PASSED (%d assertions)\n", g_assertions);
    return 0;
}
