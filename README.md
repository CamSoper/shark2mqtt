# shark2mqtt

Bridge SharkNinja robot vacuums to [Home Assistant](https://www.home-assistant.io/) via MQTT autodiscovery.

> [!NOTE]
> **EU region support:** Set `SHARK_REGION=eu` to use with EU Shark accounts. Thanks to [@hjennerway](https://github.com/hjennerway) for capturing the EU API traffic that made this possible.
>
> **APAC region support:** Set `SHARK_REGION=apac` to use with APAC Shark accounts. APAC accounts use the skegox backend only, so Ayla-based features (`AYLA_MERGE`, Ayla room fallback) don't apply. Thanks to [@fanuch](https://github.com/fanuch) for testing against a real APAC account.

## Confirmed Working Models

A growing list of models confirmed working in the wild lives in [CONFIRMED_MODELS.md](CONFIRMED_MODELS.md). Other SharkNinja robot vacuums likely work too -- the list reflects what's been reported, not the limit of what's supported. If your model isn't on it, please let me know.

## Quick Start

1. Copy the example config and fill in your credentials:

   ```bash
   cp config.example.env .env
   # Edit .env with your Shark account and MQTT broker details
   ```

2. Run with Docker Compose:

   ```bash
   docker compose up -d
   ```

## Home Assistant OS Add-on

Running HAOS? [@400HPMustang](https://github.com/400HPMustang) built an HA add-on that wraps shark2mqtt: **[400HPMustang/shark2mqtt-addon](https://github.com/400HPMustang/shark2mqtt-addon)**. Install it from the HA Add-on Store -- no Docker setup needed.

The add-on is maintained separately. File add-on-specific issues on that repo; shark2mqtt issues stay here.

## Pre-built Image

A pre-built image is available from GitHub Container Registry:

```bash
docker run -d \
  --name shark2mqtt \
  --env-file .env \
  -v shark2mqtt_data:/data \
  --restart unless-stopped \
  ghcr.io/camsoper/shark2mqtt:latest
```

Or with Docker Compose (no `build` needed):

```yaml
services:
  shark2mqtt:
    image: ghcr.io/camsoper/shark2mqtt:latest
    env_file: .env
    volumes:
      - shark2mqtt_data:/data
    restart: unless-stopped

volumes:
  shark2mqtt_data:
```

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `SHARK_USERNAME` | Yes | | Shark account email |
| `SHARK_PASSWORD` | Yes | | Shark account password |
| `MQTT_HOST` | Yes | | MQTT broker hostname |
| `SHARK_REGION` | No | `us` | `us`, `eu` or `apac` |
| `SHARK_HOUSEHOLD_ID` | No | Auto-discovered | SharkNinja household ID |
| `MQTT_PORT` | No | `1883` | MQTT broker port |
| `MQTT_USERNAME` | No | | MQTT broker username |
| `MQTT_PASSWORD` | No | | MQTT broker password |
| `MQTT_TLS` | No | `false` | Connect to the broker over TLS (usually with `MQTT_PORT=8883`). Uses the system's trusted CAs unless `MQTT_CA_CERT` is set |
| `MQTT_CA_CERT` | No | | Path to a CA certificate (PEM) for the broker. Setting it turns TLS on |
| `MQTT_TLS_INSECURE` | No | `false` | Skip the broker's certificate and hostname check (self-signed certs you can't add a CA for). Only for a broker on a network you trust |
| `MQTT_PREFIX` | No | `shark2mqtt` | MQTT topic prefix |
| `POLL_INTERVAL` | No | `300` | Polling interval in seconds |
| `POLL_INTERVAL_ACTIVE` | No | `20` | Polling interval while a robot is cleaning, returning, paused or on a job (online robots only) |
| `PAUSE_OPERATING_MODE` | No | `1` | `Operating_Mode` value sent for pause: `1` or `0`. Some models ignore `1`; `0` is also "stop" on many models, so test it first |
| `AUTH_ONCE` | No | `false` | Log in, save the token and exit (the same as the `--auth-once` flag; see [Authentication](#authentication)) |
| `BROWSER_LOGIN` | No | `true` | Set `false` to never launch the automated browser login. A missing or expired token then logs a "Shark login needed" error instead (see [Authentication](#authentication)) |
| `TOKEN_DIR` | No | `/data` | Directory for persisted auth tokens |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. At `DEBUG`, a browser login also saves `auth_debug.har` in `TOKEN_DIR`. Passwords, cookies, login codes and tokens are stripped from it, but it still shows your account's traffic and email address: don't attach it to an issue without reading it first |
| `NO_MOP_ROBOTS` | No | | Comma-separated robot names or DSNs that have **no** mop. Hides water flow and Wet/Dry/Deep even if auto-detection thinks otherwise |
| `MOP_ROBOTS` | No | | Comma-separated robot names or DSNs that **do** mop, for when auto-detection misses one |
| `AYLA_MERGE` | No | `false` | Half-migrated accounts: also publish robots that are only on the older Ayla backend (see [#46](https://github.com/CamSoper/shark2mqtt/issues/46)) |
| `MAP_IMAGE` | No | `true` | Publish a floor plan image entity (see [Floor plan](#floor-plan)) |
| `MAP_SHOW_SCAN` | No | `false` | Draw the robot's floor scan (walls, explored floor) under the rooms |

See [`config.example.env`](config.example.env) for a ready-to-edit template.

### Docker secrets

Docker Compose and Swarm can provide credentials as files mounted in `/run/secrets`.
Use the existing environment variable names as the secret file names, such as
`SHARK_PASSWORD` and `MQTT_PASSWORD`. No `_FILE` variables or entrypoint changes
are needed.

Configuration precedence is **environment variables > `.env` > Docker secrets**.
To use a secret, omit the corresponding variable from the environment and any
`.env` file entirely. Even an empty environment variable overrides a secret.

For a Swarm stack, first create `SHARK_PASSWORD` and `MQTT_PASSWORD` as external
Docker secrets, then attach them to the service:

```yaml
services:
  shark2mqtt:
    image: ghcr.io/camsoper/shark2mqtt:latest
    environment:
      SHARK_USERNAME: user@example.com
      MQTT_HOST: mqtt.example.com
      MQTT_USERNAME: shark2mqtt
    secrets:
      - SHARK_PASSWORD
      - MQTT_PASSWORD
    volumes:
      - shark2mqtt_data:/data

secrets:
  SHARK_PASSWORD:
    external: true
  MQTT_PASSWORD:
    external: true

volumes:
  shark2mqtt_data:
```

## Authentication

shark2mqtt authenticates to SharkNinja's cloud using a browser-based Auth0 flow. The container runs a headed Chromium browser inside a virtual display (`xvfb`) to complete login automatically.

Auth tokens are persisted to the `/data` volume so the browser flow only runs when tokens expire.

To test authentication without starting the full service:

```bash
docker compose run --rm shark2mqtt --auth-once
```

This authenticates, lists discovered vacuums, saves tokens, and exits.

### If the "Verify you are human" challenge never passes

Cloudflare's bot detection occasionally flags the automated browser on some hosts or networks, leaving the Turnstile checkbox unchecked forever (with a red validation border in the failure screenshot). If you've hit this, you can bootstrap tokens on a different machine and copy them over:

1. On a desktop or laptop (ideally on a different network, e.g. your main PC rather than the server), clone this repo and run the auth flow once:

   ```bash
   docker compose run --rm shark2mqtt --auth-once
   ```

2. Copy `shark2mqtt_tokens.json` from that machine's `/data` volume into the `/data` volume on your server.

3. Start the service normally. It will use the saved refresh token and skip the browser flow entirely.

If you always supply tokens this way, set `BROWSER_LOGIN=false` so the service never tries the automated login itself. When the token stops working it logs "Shark login needed" instead. Copy in a fresh `shark2mqtt_tokens.json` and restart. [shark-token-saver](https://github.com/Heff2010/shark-token-saver) by [@Heff2010](https://github.com/Heff2010) is a companion app that makes that token file for you.

The refresh token is long-lived, so once you have a working `shark2mqtt_tokens.json` the browser flow shouldn't be needed again unless SharkNinja revokes the session (e.g. after a password change).

Repeated failed attempts can temporarily lock your SharkNinja account, so shark2mqtt rations them: at most 3 browser logins a day, and a 30-minute pause after 2 failures in a row (or after Auth0 rate-limits it). A login failure no longer exits the service: it stays connected to MQTT, sets `shark2mqtt/status` to `auth_error`, and tries again later. That allowance is saved in `shark2mqtt_authstate.json` next to the token file, so restarting the container doesn't reset it. Copying in a fresh `shark2mqtt_tokens.json`, or changing the Shark username or password, and restarting clears the pause (not the daily limit; once that's used up, it waits for the next UTC day). If Auth0 itself is down or rate-limiting (HTTP 429/5xx), shark2mqtt waits and retries the saved refresh token instead of starting a browser login. Only the last 5 `auth_failure_*.png` screenshots are kept.

### If login says "Your account has been locked"

This one is a different animal from the Turnstile problem above, and the message is misleading. The signature is:

- The automated login fails with *"Your account has been locked. Please check your email to log in"*.
- No lockout email ever arrives (check spam).
- Logging into [login.sharkninja.com](https://login.sharkninja.com) by hand, in a normal browser, with the same credentials, works immediately.
- Resetting your password changes nothing -- you get a byte-identical failure screenshot.

That combination means Auth0's risk-based bot detection has flagged the *automated sign-in pattern*, not your account. There is nothing wrong with your credentials and nothing to unlock. Thanks to @dewbot6 for diagnosing this in [#38](https://github.com/CamSoper/shark2mqtt/issues/38).

**What to do:** stop the retry loop and wait it out. Set the restart policy to `no` (or stop the add-on) and leave it alone. In the one case we have data on ([#38](https://github.com/CamSoper/shark2mqtt/issues/38)) the block took about 10 days to clear, after which a normal restart logged in cleanly. Try again every day or two rather than assuming it's permanent. Retrying against an already-flagged pattern tends to extend the block rather than clear it.

While you're waiting, it's worth confirming this isn't just a dead refresh token, which produces a similar "vacuum went unavailable but the app works fine" symptom. Look for this in the logs:

```
Auth0 refresh_token grant failed: <reason>
```

The reason is logged as of v1.5.5. An `invalid_grant` there means the saved token was revoked (a password change will do it), in which case you need a fresh browser login rather than a wait -- see the token bootstrap steps above.

If you hit this, please add what you find to [#38](https://github.com/CamSoper/shark2mqtt/issues/38), especially how long the block took to clear. How long the cooldown actually runs is still an open question.

## Home Assistant Entities

Each vacuum is automatically discovered by Home Assistant with the following entities:

| Entity | Type | Description |
|---|---|---|
| `vacuum.<name>` | Vacuum | Main entity with start/stop/pause/return/locate/fan speed |
| `sensor.<name>_battery` | Sensor | Battery level (%) |
| `sensor.<name>_rssi` | Sensor | WiFi signal strength (dBm) |
| `sensor.<name>_error_text` | Sensor | Current error description |
| `binary_sensor.<name>_warning` | Binary Sensor | On when the robot reports a warning |
| `binary_sensor.<name>_emptying_bin` | Binary Sensor | On while the base empties the robot's bin |
| `sensor.<name>_dock_error_code` | Sensor | Diagnostic: the base's error code |
| `sensor.<name>_total_runtime` | Sensor | Diagnostic: lifetime cleaning time, in hours |
| `binary_sensor.<name>_replace_battery` | Binary Sensor | Diagnostic: the robot says its battery needs replacing |
| `binary_sensor.<name>_recommend_rest_and_recharge` | Binary Sensor | Diagnostic: the robot recommends a rest and recharge |
| `button.<name>_deep` | Button | Deep clean (models with Wet/Dry clean mode only) |

The IDs above are what Home Assistant typically creates; it may name some entities from their display name instead (for example `sensor.<name>_total_runtime` rather than `sensor.<name>_runtime`), so check the device page for the exact IDs.
| `binary_sensor.<name>_charging` | Binary Sensor | Charging state |
| `binary_sensor.<name>_error` | Binary Sensor | Error state (on when error present) |
| `button.<name>_clean_<room>` | Button | One-tap room cleaning (one per room) |
| `select.<name>_clean_mode` | Select | Normal or Matrix (double-pass) cleaning mode |
| `select.<name>_water_flow` | Select | Mop water flow level (vac+mop models only) |
| `binary_sensor.<name>_clean_tank_empty` | Binary Sensor | Base's clean water tank empty or removed (mop-washing bases only) |
| `binary_sensor.<name>_dirty_tank_full` | Binary Sensor | Base's dirty water tank full or removed (mop-washing bases only) |
| `image.<name>_floor_plan` | Image | Floor plan: room outlines with names and areas |
| `sensor.<name>_sys_st` | Sensor | Diagnostic: the robot's `sys_st` system status code (models that report `Operating_Mode_Ex` only) |
| `binary_sensor.<name>_job_active` | Binary Sensor | Diagnostic: on while a clean job exists, including while paused (models that report `AreasToClean_V3` only) |
| `binary_sensor.<name>_mission_complete` | Binary Sensor | Diagnostic: the robot's raw `MissionComplete` flag (models that report it only). On some models it stays off for a whole-floor run, including the dock visit between a vacuum pass and a mop pass, where `job_active` never turns on. What it means varies by model, so check it against your robot before automating on it |

Room buttons, the clean mode select and the Deep button appear automatically when room data is available from the Shark cloud. The water flow select appears on models that report `MopPlateAttached`, and the Wet/Dry clean mode plus Deep button on models that report a real `CleaningParameters` value. That's auto-detection from shadow fields, and it isn't perfect: some vacuum-only models (a UR2360EEUS, for one) carry mop fields too. If a robot gets mop controls it can't use, or misses ones it should have, list it in `NO_MOP_ROBOTS` or `MOP_ROBOTS`.

To save cloud calls, the robot list is re-read hourly rather than every poll, so a robot you add in the SharkClean app shows up within an hour (or right away after a restart).

Every entity goes unavailable when either the robot or shark2mqtt itself is down: entities watch both `shark2mqtt/<id>/available` and the bridge's `shark2mqtt/status` (which the broker sets to `offline` if shark2mqtt dies). A robot also goes unavailable when the Shark cloud reports it offline for two polls in a row; the vacuum's `cloud_online` attribute shows the cloud's raw flag. Two things keep that from flapping: a disconnect has to last 15 minutes before it counts (robots re-open their cloud connection many times a day), and a robot on the legacy Ayla backend stays available while it has reported data in the last 24 hours, because Ayla lists some working robots as offline. Room buttons for names that don't slug to Latin characters (Cyrillic, Chinese, ...) get a short hash in their ID, so each room gets its own button.

Each robot also has an "error" device trigger for automations, fed by `shark2mqtt/<id>/error_event`, which fires once each time a new error code appears.

`shark2mqtt/status` is retained JSON: `{"state": "online"}`, `{"state": "offline"}`, or `{"state": "auth_error", "reason": ..., "message": ...}`, where `reason` is one of `backoff`, `rate_limited`, `unavailable`, `daily_limit`, `login_needed` or `failed`. It returns to `online` once a poll succeeds again.

The tank sensors appear only on robots whose shadow reports `DockSensorData` (bases that wash the mop and refill the robot). The base only updates them while the robot is docked, so expect a change to show up at the next poll after the robot returns.

On robots that report both `Operating_Mode_Ex` (with `sys_st`) and `AreasToClean_V3`, such as the UR2850ZEUS, the vacuum state comes from `sys_st` and the current job rather than `DockedStatus`, `Charging_Status` and `Operating_Mode`, which can lag or go stale on those models. Fast polling also stays on while a job exists. Other models keep the existing state logic.

An error device trigger fires when a new error is detected, usable in HA automations.

### Floor plan

The `image.<name>_floor_plan` entity is drawn from the room file the Shark app uses
(`MARD`, which shark2mqtt already downloads for room names): each room's outline in
its own colour, labelled with its name and area in m². Set `MAP_SHOW_SCAN=true` to
draw the robot's own floor scan (walls and explored floor) underneath.

It's an SVG, so labels stay sharp at any size, and it's served by Home Assistant
like any other image entity, so it's only visible to signed-in users. Show it with
a picture-entity card:

```yaml
type: picture-entity
entity: image.<name>_floor_plan
show_name: false
show_state: false
```

The plan updates when the room file changes, i.e. after you edit rooms in the Shark
app and shark2mqtt restarts. Currently drawn for accounts on the SharkNinja (skegox)
API, which covers EU accounts and migrated US ones; pure-Ayla accounts don't keep
the file around yet. The scan's cell meanings (wall, floor, unexplored) were worked
out from RV2800ZEUK and RV2800YEUK units, so other models may shade differently.
Set `MAP_IMAGE=false` to turn it off.

### Vacuum States

| State | Description |
|---|---|
| `cleaning` | Vacuuming, mopping, or exploring |
| `paused` | Paused mid-clean |
| `returning` | Returning to dock |
| `docked` | On dock, idle or charging |
| `idle` | Stopped, not docked |
| `error` | Error detected |

### Fan Speeds

`eco`, `normal`, `max` — set via the fan speed control on the vacuum card. The selected speed is preserved while docked (the hardware resets to eco, but shark2mqtt remembers your choice).

## Commands

Standard vacuum commands (start, stop, pause, return to base, locate) work through the Home Assistant vacuum card.

### Room Cleaning

When room data is available from the Shark cloud, shark2mqtt creates **button entities** for each room (e.g., `button.shark_robot_clean_kitchen`). Press a button to start cleaning that room.

A **Clean Mode** select entity (`select.shark_robot_clean_mode`) lets you toggle between:

- **Normal** — single-pass clean
- **Matrix** — two-pass UltraClean (deep clean)

The selected mode applies to all room button presses.

### Advanced: `vacuum.send_command`

For automations that need multi-room cleaning or fine-grained control, you can still use `vacuum.send_command`:

#### Clean a Single Room

```yaml
service: vacuum.send_command
target:
  entity_id: vacuum.shark_robot
data:
  command: clean_room
  params:
    room: "Kitchen"
```

#### Clean Multiple Rooms

```yaml
service: vacuum.send_command
target:
  entity_id: vacuum.shark_robot
data:
  command: clean_rooms
  params:
    rooms: ["Kitchen", "Living Room"]
    clean_type: "dry"       # optional, default: dry
    clean_count: 1          # optional, default: 1
```

#### Deep Clean (Matrix Clean)

Two-pass UltraClean mode:

```yaml
service: vacuum.send_command
target:
  entity_id: vacuum.shark_robot
data:
  command: matrix_clean
  params:
    room: "Kitchen"
```

shark2mqtt checks these before anything reaches Shark's cloud, and logs a warning and ignores the command otherwise: `rooms` takes 1-32 room names of up to 64 characters, `clean_count` is 1-3, `mode` is `UserRoom` or `UltraClean`, and `clean_type` is `dry` or `wet`. Any other command name must be one of the vacuum's own commands (`start`, `stop`, `pause`, `return_to_base`, `locate`, `mop`, `vacuum_and_mop`). Each robot also takes at most 10 commands a minute, so a runaway automation can't hammer the cloud.

## Contributing

This project scratches a personal itch — I'm sharing it in case it helps others, not looking to take on a maintenance burden. If something doesn't work for you, please submit a **pull request** rather than an issue. I only own two vacuum models, so I can't test or troubleshoot devices I don't have. PRs with fixes or support for additional models are welcome; issues requesting changes are likely to be closed.

### Capturing a shadow dump

Nearly every model-specific fix here started as a shadow dump from someone else's hardware, so if you're reporting or fixing behaviour on a model I don't own, this is the single most useful thing to include.

Set `LOG_LEVEL=debug` and look for these lines, logged once per poll cycle per device:

```
Shadow values for <name>: {...}        # skegox backend
Ayla property values for <name>: {...} # Ayla backend
```

That's every property the device reports, **with its value**. Long blobs (map URLs, error logs) are truncated so the line stays readable.

Two things worth knowing:

- Some properties only hold their interesting value while a clean is actively assigned. `AreasToClean_V3`, for example, reverts to `*` once the robot docks, so start the clean and capture within the first couple of poll cycles. Setting `POLL_INTERVAL_ACTIVE=5` helps.
- Dumps contain your DSN, floor IDs, and room names. Redact them before posting.

## Acknowledgements

Big thanks to the folks who've made this project better than I could've made it alone:

- [@hjennerway](https://github.com/hjennerway) -- captured the EU API traffic that made EU region support possible.
- [@hslabbert](https://github.com/hslabbert) -- patiently dug through round after round of DEBUG shadow dumps to shake out the room-naming bugs on PowerDetect models ([#4](https://github.com/CamSoper/shark2mqtt/issues/4)). Led to the MARD-as-authoritative-room-source fix.
- [@400HPMustang](https://github.com/400HPMustang) -- built the [Home Assistant OS add-on](https://github.com/400HPMustang/shark2mqtt-addon).
- [@Shadinss](https://github.com/Shadinss) -- ran capture after capture on RV2820YEUS mop behaviour ([#27](https://github.com/CamSoper/shark2mqtt/issues/27)), turning up the `cleantype: "wet"` payload and error code 48. Also the reason shadow dumps now log property *values* -- he was the one who pointed out they only ever logged the names.
- [@dewbot6](https://github.com/dewbot6) -- worked out that Auth0's "your account has been locked" message is bot detection flagging the automated login rather than a real lock ([#38](https://github.com/CamSoper/shark2mqtt/issues/38)), and found the `page.goto()` call sitting outside the try/except that fed the circuit breaker ([#37](https://github.com/CamSoper/shark2mqtt/pull/37)).
- [@xytras78](https://github.com/xytras78) -- caught that dry room cleans report `Operating_Mode 6` and had therefore been showing as `idle` in Home Assistant for their entire duration ([#39](https://github.com/CamSoper/shark2mqtt/pull/39)). Tested every mode on hardware and wrote down the negative result for mode 5 so nobody has to run that experiment again.
- [@adurham](https://github.com/adurham) -- added mop water flow level control after spotting `Flow_Mode` in a shadow dump ([#36](https://github.com/CamSoper/shark2mqtt/pull/36)), with a control test against the known-good `Power_Mode` path.

## Building from Source

```bash
git clone https://github.com/CamSoper/shark2mqtt.git
cd shark2mqtt
docker build -t shark2mqtt .
```

The image is ~1.2 GB due to the bundled Chromium browser required for authentication.
