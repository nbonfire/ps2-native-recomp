# NHL Hitz 2002 stat events over MQTT

The runner can publish the game's stat and play-by-play events — plus a game log of roster and final score —
to an MQTT broker while you play. Nothing game-specific lives in the runtime or the translator:
`runtime/src/mqtt.cpp` is a generic QoS 0 publisher, and `scripts/patch_hitz2002_events.py` injects the Hitz
hooks into the translated units after `scripts/port.sh` has produced them. The event layout is worked out in
`games/hitz2002/stat-map.md` (not tracked; it is the RE reference this feature was built from).

## What gets published

Two topics, both under `<PS2_MQTT_TOPIC_PREFIX>` (prefix defaults to `ps2`):

- `<prefix>/hitz2002/events` — every stat and play-by-play event, enriched with its place in the match.
- `<prefix>/hitz2002/game` — the game log: the roster when a match begins, the final score when it ends.

### Events

Two hooks feed the events topic:

- **StatsEventHandler (0x297fa8)** — every stat the game counts, honouring the game's own gate (with the front
  end in mode 3 the context is not gameplay and the counters stay untouched): goals, hits, knockdowns, pass
  completions, passes, shots, faceoff wins, fight ends.
- **PlayByPlayEventHandler (0x340690)** — the possession/commentary flavour: pass completion 0x1b, possession
  0x20, poke 0x22, strip 0x23.

Payload, one JSON object per event:

```json
{"game":1797973174,"period":1,"time":175,"type":33,"team":1,"slots":[0, 35, 249],"payload":{"release":1}}
```

| field | meaning |
|---|---|
| `game` | the game id: epoch seconds (host wall clock) stamped when the match started; `0` when no game is in progress |
| `period` | the game's period counter (DBManager `+0x3b18`); `0` outside a game |
| `time` | whole seconds left on the period clock (the `tClock` the game object stores at `gp-16684`, float at `+0x1C`), clamped to ≥ 0; `0` outside a game |
| `type` | the game's raw event type (`+0x78`); see the tables below |
| `team` | team id (`+0x08`) |
| `slots` | the event's user slots (`+0x70/+0x71/+0x72`); 0–7 are controllers, 8 is AI/none |
| `payload.release` | stats hook: the shot's release type (`+0x10`); 3 is a one-timer. Meaningful for shots (0x21), stale otherwise |
| `payload.picker` / `payload.prev` | PBYP hook: the picker's and the previous holder's display ids (`+0x14/+0x18`; jersey \| team<<8, 255 = none) |

Event types (decimal, as they appear in the JSON):

| stats hook | | PBYP hook | |
|---|---|---|---|
| 20 | goal (0x14) | 27 | pass completion (0x1b) |
| 22 | hit (0x16) | 32 | possession (0x20) |
| 23 | knockdown (0x17) | 34 | poke (0x22) |
| 27 | pass completion (0x1b) | 35 | strip (0x23) |
| 29 | pass (0x1d) | | |
| 33 | shot (0x21) | | |
| 37 | faceoff win (0x25) | | |
| 40 | fight end (0x28) | | |

Caveats, from the disassembly: slot `+0x72` is never written by `PickupPuck`, so a possession event's third
slot can hold stale pool data; `release` is only meaningful on shots. Both are emitted as-is — a consumer can
tell the event kinds apart by `type` and the payload key.

### Game log

The game id is shared by every hook site: it is defined at file scope in the unit holding the match-start
hook and extern-declared in the others (they compile into one library).

**Game start** — published as the match is set up: the hook sits at the instruction where `tNormalGame`
stores its period clock (0x247f3c), which runs once per match after the load finishes and before the first
period. The roster lists human controller slots only (0–7, the same encoding as the event slots); AI players
are not in it. A slot's side comes from the game's user→team table (DBManager `+0x3b2c`: 0 = home, 1 = away;
any other value means the slot is not in this match), and the name from the choose-sides name-entry buffers
(tUserGameStats, DBManager `+0x3910`, stride `0x2C`, name at `+4`). A controller slot that skipped name entry
appears as `Player <slot>`; names are read as the buffers hold them at match start.

```json
{"game":1797973174,"away":[{"name":"MULVA","slot":0}],"home":[{"name":"LOSER","slot":4}]}
```

**Game end** — published from the game's own game-end path (StatsEventHandler event 0x73, 0x298bbc), and the
game id clears afterwards, so later events report `"game":0,"period":0,"time":0`. Scores are DBManager
`+0x3b1c` (home, team 0) and `+0x3b20` (away, team 1) — the same pair `DidUserWin` (0x297910) compares.

```json
{"game":1797973174,"final":{"away":4,"home":2}}
```

The 0x73 game-end path only runs when a match actually ends, so an end-to-end check of the final-score
message needs a recording that plays a full game; the validation recording (`nameentry.inputs`) ends
mid-match, so the game-end hook is verified by a clean compile plus disassembly review of its site instead.

## Environment

| variable | effect |
|---|---|
| `PS2_MQTT_BROKER` | `host:port` of the broker. Unset: the publisher does nothing (silent) |
| `PS2_MQTT_TOPIC_PREFIX` | prepended to every topic, default `ps2` |
| `PS2_MQTT_DRYRUN` | `1`: write the exact payload to the runner log (stderr) instead of connecting |

The publisher never blocks the game: messages go through a bounded queue drained by one background thread; an
unreachable broker costs queue space and log lines (`[mqtt] ...`), never frames.

## Workflow

`scripts/port.sh` regenerates `generated/<game>/` from eerecomp on every run, wiping any patch, so the order is:

```sh
bash scripts/port.sh hitz2002 <disc-image>          # translate + build (wipes generated hooks)
python3 scripts/patch_hitz2002_events.py generated/hitz2002   # inject the hooks (idempotent)
ninja -C build/native-hitz2002 ps2run               # rebuild the game
```

The patch script finds the four units by their labels (`L_00247F3C:`, `L_00297FA8:`, `L_00298BBC:`,
`L_00340690:`), never by file name, checks an anchor instruction within a few lines after each label (the
period-clock store, the event-pointer copies, the DBManager load), and writes the hooks between marker
comments. Re-running it refreshes the hooks in place; a second run changes nothing, and `--check` reports
whether the hooks are in place without writing.

## Validation against mosquitto (docker compose)

`mosquitto.conf`:

```
listener 1883
allow_anonymous true
```

`compose.yaml`:

```yaml
services:
  mosquitto:
    image: eclipse-mosquitto:2
    ports:
      - "18883:1883"
    volumes:
      - ./mosquitto.conf:/mosquitto/config/mosquitto.conf:ro
```

```sh
docker compose up -d
PS2_MQTT_BROKER=127.0.0.1:18883 python3 scripts/play.py --game hitz2002 --frames 6000 \
    -- --replay games/hitz2002/states/<a-recording>.inputs --replay-continue
docker compose exec mosquitto mosquitto_sub -h localhost -t 'ps2/hitz2002/game' -v
docker compose exec mosquitto mosquitto_sub -h localhost -t 'ps2/hitz2002/events' -v
```

`mosquitto_sub -v` prints `<topic> <payload>` per message. A match in progress looks like:

```
ps2/hitz2002/game {"game":1797973174,"away":[{"name":"MULVA","slot":0}],"home":[{"name":"LOSER","slot":4}]}
ps2/hitz2002/events {"game":1797973174,"period":1,"time":179,"type":27,"team":0,"slots":[8, 4, 0],"payload":{"picker":6,"prev":5}}
ps2/hitz2002/events {"game":1797973174,"period":1,"time":175,"type":33,"team":1,"slots":[0, 35, 249],"payload":{"release":1}}
ps2/hitz2002/events {"game":1797973174,"period":1,"time":175,"type":32,"team":0,"slots":[8, 0, 0],"payload":{"picker":1,"prev":260}}
ps2/hitz2002/events {"game":1797973174,"period":1,"time":171,"type":32,"team":1,"slots":[8, 4, 0],"payload":{"picker":257,"prev":1}}
```

(the roster at match start, then a pass completion, a shot, two possessions — lines are from the nameentry
validation replay; numbers are decimal, see the table above.)

Without docker, the same loop runs against the repo's own test broker (Python 3 standard library only):

```sh
python3 tests/mqtt_broker.py --port 18883 --dump /tmp/mqtt.jsonl   # broker, records every PUBLISH
python3 tests/mqtt_broker.py --client 127.0.0.1:18883 --filter 'ps2/hitz2002/'   # subscriber: both topics
PS2_MQTT_BROKER=127.0.0.1:18883 python3 scripts/play.py --game hitz2002 --frames 6000 ...
```

`tests/mqtt_broker.py --dump FILE` appends one JSON line per PUBLISH (`{"t":..., "topic":..., "payload":...}`);
the client mode prints and optionally writes (`--out FILE`) everything its filter matches. The publisher itself
is unit-tested without a broker or a game: `ninja -C build/ci ps2mqtttest && build/ci/ps2mqtttest`.