#!/usr/bin/env python3
"""Inject the MQTT event hook into NHL Hitz 2002's translated units.

The runtime publishes game events to an MQTT broker (runtime/src/mqtt.cpp, documented in scripts/mqtt-events.md)
but knows nothing about any particular game. This script is the game side: after `scripts/port.sh` has produced
generated/<game>/ from eerecomp, it inserts hooks into the functions the stat map (games/hitz2002/stat-map.md)
identified as the game's choke points:

  tNormalGame setup                     0x247f3c  match start: roster on the game topic, game id stamped
  cDBManager::StatsEventHandler         0x297fa8  every stat the game counts, under the game's own gate
  cDBManager::StatsEventHandler 0x73    0x298bbc  game end: final score on the game topic
  tGameMonitor::PlayByPlayEventHandler  0x340690  possession / poke / strip / pass-completion flavour

The units are found by their label (L_00247F3C: / L_00297FA8: / L_00298BBC: / L_00340690:), never by file
name: eerecomp names a unit after the first symbol of its code window, and those names move when the
translation changes.

The game id (epoch seconds at match start) is shared by the hook sites: it is defined at file scope in the
unit holding the GAME-HOOK site and extern-declared (in the shared includes block) in the others; they all
compile into one library.

Usage:
  python3 scripts/patch_hitz2002_events.py generated/hitz2002      # install or refresh the hooks
  python3 scripts/patch_hitz2002_events.py generated/hitz2002 --check   # report, change nothing, exit 1 if stale

Run it after every port.sh (which regenerates the units) and before building the game. The script is
idempotent: the hooks sit between marker comments, a re-run refreshes them in place, and a second run changes
nothing. Nothing here touches the runtime or the translator: the hooks are plain C++ the generated units get.
"""
import argparse
import sys
from pathlib import Path

# The hook sites. `sanity` is a line that must appear within a few lines after the label: it anchors the hook
# to the instruction the RE identified (the event-pointer copy for the event handlers, the period-clock store
# for the match-start site, the DBManager load for the game-end site). If the translation moves, the script
# fails here instead of patching the wrong place.
SITES = [
    {
        "name": "tNormalGame match start",
        "label": "L_00247F3C:",
        "sanity": "st32((c.r[28].w[0] - 16684u), c.r[16].w[0]);",
        "tag": "GAME-HOOK",
        "defines_game_id": True,
        "hook": """\
    // [hitz2002-mqtt] GAME-HOOK begin (injected by scripts/patch_hitz2002_events.py; re-run it to refresh)
    // Match start: the game object is being set up (this label is where tNormalGame stores its period clock,
    // gp-16684). Publish the roster and stamp the game id (epoch seconds) the other hooks share. Roster =
    // human controller slots only (0-7, same encoding as event slots): user->team (+0x3b2c) gives the side
    // (0 = home, 1 = away, anything else is not in this match); names come from the choose-sides name-entry
    // buffers (tUserGameStats at +0x3910, stride 0x2C, name at +4); a slot that skipped name entry reads
    // "Player <slot>".
    {
        g_hitz2002_game_id = static_cast<std::uint32_t>(std::chrono::duration_cast<std::chrono::seconds>(
            std::chrono::system_clock::now().time_since_epoch()).count());
        std::uint32_t mqtt_dbm = ld32((c.r[28].w[0] - 11000u));  // cDBManager, the gp-relative slot
        std::string mqtt_away, mqtt_home;
        if (mqtt_dbm) {
            for (std::uint32_t mqtt_slot = 0; mqtt_slot < 8u; ++mqtt_slot) {
                std::uint32_t mqtt_team = ld32((mqtt_dbm + 15148u + mqtt_slot * 4u));
                if (mqtt_team > 1u) continue;  // 0 = home, 1 = away
                std::uint32_t mqtt_blk = mqtt_dbm + 14608u + mqtt_slot * 44u;  // +0x3910, stride 0x2C
                std::string mqtt_name;
                for (std::uint32_t mqtt_i = 0; mqtt_i < 24u; ++mqtt_i) {
                    std::uint32_t mqtt_ch = ld8((mqtt_blk + 4u + mqtt_i));
                    if (mqtt_ch == 0u) break;
                    mqtt_name += static_cast<char>(mqtt_ch);
                }
                if (mqtt_name.empty()) mqtt_name = "Player " + std::to_string(mqtt_slot);
                std::string mqtt_esc;  // minimal JSON escaping
                for (char mqtt_c : mqtt_name) {
                    if (mqtt_c == '"' || mqtt_c == '\\\\') mqtt_esc += '\\\\';
                    mqtt_esc += mqtt_c;
                }
                std::string mqtt_entry = std::format(R"({{"name":"{}","slot":{}}})", mqtt_esc, mqtt_slot);
                if (mqtt_team == 1u) {
                    if (!mqtt_away.empty()) mqtt_away += ",";
                    mqtt_away += mqtt_entry;
                } else {
                    if (!mqtt_home.empty()) mqtt_home += ",";
                    mqtt_home += mqtt_entry;
                }
            }
        }
        std::string mqtt_json = std::format(R"({{"game":{},"away":[{}],"home":[{}]}})",
                                            g_hitz2002_game_id, mqtt_away, mqtt_home);
        ps2::mqtt::publish("hitz2002/game", mqtt_json);
    }
    // [/hitz2002-mqtt] GAME-HOOK end""",
    },
    {
        "name": "StatsEventHandler",
        "label": "L_00297FA8:",
        "sanity": "c.r[17].d[0] = c.r[4].d[0] + 0ull;",
        "tag": "STATS-HOOK",
        "hook": """\
    // [hitz2002-mqtt] STATS-HOOK begin (injected by scripts/patch_hitz2002_events.py; re-run it to refresh)
    // Every stat event the game counts, published to the MQTT broker (scripts/mqtt-events.md). The game's own
    // gate is honoured: with the front end in mode 3 the context is not gameplay and its counters stay untouched.
    // game/period/time place the event in the match log: the game id (epoch seconds, 0 = no game), the period
    // counter (+0x3b18) and whole seconds left on the period clock (gp-16684 -> tClock +0x1C, clamped >= 0).
    {
        std::uint32_t mqtt_event = c.r[4].w[0];                        // tEvent* (a0)
        if (mqtt_event) {
            std::uint32_t mqtt_fe = ld32((c.r[28].w[0] - 9908u));      // pFEManager, the gp-relative slot
            std::uint32_t mqtt_type = ld32((mqtt_event + 120u));       // +0x78: the event type
            // Stat-bearing types (games/hitz2002/stat-map.md): goal 0x14, hit 0x16, knockdown 0x17,
            // pass completion 0x1b, pass 0x1d, shot 0x21, faceoff win 0x25, fight end 0x28.
            if (mqtt_fe && ld32((mqtt_fe + 20u)) != 3u &&
                (mqtt_type == 0x14 || mqtt_type == 0x16 || mqtt_type == 0x17 || mqtt_type == 0x1b ||
                 mqtt_type == 0x1d || mqtt_type == 0x21 || mqtt_type == 0x25 || mqtt_type == 0x28)) {
                std::uint32_t mqtt_game = g_hitz2002_game_id;          // epoch seconds at match start; 0 = none
                std::uint32_t mqtt_period = 0, mqtt_time = 0;
                if (mqtt_game) {
                    std::uint32_t mqtt_dbm = ld32((c.r[28].w[0] - 11000u));  // cDBManager, gp-relative slot
                    if (mqtt_dbm) mqtt_period = ld32((mqtt_dbm + 15128u));   // +0x3b18: period counter
                    std::uint32_t mqtt_clk = ld32((c.r[28].w[0] - 16684u));  // period clock, set at match start
                    if (mqtt_clk) {
                        float mqtt_secs = std::bit_cast<float>(ld32((mqtt_clk + 28u)));  // counts down
                        mqtt_time = mqtt_secs > 0.f ? static_cast<std::uint32_t>(mqtt_secs) : 0u;
                    }
                }
                std::string mqtt_json = std::format(
                    R"({{"game":{},"period":{},"time":{},"type":{},"team":{},"slots":[{}, {}, {}],"payload":{{"release":{}}}}})",
                    mqtt_game, mqtt_period, mqtt_time, mqtt_type, ld32((mqtt_event + 8u)),
                    ld8((mqtt_event + 112u)), ld8((mqtt_event + 113u)), ld8((mqtt_event + 114u)),
                    ld32((mqtt_event + 16u)));  // +0x10: the shot's release type (3 = one-timer)
                ps2::mqtt::publish("hitz2002/events", mqtt_json);
            }
        }
    }
    // [/hitz2002-mqtt] STATS-HOOK end""",
    },
    {
        "name": "game end (event 0x73)",
        "label": "L_00298BBC:",
        "sanity": "set32(c.r[4], ld32((c.r[28].w[0] - 11000u)));",
        "tag": "GAMEEND-HOOK",
        "hook": """\
    // [hitz2002-mqtt] GAMEEND-HOOK begin (injected by scripts/patch_hitz2002_events.py; re-run it to refresh)
    // The game's own game-end path (StatsEventHandler event 0x73): publish the final score on the game topic
    // and clear the game id so later events report "no game". Scores: +0x3b1c home (team 0), +0x3b20 away
    // (team 1) — DidUserWin (0x297910) compares the two per team.
    {
        std::uint32_t mqtt_dbm = ld32((c.r[28].w[0] - 11000u));  // cDBManager, the gp-relative slot
        if (mqtt_dbm) {
            std::string mqtt_json = std::format(
                R"({{"game":{},"final":{{"away":{},"home":{}}}}})",
                g_hitz2002_game_id, ld32((mqtt_dbm + 15136u)), ld32((mqtt_dbm + 15132u)));
            ps2::mqtt::publish("hitz2002/game", mqtt_json);
        }
        g_hitz2002_game_id = 0;
    }
    // [/hitz2002-mqtt] GAMEEND-HOOK end""",
    },
    {
        "name": "PlayByPlayEventHandler",
        "label": "L_00340690:",
        "sanity": "c.r[18].d[0] = c.r[4].d[0] + 0ull;",
        "tag": "PBYP-HOOK",
        "hook": """\
    // [hitz2002-mqtt] PBYP-HOOK begin (injected by scripts/patch_hitz2002_events.py; re-run it to refresh)
    // The possession/commentary events the play-by-play system sees, published to the MQTT broker
    // (scripts/mqtt-events.md): pass completion 0x1b, possession 0x20, poke 0x22, strip 0x23. game/period/time
    // place the event in the match log (as in STATS-HOOK): game id 0 = no game, period +0x3b18, time = whole
    // seconds left on the period clock (gp-16684 -> tClock +0x1C, clamped >= 0).
    {
        std::uint32_t mqtt_event = c.r[4].w[0];                        // tEvent* (a0)
        if (mqtt_event) {
            std::uint32_t mqtt_type = ld32((mqtt_event + 120u));       // +0x78: the event type
            if (mqtt_type == 0x1b || mqtt_type == 0x20 || mqtt_type == 0x22 || mqtt_type == 0x23) {
                std::uint32_t mqtt_game = g_hitz2002_game_id;
                std::uint32_t mqtt_period = 0, mqtt_time = 0;
                if (mqtt_game) {
                    std::uint32_t mqtt_dbm = ld32((c.r[28].w[0] - 11000u));  // cDBManager, gp-relative slot
                    if (mqtt_dbm) mqtt_period = ld32((mqtt_dbm + 15128u));   // +0x3b18: period counter
                    std::uint32_t mqtt_clk = ld32((c.r[28].w[0] - 16684u));  // period clock, set at match start
                    if (mqtt_clk) {
                        float mqtt_secs = std::bit_cast<float>(ld32((mqtt_clk + 28u)));  // counts down
                        mqtt_time = mqtt_secs > 0.f ? static_cast<std::uint32_t>(mqtt_secs) : 0u;
                    }
                }
                // +0x14/+0x18: the picker's and the previous holder's display ids (jersey | team<<8, 255 = none);
                // slots[0]/slots[1] are the same two actors as user ids.
                std::string mqtt_json = std::format(
                    R"({{"game":{},"period":{},"time":{},"type":{},"team":{},"slots":[{}, {}, {}],"payload":{{"picker":{},"prev":{}}}}})",
                    mqtt_game, mqtt_period, mqtt_time, mqtt_type, ld32((mqtt_event + 8u)),
                    ld8((mqtt_event + 112u)), ld8((mqtt_event + 113u)), ld8((mqtt_event + 114u)),
                    ld32((mqtt_event + 20u)), ld32((mqtt_event + 24u)));
                ps2::mqtt::publish("hitz2002/events", mqtt_json);
            }
        }
    }
    // [/hitz2002-mqtt] PBYP-HOOK end""",
    },
]

INCLUDES = """\
// [hitz2002-mqtt] includes for the event hook (scripts/patch_hitz2002_events.py)
#include <bit>
#include <chrono>
#include <format>
#include <string>
#include "ps2/mqtt.hpp"

// The game id shared by the hook sites (epoch seconds at match start, 0 = no game in progress). It is defined
// once, at file scope in the unit holding the GAME-HOOK site, and extern-declared here for the rest.
extern std::uint32_t g_hitz2002_game_id;
// [/hitz2002-mqtt] includes"""

GAME_ID_BEGIN = "// [hitz2002-mqtt] game id (scripts/patch_hitz2002_events.py)"
GAME_ID_END = "// [/hitz2002-mqtt] game id"
GAME_ID_BLOCK = [
    GAME_ID_BEGIN,
    "std::uint32_t g_hitz2002_game_id = 0;  // epoch seconds at match start; 0 = no game in progress",
    GAME_ID_END,
]

INCLUDE_ANCHOR = '#include "units.hpp"'
SANITY_WINDOW = 72  # lines after the label in which the anchor line must appear; the installed hook block
                    # itself sits in between (up to ~42 lines), so the window has to be generous


def marker_line(tag: str, end: bool) -> str:
    if end:
        return f"    // [/hitz2002-mqtt] {tag} end"
    return f"    // [hitz2002-mqtt] {tag} begin (injected by scripts/patch_hitz2002_events.py; re-run it to refresh)"


def find_label(lines: list[str], label: str):
    hits = [i for i, line in enumerate(lines) if line.rstrip() == label]
    return hits


def apply_hook(lines: list[str], site: dict) -> tuple[list[str], str]:
    """Returns (new lines, what happened): 'installed', 'refreshed' or 'up to date'."""
    label = site["label"]
    hits = find_label(lines, label)
    if not hits:
        raise SystemExit(
            f"error: no unit holds {label} — the translation moved or this is another game; "
            "re-verify the hook sites against games/hitz2002/stat-map.md"
        )
    if len(hits) > 1:
        raise SystemExit(f"error: {label} appears in {len(hits)} units; expected exactly one")
    at = hits[0]
    window = [line for line in lines[at + 1 : at + 1 + SANITY_WINDOW]]
    if not any(site["sanity"] in line for line in window):
        raise SystemExit(
            f"error: {label}: the {SANITY_WINDOW} lines after it do not hold the site anchor "
            f"(looked for '{site['sanity']}'); the hook site moved, re-verify before patching"
        )
    tag = site["tag"]
    begin, end = marker_line(tag, False), marker_line(tag, True)
    block = site["hook"].split("\n")
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == begin.strip())
        stop = next(i for i, line in enumerate(lines) if line.strip() == end.strip())
        if stop < start:
            raise StopIteration
        state = "refreshed" if lines[start : stop + 1] != block else "up to date"
        lines = lines[:start] + block + lines[stop + 1 :]
    except StopIteration:
        state = "installed"
        lines = lines[: at + 1] + block + lines[at + 1 :]
    return lines, state


def apply_includes(lines: list[str]) -> tuple[list[str], str]:
    begin = "// [hitz2002-mqtt] includes for the event hook (scripts/patch_hitz2002_events.py)"
    end = "// [/hitz2002-mqtt] includes"
    block = INCLUDES.split("\n")
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == begin)
        stop = next(i for i, line in enumerate(lines) if line.strip() == end)
        if stop < start:
            raise StopIteration
        state = "refreshed" if lines[start : stop + 1] != block else "up to date"
        lines = lines[:start] + block + lines[stop + 1 :]
    except StopIteration:
        anchor = next((i for i, line in enumerate(lines) if line.rstrip() == INCLUDE_ANCHOR), None)
        if anchor is None:
            raise SystemExit(f"error: no '{INCLUDE_ANCHOR}' line in the unit; cannot place the includes")
        state = "installed"
        lines = lines[: anchor + 1] + [""] + block + lines[anchor + 1 :]
    return lines, state


def apply_game_id(lines: list[str]) -> tuple[list[str], str]:
    """The defining unit carries the game-id global at file scope, right after the includes block."""
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == GAME_ID_BEGIN)
        stop = next(i for i, line in enumerate(lines) if line.strip() == GAME_ID_END)
        if stop < start:
            raise StopIteration
        state = "refreshed" if lines[start : stop + 1] != GAME_ID_BLOCK else "up to date"
        lines = lines[:start] + GAME_ID_BLOCK + lines[stop + 1 :]
    except StopIteration:
        inc_end = "// [/hitz2002-mqtt] includes"
        anchor = next((i for i, line in enumerate(lines) if line.strip() == inc_end), None)
        if anchor is None:
            raise SystemExit("error: no includes block to hang the game-id definition on; patch includes first")
        state = "installed"
        lines = lines[: anchor + 1] + [""] + GAME_ID_BLOCK + lines[anchor + 1 :]
    return lines, state


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("generated", type=Path, help="the generated/<game> folder eerecomp wrote into")
    ap.add_argument("--check", action="store_true", help="report whether the hooks are in place; change nothing")
    args = ap.parse_args()
    if not args.generated.is_dir():
        print(f"error: {args.generated} is not a folder", file=sys.stderr)
        return 2
    units = sorted(args.generated.glob("unit_*.cpp"))
    if not units:
        print(f"error: no unit_*.cpp in {args.generated}", file=sys.stderr)
        return 2

    # Which unit holds which site (each label exactly once across the whole folder).
    placements = []
    for site in SITES:
        holders = []
        for unit in units:
            with open(unit, encoding="utf-8", newline="") as f:  # newline="": the file's own line endings pass through
                lines = f.read().split("\n")
            if find_label(lines, site["label"]):
                holders.append((unit, lines))
        if len(holders) != 1:
            print(f"error: {site['label']} ({site['name']}) found in {len(holders)} units; expected one", file=sys.stderr)
            return 1
        placements.append((site, holders[0]))

    changed = 0
    for site, (unit, lines) in placements:
        original = lines
        lines, hook_state = apply_hook(lines, site)
        lines, include_state = apply_includes(lines)
        note = f"{site['name']} hook {hook_state}, includes {include_state}"
        if site.get("defines_game_id"):
            lines, gid_state = apply_game_id(lines)
            note += f", game id {gid_state}"
        if lines != original:
            changed += 1
            if not args.check:
                with open(unit, "w", encoding="utf-8", newline="") as f:
                    f.write("\n".join(lines))
            print(f"{unit.name}: {note}{' (would write)' if args.check else ''}")
        else:
            print(f"{unit.name}: {note}")
    if args.check and changed:
        print(f"{changed} unit(s) need the patch; re-run without --check", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())