# NHL Hitz 2002 stat events over MQTT

The runner can publish the game's stat and play-by-play events to an MQTT broker while you play. Nothing
game-specific lives in the runtime or the translator: `runtime/src/mqtt.cpp` is a generic QoS 0 publisher, and
`scripts/patch_hitz2002_events.py` injects the two Hitz hooks into the translated units after `scripts/port.sh`
has produced them. The event layout is worked out in `games/hitz2002/stat-map.md` (not tracked; it is the RE
reference this feature was built from).

## What gets published

Topic: `<PS2_MQTT_TOPIC_PREFIX>/hitz2002/events` (prefix defaults to `ps2`).

Two hooks feed it:

- **StatsEventHandler (0x297fa8)** — every stat the game counts, honouring the game's own gate (with the front
  end in mode 3 the context is not gameplay and the counters stay untouched): goals, hits, knockdowns, pass
  completions, passes, shots, faceoff wins, fight ends.
- **PlayByPlayEventHandler (0x340690)** — the possession/commentary flavour: pass completion 0x1b, possession
  0x20, poke 0x22, strip 0x23.

Payload, one JSON object per event:

```json
{"type":33,"team":0,"slots":[8, 0, 0],"payload":{"release":1}}
```

| field | meaning |
|---|---|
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

The patch script finds the two units by their entry labels (`L_00297FA8:`, `L_00340690:`), never by file name,
checks that the event pointer is copied out of a0 right after each label, and writes the hooks between marker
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
docker compose exec mosquitto mosquitto_sub -h localhost -t 'ps2/hitz2002/events' -v
```

`mosquitto_sub -v` prints `<topic> <payload>` per message. A match in progress looks like:

```
ps2/hitz2002/events {"type":33,"team":0,"slots":[8, 0, 0],"payload":{"release":1}}
ps2/hitz2002/events {"type":20,"team":0,"slots":[8, 8, 8],"payload":{"release":0}}
ps2/hitz2002/events {"type":27,"team":0,"slots":[8, 8, 0],"payload":{"picker":3,"prev":5}}
ps2/hitz2002/events {"type":32,"team":1,"slots":[8, 8, 0],"payload":{"picker":257,"prev":5}}
```

(shots, a goal, a pass completion, a possession — numbers are decimal; see the table above.)

Without docker, the same loop runs against the repo's own test broker (Python 3 standard library only):

```sh
python3 tests/mqtt_broker.py --port 18883 --dump /tmp/mqtt.jsonl   # broker, records every PUBLISH
python3 tests/mqtt_broker.py --client 127.0.0.1:18883 --filter 'ps2/hitz2002/events'   # subscriber
PS2_MQTT_BROKER=127.0.0.1:18883 python3 scripts/play.py --game hitz2002 --frames 6000 ...
```

`tests/mqtt_broker.py --dump FILE` appends one JSON line per PUBLISH (`{"t":..., "topic":..., "payload":...}`);
the client mode prints and optionally writes (`--out FILE`) everything its filter matches. The publisher itself
is unit-tested without a broker or a game: `ninja -C build/ci ps2mqtttest && build/ci/ps2mqtttest`.