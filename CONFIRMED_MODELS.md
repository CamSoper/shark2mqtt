# Confirmed Working Models

**Thank you.** Seriously. Every entry on this list exists because somebody took the time to plug in their vacuum, run shark2mqtt, and then come back to tell me it worked. That feedback is gold. It's the only way I find out which models behave like mine and which ones have their own quirks -- I only own two robots, so without these reports I'd be flying blind.

If your model isn't listed and shark2mqtt works for you, please drop a note on [issue #10](https://github.com/CamSoper/shark2mqtt/issues/10) so I can add you to the list. Model number, region, and any quirks you noticed are all I need. You can also just submit a PR adding yourself to this list.

Other SharkNinja robot vacuums likely work too. This list reflects what's been reported in the wild, not the limit of what's supported.

## The List

| Model | Region | Reported by | Notes |
|---|---|---|---|
| UR250BEXUS (Shark AI Ultra, UR2500SR) | US | [@CamSoper](https://github.com/CamSoper) | Dev hardware |
| UR2360EEUS (Shark Matrix Plus, UR2360S) | US | [@CamSoper](https://github.com/CamSoper) | Dev hardware |
| RV2110DDUS | US | [@gogorichie](https://github.com/gogorichie) ([#9](https://github.com/CamSoper/shark2mqtt/issues/9)) | |
| RV2820VEUS | US | [@400HPMustang](https://github.com/400HPMustang) ([#8](https://github.com/CamSoper/shark2mqtt/issues/8)) | Pause command not honored by vacuum |
| RV2820YECA (PowerDetect 2-in-1) | Canada (`us` region) | [@hslabbert](https://github.com/hslabbert) ([#4](https://github.com/CamSoper/shark2mqtt/issues/4)) | |
| AV251WAXUS | US | [@Slivacki](https://github.com/Slivacki) ([#1](https://github.com/CamSoper/shark2mqtt/issues/1)) | |
| UR250BE0US | US | [@Pau1ey](https://github.com/Pau1ey) ([#8](https://github.com/CamSoper/shark2mqtt/issues/8)) | |
| Shark PowerDetect (model unspecified) | EU | [@hjennerway](https://github.com/hjennerway) ([#3](https://github.com/CamSoper/shark2mqtt/issues/3)) | |
| RV2520A0US | US | [@emann3](https://github.com/emann3) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| RV2520AZUS | US | [@emann3](https://github.com/emann3) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| AV251WAYUS | US | [@emann3](https://github.com/emann3) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| RV2820ZEUS (vac/mop) | US | [@emann3](https://github.com/emann3) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| RV2800ZEEU (vac/mop) | Germany (`eu` region) | [@belzadur](https://github.com/belzadur) | Room cleaning wet and dry via `clean_rooms` (`clean_type: wet` reports Operating_Mode MOP). `warning_code` 8 = refill water tank, 43 = docked, no issue (observed) |
| RV750R01US | US | [@rmiles7721](https://github.com/rmiles7721) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| AV2870ZEUS | US | [@deftones064](https://github.com/deftones064) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | Firmware `V0.0.32-3d-20250714V6.6.1` |
| AV301WXEUK | EU | [@Adouken](https://github.com/Adouken) | Works with both wet and dry commands
| UR26503CUS | US | [@smacdmac101](https://github.com/smacdmac101) | Two units tested; eco and normal fan speeds appear reversed |
| AV2510SYUS | US | [@munsterlander](https://github.com/munsterlander) ([#15](https://github.com/CamSoper/shark2mqtt/issues/15)) | |
| RV2610WZUS | US | [@nerzki](https://github.com/nerzki) ([#15](https://github.com/CamSoper/shark2mqtt/issues/15)) | |
| AV2610BZUS | US | [@AndrewBreyen](https://github.com/AndrewBreyen) ([#21](https://github.com/CamSoper/shark2mqtt/issues/21)) | |
| RV300WXEUK | EU | [@guyank](https://github.com/guyank) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| UR1300S3US | US | [@rene-aguirre](https://github.com/rene-aguirre) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | Costco model |
| UR235BCDUS | US | [@johnluetke](https://github.com/johnluetke) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| RV2310CDUS | US | [@dewbot6](https://github.com/dewbot6) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | |
| RV2910XEUS (Shark PowerDetect) | US | [@firedino1234](https://github.com/firedino1234) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | State stays Idle / `operating_mode: unknown` during active cleaning; updates correctly on return to base |
| RV2620WKUK | UK (`eu` region) | [@maughanorama](https://github.com/maughanorama) ([#48](https://github.com/CamSoper/shark2mqtt/issues/48)) | skegox only (not on Ayla). Via the [HA add-on](https://github.com/400HPMustang/shark2mqtt-addon) |
| RV2920XEUS (PowerDetect ThermaCharged 2-in-1) | US | [@alvaropiaggio-gif](https://github.com/alvaropiaggio-gif) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | Water level not exposed (persistent global setting on the robot) |
| RV2620WTUS | US | [@BrokenKage](https://github.com/BrokenKage) ([#63](https://github.com/CamSoper/shark2mqtt/issues/63)) | Running on Kubernetes (Talos). Map, room cleans, pause/start, dock, locate, fan speed and mop settings all confirmed |
| RV3020XEUS (PowerDetect 2-in-1) | US | [@dmarks34](https://github.com/dmarks34) ([#46](https://github.com/CamSoper/shark2mqtt/issues/46), [#64](https://github.com/CamSoper/shark2mqtt/issues/64)) | Via the [HA add-on](https://github.com/400HPMustang/shark2mqtt-addon). `job_active` stays off during a whole-floor vacuum + mop run; use `mission_complete` there |
| RVA1226DUK | UK (`eu` region) | [@adambirds](https://github.com/adambirds) | skegox only (not on Ayla). Via the [HA add-on](https://github.com/400HPMustang/shark2mqtt-addon). Firmware `V1.0.22-20260916V6.6.10`. Login, discovery, status, rooms and floor plan all came through first time |
| RV2120CDUS | US | [@bmcdonough](https://github.com/bmcdonough) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | skegox only (not on Ayla). Via the [HA add-on](https://github.com/400HPMustang/shark2mqtt-addon). Login and discovery confirmed from logs |
| RV3020XECA (PowerDetect UV Reveal) | Canada | [@Peaceout32](https://github.com/Peaceout32) ([#10](https://github.com/CamSoper/shark2mqtt/issues/10)) | Docker on Unraid, plain MQTT without Home Assistant. Single- and multi-room vacuum-only cleans, dock, status, room names and floor plan confirmed |
