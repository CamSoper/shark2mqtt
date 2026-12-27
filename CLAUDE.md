# CLAUDE.md — shark2mqtt

Standing orders (including keeping the Home Assistant add-on working): @AGENTS.md

## What This Is

Standalone Python service bridging SharkNinja robot vacuums to Home Assistant via MQTT autodiscovery. Auth → cloud API → MQTT.

## How It Works

1. **Auth**: Patchright (undetected Playwright fork) launches **headed** Chromium via `xvfb-run` to log into Auth0. Cloudflare Turnstile auto-passes in headed mode (blocks headless). CDP `Network.requestWillBeSent` captures the custom-scheme redirect. Tokens persisted to disk.
2. **Device API**: REST calls to `stakra.slatra.thor.skegox.com`. Bearer token + API key. Request signatures are required headers but **NOT validated** server-side — random hex strings are accepted.
3. **Room data**: First choice is the robot's MARD room-definition file (skegox `MARD` property file, a presigned S3 fetch, re-read every 6 h; else Ayla's `Mobile_App_Room_Definition`, cached by datapoint URL). It carries room outlines, the current floor id and the `AZ_n` -> display-name map that room cleans need, and it also drives the floor-plan image (`map_render.py`). Without a MARD: skegox shadow `Robot_Room_List` (format `FloorID:Room1:Room2:...`), then Ayla `GET_Robot_Room_List` for devices whose skegox list is empty (rooms configured before the skegox migration). Ayla data is fetched once at startup.
4. **MQTT**: HA autodiscovery for vacuum, battery, RSSI, charging, and error entities. Commands via `vacuum.send_command`.

## Non-Obvious Implementation Details

**Auth redirect capture**: Playwright route interception and response handlers do NOT catch Auth0's 302 chain to `com.sharkninja.shark://`. The ONLY working method is CDP `Network.requestWillBeSent`.

**Signatures are decorative**: The `x-iotn-request-signature` header must exist with valid format but the value is not checked. Do not waste time reproducing the signing algorithm.

**Skegox property names**: Skegox shadow uses bare names (`Operating_Mode`), Ayla uses `GET_`/`SET_` prefixes. `SharkVacuum.from_skegox()` adds the `GET_` prefix to match the constants.

**Per-model clean commands**: Devices with `AreasToClean_V3` in their shadow (e.g., UR2360EEUS) use the V3 dict format. Devices without it (e.g., UR250BEXUS) use `Areas_To_Clean` with list format (`["Mode:Room"]`) plus `Operating_Mode: 2`. Detected automatically from shadow properties.

## Releases

To release, add `releases/vX.Y.Z.md` with the notes and merge it to `main`; `release.yml` does the rest (`releases/README.md`). Pushing a `vX.Y.Z` tag or publishing a release by hand still works.

Local git tags may be stale. When tagging a release, always check GitHub for the latest tag (e.g., `gh api repos/CamSoper/shark2mqtt/tags --jq '.[0].name'`) before determining the next version number.

## If Message Signing Starts Being Enforced

`@CamSoper` has notes. Ask him for them.
