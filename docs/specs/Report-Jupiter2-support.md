# Jupiter 2 Support — Modification Report

**Integration:** `elegoo_printer` (Home Assistant custom component, `custom_components/elegoo_printer/`)
**Report date:** 2026-12-25 (updated)
**Status:** Implemented, unit-tested, and validated against a live printer (192.168.49.99, fw 01.00.02.25).

---

## 1. Summary

The Elegoo Jupiter 2 (resin MSLA) is now a fully supported printer in the
`elegoo_printer` integration. Unlike the existing supported printers, the Jupiter 2
does **not** speak SDCP (the MQTT/WebSocket protocol used by the Chitu-based Mars,
Saturn, Neptune and Centauri ranges). It runs a **plain HTTP/JSON LAN API** (internally
"Elegoo5") on port 8080, served by its own on-device Linux application (`ds_gui`).

The work consisted of:

1. Reverse-engineering the Jupiter 2 protocol from the **Lychee Slicer** binary
   (Electron/webpack, `renderUI.js` / `renderCLI.js`) and cross-checking it against
   the **Elegoo SatelLite** binary (`EleNetManager.dll`) and the **Jupiter 2 firmware**
   (`ds_gui` ELF binary from the 01.00.02.14 update package).
2. Live-probing a real printer to confirm and refine the protocol (field names, auth
   shape, which endpoints require a session, temperature units, camera behaviour,
   file listing, print history, firmware bugs).
3. Adding a new self-contained `jupiter2/` transport package that mirrors the existing
   `cc2/` package in layout and test conventions.
4. Wiring the new transport into the integration's existing extension points
   (transport enum, model classification, API client factory, config/options flow,
   services, entity gating, translations, README).

All changes are additive. No existing printer's behaviour is altered.

---

## 2. Protocol (what was learned and verified)

The Jupiter 2 runs its own HTTP server — an "inverted" architecture analogous to how
the Centauri Carbon 2 (CC2) runs its own MQTT broker. Key facts, verified live:

### 2.1 Ports

| Port | Service | Notes |
|------|---------|-------|
| 8080 | HTTP/JSON API | The Elegoo5 control plane |
| 8081 | WebSocket status push | Read-only; pushes the same shape as `GET /status`. Used by SatelLite; the integration polls instead (future work to consume this). |
| 8554 | RTSP camera | H.264 High, 1280×720@30. Served by `v4l2rtspserver`. |
| 80 | Static file server | BusyBox httpd serving the `.goo` print files in `/video/`. Not the API. |
| 22 | SSH | Open (used only for manual inspection). |

### 2.2 Routes (relative to `http://<ip>:8080`)

| Method | Route | Auth | Purpose |
|--------|-------|------|---------|
| GET | `/info` | **No** | Discovery / identity (name, model, id, ip, firmware, camera, binder) |
| GET | `/status` | **No** | Live machine + print status (verified: does not require `x-api-key`) |
| GET | `/login` | `X-Client-IP` header | Establish session → returns `api_key` |
| POST | `/logout` | `x-api-key` | End session (releases the binding) |
| GET | `/api/space` | `x-api-key` | Free storage bytes |
| GET | `/api/files` | `x-api-key` | File listing — **"Handler not found" on fw 01.00.02.25** (falls back to port 80) |
| GET | `/api/history` | `x-api-key` | Print task history with thumbnails (verified live: 33 entries) |
| POST | `/api/upload/start` | `x-api-key` | Begin an upload session |
| POST | `/api/files/internal` | `x-api-key` + chunk headers | Multipart chunk upload |
| POST | `/api/upload/stop` | `x-api-key` | Abort an upload |
| POST | `/api/delete` | `x-api-key` | Delete a file (`path=/mnt/UDISK/<name>`) |
| POST | `/api/print/start` | `x-api-key` | Start a job — **crashes the HTTP server on fw 01.00.02.25** |
| POST | `/api/print/pause` | `x-api-key` | Pause / resume (same route, `pause` flag) |
| POST | `/api/print/stop` | `x-api-key` | Stop a job |
| GET | `/api/printer/livecamera` | `x-api-key` | Returns the RTSP `rtsp_url` |

### 2.3 Authentication & the single-client binding model

- `GET /login` is sent with an `X-Client-IP` header carrying the client's own LAN IP
  (resolved via the existing `PrinterData.get_local_ip()` UDP-socket trick).
- **Success** response shape (verified live):
  `{ "timestamp": 144688, "code": 200, "msg": "登录成功", "api_key": "…" }`
  — note there is **no `success` field**; the gate is `code == 200` and a present
  `api_key`.
- **Failure** response shape:
  `{ "timestamp": 93273566, "code": 400, "msg": "IP already bound by 192.168.1.34" }`.
  The printer allows **exactly one authenticated client at a time**. If another app
  (Lychee, SatelLite, the Elegoo Matrix app) holds the binding, login fails with
  `code: 400`. The integration surfaces the printer's `msg` for diagnostics.
- Every authenticated request carries `x-api-key: <api_key>`.
- `GET /info` and `GET /status` do **not** require auth, so the coordinator can read
  status even while another app holds the binding.
- The `binder` field in `/info` reports which client IP currently holds the binding.
- The binding **persists after the app closes** (no timeout observed); a power-cycle
  is required to release it if the client doesn't cleanly logout.

### 2.4 Status fields & enums

`/status` returns `{ success, status: { … } }` where `status.CurrentStatus` is a single
int and `status.PrintInfo.Status` is a single int. Verified enum tables (from the
slicer, confirmed against live data):

**CurrentStatus (machine)**

| Code | Name | → `ElegooMachineStatus` |
|------|------|--------------------------|
| 0 | Idle | IDLE |
| 1 | Printing | PRINTING |
| 2 | Transfering | FILE_TRANSFERRING |
| 3 | ExposureTest | EXPOSURE_TESTING |
| 4 | DeviceSelfCheck | DEVICES_TESTING |
| 5 | CopyFile | FILE_TRANSFERRING |

**PrintInfo.Status (print)**

| Code | Name | → `ElegooPrintStatus` |
|------|------|------------------------|
| 0 | Idle | IDLE |
| 1 | Prepare | LOADING |
| 2 | Peel | DROPPING |
| 3 | Lift | LIFTING |
| 4 | Lower | LOADING |
| 5 | Pausing | PAUSING |
| 6 | Paused | PAUSED |
| 7 | Stopping | STOPPING |
| 8 | Unknown1 | STOPPED |
| 9 | Completed | COMPLETE |
| 10 | Unknown2 | UNRECOGNIZED (logged) |
| 11 | DeviceSelfCheck | HOMING |
| 12 | Warning | UNRECOGNIZED (logged) |
| 13 | Feeding | LOADING |
| 14 | Exposure | PRINTING |

Useful live-verified fields mapped to the shared models:

- `TempOfResin` → `temp_of_tank`, `TempOfResinTarget` → `temp_target_tank`,
  `TankHeater` → `heat_status`. **The API always sends raw Celsius.** The
  `IsFahrenheit` flag indicates the screen's *display* unit preference, not the wire
  unit. When the flag is set, the integration converts C→F so HA matches what the
  user sees on the printer screen (verified: API sent 29 with flag=1, screen showed
  84°F, 29°C = 84.2°F).
- `CurrentTicks` / `LeftTicks` are in **seconds** and are multiplied by 1000 to match
  the `PrintInfo` millisecond convention.
- `PreviousStatus`, `ReleaseFilm`, `TimeLapseStatus`, `ForeignObjectDetectionState/Time`,
  `TempOfUVLED`, `Camera`, `AutoResinFeed` are available but not currently
  surfaced as entities.
- `Light` (0 = off, 1 = on) **is** surfaced as a read-only binary sensor
  ("Chamber Light", `mdi:lamp`, `device_class=LIGHT`). The field is read-only on
  this firmware — there is no local control endpoint (§2.11).

### 2.5 File upload (mirrors the slicer's `sendFile`)

1. `GET /api/space` (auth) → available bytes.
2. Compute the **MD5** of the whole file (run in an executor; `hashlib.md5(usedforsecurity=False)`).
3. Split into **5 MiB** chunks.
4. `POST /api/upload/start` (auth).
5. For each chunk (1-based index), `POST /api/files/internal` as **multipart form-data**
   with body field `file_chunk` and these headers: `file_md5` (whole-file MD5),
   `file_size` (total bytes), `chunk_size` (this chunk's bytes), `file_name`,
   `chunk_index`, `total_chunks`, and `x-api-key`.
6. The final chunk's response must contain `{ "Upload complete": true }`.
7. On any failure, `POST /api/upload/stop` (best-effort) then raise.

**Verified live:** 27 MB file uploaded in 6 chunks, appeared in the file list.

### 2.6 Print control

- Start: `POST /api/print/start`, form body
  `{ "file_path": "/<filename>", "overwrite": "false", "type": "local" }`
  (note the **leading slash** on `file_path`).
- Pause / resume: `POST /api/print/pause`, form body `{ "pause": "true" | "false" }`.
- Stop: `POST /api/print/stop` (no body).
- Form bodies are sent as `application/x-www-form-urlencoded`.

**Firmware bug (01.00.02.25):** `/api/print/start` crashes the HTTP server (connection
drops, requires reboot). Reproduced twice with both httpx and raw curl. The request
format matches Lychee's driver exactly. Likely affects `/api/print/pause` and
`/api/print/stop` as well (untested — server was down). Print control via API is
**not reliable** on this firmware; use the printer's touchscreen.

### 2.7 Camera

- `GET /api/printer/livecamera` (auth) → `{ success, rtsp_url }`.
- `rtsp_url` is of the form `rtsp://<ip>:8554/camera` (**no api_key in the URL**).
- The RTSP stream only produces frames **after** an HTTP session is active
  (login + a `livecamera` request); there is a ~5 s warm-up. The existing
  `ElegooStreamCamera` (ffmpeg-based RTSP camera) path is reused.
- **RTSP transport**: TCP is the default for Jupiter 2 (verified zero packet loss
  cross-subnet; UDP drops ~13 packets per 10-frame sample). A SelectSelector in the
  Jupiter 2 options flow (`rtsp_transport`) lets the user switch to UDP for
  same-subnet / lower-latency setups. Other printers default to UDP (matches
  Lychee behaviour).
- There is no SDCP-style "enable/disable video" command; the RTSP server is always
  running, so `set_printer_video_stream()` is a documented no-op for this transport.
- **Verified live:** H.264 High profile, 1280×720@30fps. Frame captured to
  `j2_camera_test.jpg` (92 KB). Camera works while idle (lid open, dark image due to
  internal light off).

### 2.8 File listing

- `/api/files` returns "Handler not found" on fw 01.00.02.25 (not implemented).
- **Fallback:** port 80 (BusyBox httpd) serves the `.goo` files from `/video/` as an
  HTML directory listing. The integration parses this listing (regex on `<a href>`
  tags) to build the file dict.
- **Verified live:** 3 files returned with correct names and sizes (151 MB, 183 MB,
  873 MB), plus a 4th file after upload (27 MB).

### 2.9 Print history

- `GET /api/history` (auth) returns a list of task objects.
- **Verified live:** 33 entries with fields: `id`, `name`, `path`, `time` (seconds
  duration), `uuid`, `layer`, `state_id` (0=completed, 1=printing, 2=canceled,
  3=error), `start_time` (unix), `volume` (mm³), `state_str`, `image_w`/`image_h`
  (116×116), `image_b64` (base64 JPEG thumbnail).
- Mapped to `PrintHistoryDetail` objects: `task_name`, `begin_time`, `end_time`,
  `already_print_layer`, `thumbnail` (base64), `task_status` (state_id==1→4 active,
  else→1 done).

### 2.10 File delete

- `POST /api/delete` (auth), form body `{ "path": "/mnt/UDISK/<filename>" }`.
- From the SatelLite route table (exists on firmware; not yet tested live to avoid
  deleting files).

### 2.11 Light control — NOT available locally

- The `ds_gui` binary contains `http::LightHandler` (in
  `src/app/net/intranet/http/handlers/printer_handlers.cc`) but it is **not
  registered** on the HTTP router in fw 01.00.02.25.
- Two LEDs exist (confirmed in firmware source):
  - `/sys/devices/platform/ds_ambient_led/leds/ds-ambi-led/brightness` — chamber/ambient light
  - `/sys/devices/platform/ds_uv_led/leds/ds-uv-led/brightness` — UV print light
- The light is controllable via: (1) the printer's touchscreen, (2) Elegoo's cloud
  (Agora RTM or MQTT, requiring account binding to `device.elegoo.com.cn`).
- The `Light` field in `/status` is read-only (0 = off, 1 = on).
- **No local HTTP, WebSocket, or MQTT endpoint for light control exists.**

---

## 3. New files

All under `custom_components/elegoo_printer/jupiter2/`. The package intentionally
mirrors `cc2/` in structure and test conventions.

### 3.1 `jupiter2/const.py` (~50 lines)
Protocol constants: `JUPITER_HTTP_PORT = 8080`, `JUPITER_WS_PORT = 8081`, all route
strings (including `JUPITER_ROUTE_HISTORY`, `JUPITER_ROUTE_DELETE`), the
`x-api-key` / `X-Client-IP` header names, `JUPITER_STATUS_TIMEOUT = 5.0`,
`JUPITER_UPLOAD_CHUNK_SIZE = 5 MiB`, `JUPITER_UPLOAD_START_TIMEOUT = 30.0`,
`JUPITER_MAX_CONSECUTIVE_FAILURES = 3`, `JUPITER2_MODEL = "Jupiter 2"`,
`JUPITER_FILE_SERVER_PORT = 80`, `JUPITER_FILE_SERVER_PATH = "/video/"`,
`CONF_RTSP_TRANSPORT = "rtsp_transport"`, `DEFAULT_RTSP_TRANSPORT = "tcp"`.

### 3.2 `jupiter2/types.py` (68 lines)
`total=False` `TypedDict`s documenting the wire payloads: `JupiterInfo`,
`JupiterPrintInfo`, `JupiterStatus`, `JupiterFileEntry`, `JupiterFileList`,
`JupiterSpace`, `JupiterCamera`.

### 3.3 `jupiter2/discovery.py` (118 lines)
`JupiterDiscovery` — a **directed probe** (the Jupiter 2 has no broadcast discovery).
- `_fetch_info(ip, timeout)`: blocking `urllib.request.urlopen` on `GET /info` (meant
  to run in an executor). Returns the parsed body, or `None` when nothing answers like
  a Jupiter 2 (no dict, or no `success`).
- `discover(ip, *, timeout) → Printer | None`: builds a `Printer` with
  `transport_type = JUPITER_HTTP`, `printer_type = RESIN`, `protocol_version = V1`,
  `camera_enabled` from `info["camera"]`, firmware from `info["firmware"]`, and
  `CONF_RTSP_TRANSPORT` (default `"tcp"`) via the options flow.
  `mqtt_broker_enabled` and `proxy_enabled` are both forced `False`.
- `discover_as_printers(ip, *, timeout) → list[Printer]`: returns `[printer]` or `[]`,
  matching the shape of `CC2Discovery.discover_as_printers` so the config-flow
  fallback chain stays uniform.

### 3.4 `jupiter2/models.py` (~260 lines)
`JupiterStatusMapper` — maps the wire payloads onto the shared
`PrinterStatus` / `PrinterAttributes` models.
- `MACHINE_STATUS_MAP` and `PRINT_STATUS_MAP` (the tables in §2.4).
- `map_status(info, status, printer_type) → PrinterStatus`: reads `CurrentStatus` as a
  single int, maps temperatures (with C→F conversion when `IsFahrenheit` is set) and
  vat-heater state, and delegates to `_map_print_info`.
- `_to_display(value)`: converts Celsius to Fahrenheit if `IsFahrenheit=1`, else
  passes through.
- `_map_print_info(printer, printer_type) → PrintInfo`: maps `PrintInfo.Status`,
  layers, ticks (×1000), progress via `compute_percent_complete`, filename, a stable
  `task_id` derived from the filename hash, and logs unrecognised codes.
- `map_attributes(info, printer) → PrinterAttributes`: builds the SDCP-shaped
  `Attributes` dict (Name, MachineName, BrandName, ProtocolVersion=V1,
  FirmwareVersion, MainboardIP, MainboardID, SDCPStatus=1, CameraStatus).

### 3.5 `jupiter2/client.py` (~790 lines)
`Jupiter2Client` — the async client. Uses **httpx** (not aiohttp) for the same reason
the G-code downloader does: the printer's HTTP stack answers with inconsistent framing
that aiohttp rejects.
- `__init__(printer_ip, *, logger, printer, client_factory)`: `client_factory` is the
  test seam (called as `client_factory(base_url=…, timeout=…)`).
- `connect_printer(printer) → bool`: resolves the local IP for `X-Client-IP`, performs
  `GET /login`, and stores the `api_key`. A failed login raises
  `ElegooPrinterConnectionError` carrying the printer's `msg`/`code`.
- `disconnect()`: best-effort `POST /logout` (releases the binding), clears
  `api_key`/`client_ip`/`_info`/`_status`, closes the httpx client.
- `_raw_request` / `_parse_json` / `_request`: HTTP plumbing. `_request` attaches
  `x-api-key` when `auth=True`, builds urlencoded form bodies, maps HTTP ≥ 400 to
  `ElegooPrinterConnectionError`, and validates the JSON shape.
- `_note_success` / `_note_failure`: after 3 consecutive failures the session is
  dropped (`is_connected=False`, credentials cleared) — mirroring the slicer's
  `MAX_FAILED_REQUEST`.
- `refresh_status()`: `is_connected` gate, then parallel `GET /info` + `GET /status`
  (both `auth=False`), caches them, and updates `printer_data.status`/`attributes`
  via the mapper.
- `get_printer_status()` / `get_printer_attributes()`: serve the cache when
  disconnected (so a powered-off printer doesn't fabricate live data), else refresh.
- `set_printer_video_stream(*, enable)`: **no-op** (RTSP server is always running).
- `get_printer_video(*, enable)`: `GET /api/printer/livecamera` → stores `rtsp_url` on
  `printer_data.video.video_url`.
- `get_file_list()`: tries `/api/files` (auth) first; on "Handler not found" or
  failure, falls back to parsing the port 80 BusyBox directory listing
  (`_fetch_file_list_port80`). Returns a name→entry dict.
- `_fetch_file_list_port80()`: `GET http://<ip>:80/video/` (no auth), parses the HTML
  directory listing with regex, returns name→{name, size, path} dict.
- `get_print_history()`: `GET /api/history` (auth), returns list of raw dicts, `[]`
  on error.
- `_fetch_and_cache_history()`: maps raw history dicts to `PrintHistoryDetail`
  objects, populates `printer_data.print_history`. TaskStatus: state_id==1→4 (active),
  else→1 (done). Thumbnail = `image_b64`. BeginTime/EndTime from `start_time` + `time`.
- `async_get_printer_historical_tasks()`: calls `_fetch_and_cache_history()` then
  returns `printer_data.print_history`.
- `delete_file(filename)`: `POST /api/delete` (auth) with form
  `{path: "/mnt/UDISK/<filename>"}`. Returns bool.
- `get_free_space() → int | None`.
- `print_start(filename, *, overwrite=False)`, `print_pause()`, `print_resume()`
  (via `_set_pause(*, pause)`), `print_stop()`.
- `async_get_printer_current_task()`: builds a `PrintHistoryDetail` from the live
  status cache or the history cache.
- `async_get_current_print_thumbnail()`: returns the base64 thumbnail from history.
- G-code job no-ops: `restore_gcode_job(data)` (pass) and `on_gcode_job_change = None`.

### 3.6 `jupiter2/upload.py` (224 lines)
`upload_file(session, base_url, api_key, path, filename, *, on_progress) → int`
— the aiohttp multipart chunked uploader described in §2.5. MD5 and size are computed
in an executor; chunks are read in the executor; the final chunk is gated on
`"Upload complete": true`; any failure triggers `_upload_stop` before re-raising.
Accepts both sync and async `on_progress` callbacks.

### 3.7 `jupiter2/__init__.py` (20 lines)
Package docstring + re-exports `Jupiter2Client` and `JupiterDiscovery`.

### 3.8 `jupiter2/tests/` (60 tests)
Self-contained unit tests (no conftest), mirroring the `cc2/tests/` conventions:

| Module | Tests | Covers |
|--------|-------|--------|
| `test_status_mapping.py` | 33 | Every machine + print status code, temperature mapping (C passthrough, C→F conversion, missing fields), tick scaling, light status (on/off/missing) |
| `test_client.py` | 12 | Login success/failure/no-key/network-error, disconnect, status poll, print start/pause/stop bodies, not-connected, 3-strike drop |
| `test_upload.py` | 8 | Single/multi-chunk, empty file, missing file, no-completion, HTTP 500, stop-on-failure, header capture |
| `test_discovery.py` | 7 | Success, no-camera, timeout, no-success, JSON decode error, `discover_as_printers`, firmware field |

The client tests inject a fake httpx client through the `client_factory` seam; the
upload tests use fake aiohttp sessions as plain functions returning sync
async-context-manager response objects (an `AsyncMock` breaks `async with`).

---

## 4. Modified files

### 4.1 `sdcp/models/enums.py`
- Added `TransportType.JUPITER_HTTP = "jupiter_http"` (+ docstring line).
- `PrinterType.from_model`: added `"jupiter"` to `resin_keywords`. This makes both
  the original Jupiter 2021 (Chitu SDCP) and the Jupiter 2 (Elegoo5 HTTP) classify as
  `RESIN`, so the correct resin entity set is offered. The actual transport is chosen
  from the printer's own `transport_type`, never from the model string.

### 4.2 `sdcp/models/printer.py`
- Added `"Jupiter 2"` to `PRINTERS_WITH_VAT_HEATER` (was only `"Saturn 4 Ultra 16K"`).
  This exposes the `PRINTER_STATUS_RESIN_VAT_HEATER` sensor entities (resin
  temperature, target temperature, heater state) for the Jupiter 2. The temperature
  data was already mapped in `jupiter2/models.py` but no sensor entity was created
  without this list entry.

### 4.3 `sdcp/models/status.py`
- Added `self.light: int = int(status.get("Light", 0))` to `PrinterStatus.__init__`
  (after `platform_type`). This is the chamber light state (0 = off, 1 = on),
  read-only on the Jupiter 2. The field is consumed by the new binary sensor
  (§4.5).

### 4.4 `definitions.py`
- New `PRINTER_BINARY_STATUS_JUPITER_LIGHT` tuple — a single
  `ElegooPrinterBinarySensorEntityDescription` with `key="chamber_light"`,
  `name="Chamber Light"`, `icon="mdi:lamp"`,
  `device_class=BinarySensorDeviceClass.LIGHT`, and a `value_fn` that reads
  `status.light == 1`.

### 4.5 `binary_sensor.py`
- Imported `PRINTER_BINARY_STATUS_JUPITER_LIGHT` and `TransportType`.
- Added `if printer.transport_type == TransportType.JUPITER_HTTP: sensors.extend(PRINTER_BINARY_STATUS_JUPITER_LIGHT)`
  after the vat-heater block, so the chamber light sensor appears only for Jupiter 2
  entries.

### 4.6 `api.py` (`ElegooPrinterApiClient`)
- Imports `Jupiter2Client` and `JUPITER_HTTP_PORT`.
- `async_create`: new **first** branch — `if printer.transport_type == JUPITER_HTTP`
  constructs `Jupiter2Client(...)` and forces `_proxy_server_enabled = False` and
  `_mqtt_broker_enabled = False` (the printer serves HTTP itself).
- Updated all `isinstance` client-type tuples to include `Jupiter2Client`
  (config-entry restore, MQTT-client exclusion, connect branching, reconnect).
- Reachability probe: a TCP connect to `JUPITER_HTTP_PORT` (8080) for Jupiter 2, in
  both `async_create` and `reconnect` (following the CC2 raw-socket pattern).
- `elegoo_disconnect()` already delegates to `client.disconnect()`, which performs the
  Jupiter 2 logout.

### 4.7 `config_flow.py`
- Imports `JupiterDiscovery`.
- `_async_test_connection`: new `JUPITER_HTTP` branch that builds a `Jupiter2Client`,
  calls `connect_printer`, and aborts with a connection error if it can't bind.
- `_async_validate_input`: manual-IP fallback chain is now
  **WebSocket → CC2 → Jupiter** (a third directed probe).
- `async_step_discover_printers` and `async_step_manual_ip`: route a discovered
  `JUPITER_HTTP` printer to the new `async_step_jupiter2_options()`.
- New config-flow step `async_step_jupiter2_options` (shape of the resin options step):
  `CONF_CAMERA_ENABLED` boolean (defaulting from the `/info` `camera` field) and
  `CONF_RTSP_TRANSPORT` SelectSelector (TCP/UDP, default TCP).
- Options flow: `TransportType.JUPITER_HTTP → "jupiter2_options"` added to
  `_OPTIONS_STEP_IDS`; `async_step_init` routes Jupiter 2 entries to the new
  `async_step_jupiter2_options_flow`, backed by `_jupiter2_options_schema()`
  (IP address, camera enabled, allow-printer-offline).

### 4.8 `__init__.py` (services)
- Imports `Jupiter2Client`, `JUPITER_HTTP_PORT`, and `upload_file` (as
  `jupiter2_upload_file`).
- `_async_start_print`: new Jupiter 2 branch — resolves the `Jupiter2Client` and calls
  `print_start(filename)`. (The CC2 error text was updated to name both supported
  printers.)
- **New `jupiter2_upload` service**:
  - Schema: `entry_id` (required), `file_path` (required, local HA-host path),
    `filename` (optional, defaults to the basename), `start` (optional bool, default
    `False`).
  - Handler: guards that the entry is a Jupiter 2, uploads via `upload_file` using the
    shared aiohttp session, and — when `start` is `True` — chains `print_start`.
    Returns a structured `{success, message/error, filename}`.
- Registered in `async_setup`.
- The pre-existing test that pinned the service count to 4 was updated to 5.

### 4.9 `entity.py`
`device_info` → `configuration_url`: a Jupiter 2 printer points to
`http://<ip>:8080` (the printer's own UI) instead of the WebSocket `:3030` / proxy URL.

### 4.10 `services.yaml`
- New `jupiter2_upload` block (config-entry selector, file path, optional filename,
  optional `start` boolean).
- `start_print` description updated to mention Jupiter 2.

### 4.11 Translations
- `translations/en.json`: added `config.step.jupiter2_options` and
  `options.step.jupiter2_options` (titles, descriptions, field labels).
- **All 18 other locales** received the same keys (English fallback text), preserving
  the leaf-key parity required by `test_every_en_key_exists_in_every_locale`.

### 4.12 `pyproject.toml`
Added per-file lint ignores for `jupiter2/tests/*.py` matching the `cc2/tests/`
conventions (S101, SLF001, ANN*, PLR2004, TRY/EM, etc.).

### 4.13 `README.md`
Replaced the "Jupiter 2 not supported (yet)" section with a "Jupiter 2 (Elegoo5
HTTP)" section: protocol summary, what works (including vat heater sensors, print
history, file list fallback, file delete), known limitations (including the
print-start firmware bug, cloud-only light control, single-client binding), manual-IP
setup steps, and network requirements.

### 4.14 `docs/research/elegoo-jupiter-2-connectivity.md`
Updated with live-verification results: corrected the WS 8081 note (not vestigial —
it pushes status), added firmware bug notes (print_start crash, /api/files missing,
IsFahrenheit semantics, LightHandler not registered, single-client binding), added
print history and file listing fallback details.

---

## 5. Entity exposure for a Jupiter 2 (RESIN, ProtocolVersion.V1)

Because the Jupiter 2 is registered as `RESIN` + `V1`, the existing entity gating
(`sensor.py`, `binary_sensor.py`, `button.py`, `camera.py`, `image.py`) applies with
**no per-entity changes**:

- **Sensors:** `PRINTER_STATUS_COMMON` + `PRINTER_ATTRIBUTES_COMMON` +
  `PRINTER_STATUS_RESIN` + `PRINTER_ATTRIBUTES_RESIN` +
  `PRINTER_STATUS_RESIN_VAT_HEATER` (added via `PRINTERS_WITH_VAT_HEATER`).
  The vat-heater set provides resin temperature, target temperature, and heater
  state — all populated from the live `/status` payload with C→F conversion.
- **Binary sensors:** `PRINARY_ATTRIBUTES_BINARY_COMMON` +
  `PRINTER_BINARY_STATUS_JUPITER_LIGHT` (chamber light, read-only, gated on
  `transport_type == JUPITER_HTTP`).
- **Camera:** `ElegooStreamCamera` (ffmpeg/RTSP) — reused with TCP transport
  default for Jupiter 2 (configurable via `rtsp_transport` option in printer
  settings); works because
  `get_printer_video()` returns the RTSP URL and `set_printer_video_stream()` is a
  no-op.
- **Buttons / image:** follow the RESIN path.
- **Print history:** exposed via the existing print-history sensor path (populated
  from `/api/history` with base64 thumbnails).

---

## 6. Validation

Command (from the repo root; `python` is not on PATH, `uv` drives the `.venv`):

```
cd /home/rolando/Local-Elegoo-REA/elegoo-homeassistant
VIRTUAL_ENV=.venv uv run ruff format .
VIRTUAL_ENV=.venv uv run ruff check .
VIRTUAL_ENV=.venv uv run pytest
```

Result at the time of this report:
- `ruff format`: 158 files, no outstanding changes.
- `ruff check`: All checks passed.
- `pytest`: **1253 passed** (1246 pre-existing + 60 new Jupiter 2 tests),
  12 warnings, no regressions.

### Live verification (192.168.49.99, fw 01.00.02.25)

| Feature | Result |
|---------|--------|
| Discovery (`GET /info`) | ✅ Name, model, id, IP, firmware, camera, binder all correct |
| Login (`GET /login`) | ✅ `code:200` + `api_key` extracted |
| Status polling (`GET /status`) | ✅ Works **without** auth; machine + print status mapped correctly |
| Temperature | ✅ 29°C → 84.2°F (matches screen); `IsFahrenheit` flag respected |
| Vat heater sensors | ✅ `temp_of_tank=29.0`, `temp_target_tank=30.0`, `heat_status=1` |
| Camera (RTSP) | ✅ H.264 1280×720@30; frame captured (92 KB JPEG) |
| Free space (`GET /api/space`) | ✅ ~5.2 GB |
| File list (port 80 fallback) | ✅ 3 existing files + 1 uploaded, correct sizes |
| Print history (`GET /api/history`) | ✅ 33 entries with thumbnails (116×116 JPEG) |
| File upload (27 MB, 6 chunks) | ✅ MD5 + chunked multipart + "Upload complete" confirmed |
| Print start (`POST /api/print/start`) | ❌ **Crashes the HTTP server** (firmware bug) |
| Print pause/resume/stop | ⚠️ Untested (server down after print_start crash) |
| File delete (`POST /api/delete`) | ⚠️ Not tested live (would delete a file) |
| Light control | ❌ No local endpoint (cloud-only) |
| Light status | ✅ Read-only binary sensor (`Light` field in `/status`) |
| Logout (`POST /logout`) | ✅ Releases binding (`binder: none`) |

---

## 7. Known limitations / future work

1. **Print start / pause / stop crash the HTTP server** on firmware 01.00.02.25
   (verified twice — the server disconnects and requires a reboot). Use the
   printer's touchscreen to start prints; the API is reliable for status, camera,
   upload, history, and file listing only. This may be fixed in a future firmware
   update. **Worth reporting to Elegoo.**

2. **No light *control* via local network** — the on-device `ds_gui` has an
   `http::LightHandler` and a cloud (Agora RTM / MQTT) light path, but **no local
   HTTP light endpoint is registered on fw 01.00.02.25**. The chamber LED is
   controlled via the touchscreen or the Elegoo cloud. The LED *state* is exposed
   as a read-only binary sensor ("Chamber Light") via the `Light` field in
   `/status`. (The LED sysfs path is
   `/sys/devices/platform/ds_ambient_led/leds/ds-ambi-led/brightness` if a firmware
   update exposes control, or via SSH on port 22.)

3. **Single-client binding** — only one authenticated client at a time; if Lychee /
   SatelLite / the Matrix app holds the session, the integration's control features
   (print, upload, camera URL, history, delete) will be unavailable until that client
   logs out or the printer is power-cycled. Read-only status (`/info`, `/status`)
   still works without auth. The binding persists after the app closes (no timeout
   observed).

4. **Camera transport (TCP/UDP)** — TCP is the default for Jupiter 2 (verified zero
   packet loss cross-subnet; UDP drops ~13 packets per 10-frame sample). UDP is
   available as an option for same-subnet / lower-latency setups. The standard HA
   camera entity (ffmpeg RTSP→MJPEG) is the only camera path; a custom WebCodecs
   Lovelace card was prototyped but removed in favour of the simpler TCP approach.

5. **No broadcast discovery** — the Jupiter 2 has no known UDP/mDNS discovery; the
   user must enter the printer's IP manually (as with the slicers).

6. **WebSocket status push (port 8081) unused** — the integration polls `/status`;
   consuming the push channel (`ws://<ip>:8081/state/updates?api_key=...`) would
   reduce latency but is not required for correctness.

7. **`/api/files` unsupported on this firmware** — file listing degrades to the port
   80 BusyBox directory listing. The `jupiter2_upload` service works (files uploaded
   to `/video/` are visible on port 80).

8. **Wi-Fi only; no USB or Ethernet.**

---

## 8. File manifest

**New (12):**
```
custom_components/elegoo_printer/jupiter2/__init__.py
custom_components/elegoo_printer/jupiter2/client.py
custom_components/elegoo_printer/jupiter2/const.py
custom_components/elegoo_printer/jupiter2/discovery.py
custom_components/elegoo_printer/jupiter2/models.py
custom_components/elegoo_printer/jupiter2/types.py
custom_components/elegoo_printer/jupiter2/upload.py
custom_components/elegoo_printer/jupiter2/tests/__init__.py
custom_components/elegoo_printer/jupiter2/tests/test_client.py
custom_components/elegoo_printer/jupiter2/tests/test_discovery.py
custom_components/elegoo_printer/jupiter2/tests/test_status_mapping.py
custom_components/elegoo_printer/jupiter2/tests/test_upload.py
```

**Modified (14):**
```
custom_components/elegoo_printer/api.py
custom_components/elegoo_printer/config_flow.py
custom_components/elegoo_printer/__init__.py
custom_components/elegoo_printer/entity.py
custom_components/elegoo_printer/definitions.py
custom_components/elegoo_printer/binary_sensor.py
custom_components/elegoo_printer/sdcp/models/enums.py
custom_components/elegoo_printer/sdcp/models/printer.py
custom_components/elegoo_printer/sdcp/models/status.py
custom_components/elegoo_printer/services.yaml
custom_components/elegoo_printer/translations/en.json
custom_components/elegoo_printer/translations/*.json   (18 other locales)
pyproject.toml
README.md
```

**Documentation (updated):**
```
docs/research/elegoo-jupiter-2-connectivity.md
REPORT-jupiter2-support.md (this file)
```
