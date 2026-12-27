# Jupiter 2 Support — Modification Report

**Updated 26 December 2026** · [Elegoo Printer integration](../../custom_components/elegoo_printer/)

## 1. Summary

The Elegoo Jupiter 2 is a resin MSLA printer that uses the Elegoo5 HTTP/JSON
API on port 8080. The integration supports manual setup, status polling,
resin and heater readings, live video, chamber snapshots and file upload over the LAN.
The printer accepts one authenticated client at a time. While another app
holds that session, Home Assistant can connect for unauthenticated status
readings. Uploads and other authenticated operations require the binding.

**Firmware 01.00.02.25** crashed its HTTP server twice during tests of
`POST /api/print/start`. Leave **Start print after upload** unchecked and start
the job on the printer's touchscreen. Pause, resume and stop remain unverified
on this firmware.

### Changes since the previous report

| Area | Current behavior | What to do |
| --- | --- | --- |
| Upload card | The integration registers a versioned Lovelace module. The card accepts a file from the computer running the dashboard. | Add a Manual card using the Jupiter 2 config entry ID. Existing card YAML still works. |
| File handling | Home Assistant reads temporary parts as one print file and removes them when the service finishes. Host paths require admin or internal automation context and a resolved path in an allowed directory. | Allow temporary space for browser uploads. Add the print directory to `allowlist_external_dirs` for existing `file_path` automations. Their source files are preserved. |
| Print times | Current, Remaining and Total Print Time keep their entity IDs and now show text such as `1 hr 40 mins`. | **Update numeric automations** to read the `minutes`, `seconds` or `milliseconds` attribute. |
| Chamber Light | The same read-only sensor now displays **On** or **Off**. | Existing on/off triggers still work. |
| Remaining Memory | Numeric storage readings use GB at 1 GB or above and MB below that threshold. | Existing sensors follow the automatic selection unless a display unit was explicitly chosen in Home Assistant. |
| Chamber Snapshot | Opening the image entity captures a still. The refresh icon and reopening the dialog each request a new frame. | Enable **Chamber Camera** and **Chamber Snapshot**. Open the snapshot on the device page. |
| Temperatures | The integration supplies Celsius readings. Home Assistant converts them for display. | Choose the display unit in Home Assistant. |
| Controls | Jupiter 2 has dedicated Pause, Resume and Stop buttons with state-dependent availability. | Use the touchscreen on the tested firmware. |

[Set up the card](#41-add-the-card) · [Troubleshoot loading](#42-troubleshooting-card-loading) · [Update time automations](#51-print-times) · [Check test results](#6-validation)

## 2. Protocol and evidence

The protocol investigation used Lychee Slicer 8.0.7's `WifiElegoo5Printer`
driver (`renderUI.js` and `renderCLI.js`), the SatelLite route table
(`EleNetManager.dll`) and `ds_gui` from the 01.00.02.14 firmware package.
The live observations below came from a Jupiter 2 running **01.00.02.25**.
The [connectivity research](../research/elegoo-jupiter-2-connectivity.md)
records the earlier investigation. This report describes the current implementation.

### 2.1 Ports

| Port | Service | Integration use |
| --- | --- | --- |
| 8080 | Elegoo5 HTTP/JSON | Discovery, login, polling, upload, history and control requests |
| 8081 | WebSocket | Live status frames were observed. The integration currently polls HTTP. |
| 8554 | RTSP | H.264 High profile, 1280 × 720 at 30 fps on the test printer |
| 80 | BusyBox HTTP server | Fallback directory listing under `/video/` |
| 22 | SSH | Observed during inspection. Home Assistant does not use it. |

### 2.2 Routes on `http://<printer-ip>:8080`

| Method | Route | Authentication | Purpose |
| --- | --- | --- | --- |
| GET | `/info` | None | Identity, firmware, camera capability and current session owner |
| GET | `/status` | None | Machine and print status |
| GET | `/login` | `X-Client-IP` | Obtain an API key |
| POST | `/logout` | `x-api-key` | Release the session |
| GET | `/api/space` | `x-api-key` | Free storage in bytes |
| GET | `/api/files` | `x-api-key` | File list. Returned “Handler not found” on the test printer. |
| GET | `/api/history` | `x-api-key` | Print history and embedded thumbnails |
| POST | `/api/upload/start` | `x-api-key` | Start a file transfer |
| POST | `/api/files/internal` | `x-api-key` and chunk headers | Send a numbered chunk |
| POST | `/api/upload/stop` | `x-api-key` | Abort a transfer |
| POST | `/api/delete` | `x-api-key` | Delete a printer file. Untested on hardware. |
| POST | `/api/print/start` | `x-api-key` | Start a stored job. Crashed the HTTP server on 01.00.02.25. |
| POST | `/api/print/pause` | `x-api-key` | Pause or resume |
| POST | `/api/print/stop` | `x-api-key` | Stop the job |
| GET | `/api/printer/livecamera` | `x-api-key` | Request `rtsp_url` |

### 2.3 Authentication and single-client binding

`PrinterData.get_local_ip()` supplies the address for the `X-Client-IP` login
header. A successful login has `code: 200` and a nonempty `api_key`. Login uses
`code` and `msg` where other routes commonly use `success` and `message`.
Subsequent authenticated requests carry the key in the `x-api-key` header.

The printer reports the current client IP in `/info` under `binder`. When
another client owns the session, login can return `code: 400` with
`IP already bound by <ip>`. The integration logs that status polling remains
available. For authenticated features, disconnect the other client and retry. During
testing, closing the app sometimes left the binding in place. If it persists,
power-cycle the printer when idle. A successful `POST /logout` released it.

The printer answers `/info` and `/status` without a key. If login is refused,
setup verifies both endpoints and keeps HTTP connected for the coordinator.
Status polling skips authenticated storage queries when no key is available
and does not repeatedly attempt login. Authenticated operations, including
uploads, retry login on demand and report refusal without interrupting status.
Three consecutive status failures still mark the printer disconnected.
Disconnecting without a key closes the HTTP client without sending logout.
Logout is best-effort during unload or reload. An unreachable printer, a timeout,
an HTTP error or an invalid logout response cannot prevent session cleanup.
Disconnect always clears authentication and cached status and closes the HTTP
client in `finally`; cancellation still propagates after that cleanup.

### 2.4 Status fields and mappings

`GET /status` returns a `status` object. Both `CurrentStatus` and
`PrintInfo.Status` are integers. The following tables describe the mappings in
[`JupiterStatusMapper`](../../custom_components/elegoo_printer/jupiter2/models.py).
Unit tests exercise the codes, including states that were never observed live.

**CurrentStatus (machine)**

| Code | Name | → `ElegooMachineStatus` |
|------|------|--------------------------|
| 0 | Idle | IDLE |
| 1 | Printing | PRINTING |
| 2 | Transferring | FILE_TRANSFERRING |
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
| 10 | Unknown2 | UNRECOGNIZED (logged and accepted by the resin sensor) |
| 11 | DeviceSelfCheck | HOMING |
| 12 | Warning | UNRECOGNIZED (logged and accepted by the resin sensor) |
| 13 | Feeding | LOADING |
| 14 | Exposure | PRINTING |

Lowering keeps the `LOADING` label and preserves layer-based print progress.
Only the raw Lower state receives this treatment. Idle, Prepare, Feeding and
Completed do not expose progress from stale layer counts. Missing or invalid
layer totals leave progress unavailable, and valid percentages stay within 0–100%.

| Printer field | Mapping and interpretation |
| --- | --- |
| `TempOfResin`, `TempOfResinTarget` | Vat temperature and target in °C |
| `TempOfUVLED` | UV LED temperature in °C |
| `TankHeater` | Heater state. A value of `1` indicates heating. |
| `Light` | Read-only chamber lamp state. `1` means on, `0` means off. A missing value defaults to off. |
| `ReleaseFilm`, `FEPcount` from `/info` | Release film counter and the value mapped to the shared Release Film Max field |
| `PrintInfo.CurrentTicks`, `PrintInfo.LeftTicks` | Elapsed and remaining seconds. The mapper multiplies each by 1,000 for the shared millisecond model and adds them when both are available. |
| `PrintInfo.CurrentLayer`, `PrintInfo.TotalLayer` | Current and total layers. Remaining layers are clamped at zero. |
| `PrintInfo.Filename` | Job name and the source of a synthetic task ID for matching successive polls |

`IsFahrenheit` describes the printer screen's unit.
The live API returned `29` while the printer showed 84 °F. The mapper preserves
29 °C even with `IsFahrenheit=1`. Home Assistant can display that value as
84.2 °F. Converting it in the mapper would cause a second conversion.

The status payload also includes fields such as `PreviousStatus`,
`TimeLapseStatus`, `ForeignObjectDetectionState`, `ForeignObjectDetectionTime`
and `AutoResinFeed`. These have no dedicated entities in this integration.

### 2.5 File upload

The user selects **one file**. The two transfers use different request sizes.

| Transfer | Request size | Reason |
| --- | --- | --- |
| Browser → Home Assistant | Up to **50 MiB** per part | Leaves room below the 100 MiB request limit configured by the project's pinned Home Assistant file upload component. A file up to 50 MiB needs one request. |
| Home Assistant → Jupiter 2 | Up to **5 MiB** per chunk | Matches the existing uploader and Lychee's `sendFile` behavior. A full browser part supplies ten printer chunks. |

The 50 MiB size is a card implementation choice. Each 5 MiB printer chunk
holds up to 5,242,880 bytes. Testing did not establish whether the printer
accepts an entire large file in one request.

1. The card sends each slice in order as the `file` field of an authenticated
   multipart `POST /api/file_upload` to Home Assistant. It collects the returned
   file IDs and sends them to `elegoo_printer.jupiter2_upload` in one service call.
2. The service checks that the entry is loaded and uses `Jupiter2Client`. It
   serializes uploads and optional print starts with a lock on that client.
3. The uploader reads the parts in order, computes the whole-file MD5 required
   by the printer and checks the total against the browser's byte count. It
   rejects an empty file or size mismatch before starting the printer transfer.
   It reads across part boundaries without creating a second full copy.
4. `POST /api/upload/start` opens the printer's transfer session. Each subsequent
   `POST /api/files/internal` contains a multipart `file_chunk` and the headers
   `file_md5`, `file_size`, `chunk_size`, `file_name`, `chunk_index`,
   `total_chunks` and `x-api-key`. Numbering starts at 1. The last chunk may be
   shorter than 5 MiB.
5. The printer must confirm `"Upload complete": true` on the last chunk.
   A failure or cancellation during the start request or transfer triggers a
   best-effort `POST /api/upload/stop`, including when the start reply is lost.
   A network error during abort preserves the original upload error. The
   optional print command runs only after the printer confirms the upload.

`GET /api/space` supplies free space in bytes during status refresh. The Jupiter
mapper multiplies this value by eight for the shared `RemainingMemory` model
and sensor, whose native unit is bits. This preserves the reported capacity
when Home Assistant converts it to MB or GB. Remaining Memory suggests GB at
1,000,000,000 bytes or above and MB below that threshold, updating the saved
suggestion when the threshold is crossed. Explicit user unit selections take
priority. This display behavior applies to the shared sensor on all printer
models, and values remain numeric. The uploader does not perform a separate
free-space check before sending a file. Section 4.4 covers temporary storage
and cleanup.

### 2.6 Print control

The client submits form data as `application/x-www-form-urlencoded`. Start
uses `file_path=/<filename>`, `overwrite=false` and `type=local`. The leading
slash refers to printer storage. Pause and resume share one route with
`pause=true` or `pause=false`. Stop has no request body.

On firmware 01.00.02.25, two start attempts using HTTPX and curl dropped the
connection and left the HTTP server unresponsive until reboot. Pause, resume
and stop have tests for the outgoing requests. Their behavior on the physical
printer remains unknown.

### 2.7 Camera

After login, `GET /api/printer/livecamera` returns the RTSP URL. The client
caches it and can fall back to `rtsp://<printer-ip>:8554/camera`. The URL has no API
key. Live tests needed an active session and a camera request before frames
arrived, with about five seconds of warm-up. Knowing the fallback URL alone
does not guarantee a picture.

The standard `ElegooStreamCamera` entity uses FFmpeg to convert RTSP to MJPEG.
The Jupiter 2 setup form defaults to TCP. In a cross-subnet sample, TCP showed
no packet loss while UDP lost about 13 packets per ten frames. UDP remains
available for same-subnet setups. The earlier custom camera card and WebSocket
video bridge were removed.

**Chamber Snapshot** is a separate image entity. Opening its dialog or pressing
the refresh icon calls `homeassistant.update_entity` on that image. Automations
can use the same action. The integration looks up this printer's Chamber Camera
by unique ID so renaming the camera still works. Home Assistant requests one
frame through FFmpeg and serves it through its authenticated image proxy.

Jupiter 2 stills use FFmpeg's `-qmin 1 -q:v 1` JPEG settings to preserve
more of the original frame at the cost of larger transfers. The separate
live MJPEG stream keeps its existing settings. The test printer supplied
1280 × 720 pixels. Zoom cannot reveal detail missing from that source.

Press **1:1** to match each image pixel to one physical display pixel. The
button appears when that scale is above the fitted size and within 4× zoom.
Press it again to fit the picture. Use **+** and **−** for steps of 0.5×
between 1× and 4×. The mouse wheel and pinch gestures zoom around the pointer
or fingers. Drag to inspect a different part of the image and press
the percentage to fit the entire picture again. Zooming and panning happen
in the browser without requesting a frame. Refresh keeps the current view
for comparison. Reopening the dialog starts at 100%.

Until the first capture, the image state is `unknown`. A successful capture
sets the state to its timestamp. The integration keeps one frame in memory
and writes no image files. Status polling and thumbnail reads leave the camera
idle. If a refresh fails, the open dialog labels the previous picture as stale
and offers another try. The image entity clears its cached frame and timestamp.

### 2.8 File listing

`GET /api/files` returned “Handler not found” on firmware 01.00.02.25.
If that endpoint fails or yields no usable entries, `get_file_list()` reads
the BusyBox directory at `http://<printer-ip>/video/` on port 80. It parses
the filenames and reported sizes into a dictionary keyed by name. The live
listing showed three files of about 151, 183 and 873 MB, plus a fourth file
after the 27 MB test upload.

### 2.9 Print history

`GET /api/history` returned 33 tasks on the test printer. Records contained
`id`, `uuid`, `name`, `path`, `start_time` (Unix time), `time` (seconds), `layer`,
`volume` (mm³), `state_id`, `state_str` and a 116 × 116 thumbnail in `image_b64`
with `image_w` and `image_h`. A live running-job response confirmed that the
decoded payload is **26,912 bytes of little-endian RGB565 pixels**, not a JPEG.
The earlier JPEG classification was incorrect and caused the broken image link.
The client converts these pixels to PNG in an executor and caches conversions.
Already encoded JPEG/PNG thumbnails retain their actual MIME type. Invalid
base64, inconsistent dimensions and unreadable images remain absent.

The history cache uses the UUID or record ID and computes the end time from
start plus duration when available. The printer distinguishes completed (0),
printing (1), cancelled (2) and error (3). The current `PrintHistoryDetail`
mapping groups them into active (4) for printing and done (1) for the rest.
Live status supplies a filename-based task ID that can differ from a history
UUID. The current-task lookup matches the filename and active or finished
state before creating a synthetic record. Among repeated filenames it uses
the newest start timestamp. The matched history record retains its UUID,
timestamps, thumbnail and slice details. An active print with only completed
history of the same name gets a synthetic fallback until matching history
arrives.

### 2.10 Printer file deletion

The client implements `POST /api/delete` with the form field
`path=/mnt/UDISK/<filename>` based on the SatelLite route table. No live
deletion was attempted. Removing Home Assistant's temporary upload files
never calls this route.

### 2.11 Chamber light

The firmware analysis found `http::LightHandler` in `ds_gui` and separate
device paths for the chamber and UV LEDs.

| LED | Firmware path |
| --- | --- |
| Chamber | `/sys/devices/platform/ds_ambient_led/leds/ds-ambi-led/brightness` |
| UV exposure | `/sys/devices/platform/ds_uv_led/leds/ds-uv-led/brightness` |

No local light-control route was found on the tested firmware. The printer's
touchscreen and Elegoo cloud app can control the chamber light. Home Assistant
reads the `Light` field from `/status` and exposes a read-only binary sensor.

## 3. Implementation

### 3.1 Printer setup and connection

1. In Home Assistant, open **Settings → Devices & services → Add integration →
   Elegoo Printer**, choose manual IP entry and enter the printer's LAN address.
   The Jupiter 2 has no known broadcast discovery mechanism. After the SDCP
   and CC2 probes and a direct WebSocket check, the manual flow tries
   `GET /info` on port 8080.
2. `JupiterDiscovery` validates the response and reads the printer ID, name,
   firmware and camera capability. It sets `PrinterType.RESIN`,
   `TransportType.JUPITER_HTTP` and `ProtocolVersion.V1`. V1 selects the
   appropriate shared entity sets. The HTTP client handles status and
   commands, with the embedded MQTT broker and proxy disabled. Model names
   containing “Jupiter” select the resin classification. Only the HTTP
   transport selects the Jupiter 2 features.
3. Choose whether to enable the camera and select TCP or UDP. Setup attempts
   login and logs out after a successful authenticated connection test. If
   login is refused, verified unauthenticated status access allows setup.
4. The options flow also exposes the IP address and **Printer is often switched
   off**. With offline setup enabled, entities can remain unavailable until
   the printer is reachable again.

### 3.2 Client and shared data model

- [`api.py`](../../custom_components/elegoo_printer/api.py) constructs
  `Jupiter2Client` for the HTTP transport and checks port 8080 during
  connection and reconnection. The device configuration link points to
  `http://<printer-ip>:8080`.
- [`client.py`](../../custom_components/elegoo_printer/jupiter2/client.py)
  uses HTTPX for printer requests because the printer sometimes returns
  inconsistent HTTP framing. It fetches `/info` and `/status` concurrently
  and reads storage space separately. Three consecutive status failures clear
  the session key, client IP and cached raw responses. A successful refresh
  resets the counter.
- [`models.py`](../../custom_components/elegoo_printer/jupiter2/models.py)
  maps responses into `PrinterStatus`, `PrintInfo` and `PrinterAttributes`.
  The camera capacity fields are compatibility defaults of one allowed
  stream and zero connected streams. They do not measure live viewer counts.
- [`upload.py`](../../custom_components/elegoo_printer/jupiter2/upload.py)
  uses Home Assistant's shared aiohttp session. `_inspect_upload` computes the
  digest, total byte count and part lengths. `_read_chunk_blocking` reads the
  required byte range across one or more parts. Both run in an executor.
  The uploader supports synchronous or asynchronous progress callbacks.
  The configured connection and read timeouts for upload requests are 10 and
  30 seconds respectively.
- [`config_flow.py`](../../custom_components/elegoo_printer/config_flow.py)
  stores the selected RTSP transport at setup and saves changes in entry
  options. Live video reads options first, then entry data, and falls back to
  UDP if absent. The existing options update listener reloads the camera so
  the saved selection reaches FFmpeg. For Jupiter 2 stills, FFmpeg receives
  the transport before the RTSP input.
  The selection comes from the entry options, then data, then the TCP default.

### 3.3 Frontend resource registration

The original registration check examined the `ElegooPrinterApiClient`
wrapper. The actual transport is its `client` property. Entry setup now checks
`isinstance(client.client, Jupiter2Client)` and awaits card setup.
[`manifest.json`](../../custom_components/elegoo_printer/manifest.json)
declares `frontend`, `http` and `lovelace` alongside `ffmpeg` and `file_upload`.

Despite its historical name,
[`ws_bridge.py`](../../custom_components/elegoo_printer/jupiter2/ws_bridge.py)
serves the static JavaScript and manages its Lovelace resource. It registers
`/elegoo` without static cache headers and tolerates an existing route on reload.
In storage mode it waits for Lovelace resources to load, then creates or updates
the module by matching its path without the version query. The current URL is
`/elegoo/jupiter2-upload-card.js?v=1.1.0`. The version in this URL identifies
the card JavaScript and is independent of the integration release number.

The snapshot dialog uses `custom_ui_more_info` on the image entity. The
integration registers `/elegoo/jupiter2-snapshot.js?v=1.2.0` with the frontend
so it can load on device pages and with YAML dashboards. Restart Home Assistant
after installing the update and reload the browser tab. No card YAML is needed
for snapshots.

Both resources survive integration reloads. Deleting a Jupiter 2 entry removes
the shared resources only when no other enabled Jupiter 2 entry remains.
Home Assistant can retain the static route until restart. Resource registration
errors are logged and do not prevent the printer from being set up.
The card shows transfer results inline. The upload flow no longer logs every
successful transfer or repeats card errors in the browser console.

## 4. Dashboard and upload service

### 4.1 Add the card

1. Install the updated integration, restart Home Assistant and open a fresh
   dashboard tab.
2. Open **Settings → Devices & services → Elegoo Printer**. In the Jupiter 2
   **configuration entry** menu (⋮), select **Copy entry ID**. The card needs
   the Home Assistant config entry ID. The printer IP, device ID, entity ID and
   `/info` ID are different identifiers.
3. Edit the dashboard, add a **Manual** card and replace the placeholder below.
   The integration installs the resource in storage mode. You decide where the
   card appears.

```yaml
type: custom:jupiter2-upload-card
entry_id: "YOUR_JUPITER_2_ENTRY_ID"
printer_name: "Workshop Jupiter 2"  # Optional display name
```

Choose a local `.goo` or `.ctb` file, optionally change its name on the
printer, and select **Upload**. A matching name can replace an existing
printer file. Leave **Start print after upload** off on firmware 01.00.02.25.

The [card](../../custom_components/elegoo_printer/jupiter2/static/jupiter2-upload-card.js)
keeps the file selection through ordinary Home Assistant state updates.
It blocks empty files and duplicate submissions, shows the current part
while sending to Home Assistant, then indicates the printer transfer.
Success clears the selection. A failed upload keeps the file available to
retry. **Clear** resets the file, name and start option.

### 4.2 Troubleshooting card loading

`Custom element doesn't exist: jupiter2-upload-card` means the dashboard
has not registered the custom element. Opening the JavaScript URL only checks
that the file is served. The dashboard must also load the file as a module.

- In storage mode, check **Settings → Dashboards → Resources** for the module
  URL in section 3.3. Check the version before adding another entry.
- If the resource already exists, hard-refresh the dashboard or open a new
  tab. A fresh tab resolved the missing-element error in the live dashboard
  check. Changing `entry_id` cannot register a missing JavaScript element.
- For YAML-managed resources, add the module to the existing `lovelace.resources`
  list yourself. The integration leaves this list under user control.

```yaml
lovelace:
  resources:
    - url: /elegoo/jupiter2-upload-card.js?v=1.1.0
      type: module
```

### 4.3 `elegoo_printer.jupiter2_upload`

The service accepts **exactly one** source. The file selector in Developer
Tools uses Home Assistant's standard upload mechanism. Use the card for large
files because it handles multiple requests automatically.

| Field | Meaning |
| --- | --- |
| `entry_id` | Required. Selects a loaded Jupiter 2 config entry. |
| `file` | A temporary Home Assistant upload ID or an ordered, nonempty list of distinct IDs. The card supplies these automatically. |
| `file_path` | An absolute path to an existing regular file in a directory allowed by Home Assistant. User callers must be administrators. Internal automations may also use this field. |
| `file_size` | Optional positive byte count supplied by the card to detect an incomplete transfer. |
| `filename` | Optional name on the printer. Defaults to the original basename. Paths and control characters are rejected. |
| `start` | Optional Boolean, default `false`. Requests print start after upload confirmation. |

Host-path uploads check the caller before accessing the filesystem. They resolve
symlinks and check the result with Home Assistant's `is_allowed_path` before
opening the file. Renaming the printer destination does not change these checks.
Relative paths, directories, missing files and paths outside the allowed
directories are rejected.

An existing automation can continue to read a file on the Home Assistant host
after its print directory is allowed. Add this to the existing
`homeassistant:` configuration and restart Home Assistant.

```yaml
homeassistant:
  allowlist_external_dirs:
    - "/config/prints"
```

Allow only the directory containing print files. The frontend upload-ID path
requires no directory configuration and remains available to ordinary users.

```yaml
action: elegoo_printer.jupiter2_upload
data:
  entry_id: "YOUR_JUPITER_2_ENTRY_ID"
  file_path: "/config/prints/model.goo"
  start: false
```

The card requests a service response over Home Assistant's WebSocket and
checks `response.success`. It displays the returned `message` or `error`.
If the printer accepts the file but fails to start, the card reports both
outcomes with the filename. Check printer storage before retrying the upload.
The separate `elegoo_printer.start_print` action takes an entry ID and a
stored filename. Jupiter 2 ignores the CC2 tray and bed-leveling settings.

### 4.4 Temporary storage and cleanup

Home Assistant needs room for the whole selected file while the transfer
runs. It holds the parts in temporary storage and sends them as a single
logical file. It never writes the selected file to `/config/www`.

| Situation | Cleanup behavior |
| --- | --- |
| Service receives the IDs | The handler uses `process_uploaded_file` for each part and closes the contexts in a `finally` block. Success, rejection, a failed start and cancellation all release temporary files. |
| One ID is missing | The service collects and releases the remaining valid parts and refuses the incomplete transfer. |
| A browser upload fails or Home Assistant rejects the service call before dispatch | The card attempts to delete every acknowledged part using `DELETE /api/file_upload`. |
| The WebSocket disconnects after submission | The service may still be reading the files. The browser leaves cleanup to the service. |
| The browser closes before submission or cleanup cannot reach Home Assistant | Unclaimed parts can remain until Home Assistant shuts down or restarts. |
| The caller supplies `file_path` | After checking permissions and the resolved directory, the service reads the original in place and never deletes it. |

## 5. Home Assistant entities and automation migration

### 5.1 Print times

The integration selects `PRINTER_STATUS_JUPITER` when the transport is
`JUPITER_HTTP`. It retains the entity keys, names and icons for the three
duration sensors. Other printers retain numeric duration states. Begin Time
and End Time remain timestamps.

| Entity | Integration key | Value source |
| --- | --- | --- |
| Current Print Time | `current_ticks` | `PrintInfo.CurrentTicks` |
| Remaining Print Time | `ticks_remaining` | `PrintInfo.LeftTicks` |
| Total Print Time | `total_ticks` | Elapsed plus remaining, when both are known |

The display uses whole hours, minutes and seconds, omits zero components and
keeps hours above 24. Missing or negative durations display as unknown and have
no numeric duration attributes. A reported zero displays as `0 secs`.

| Duration | Displayed state | `minutes` | `seconds` | `milliseconds` |
| --- | --- | ---: | ---: | ---: |
| 40 minutes | `40 mins` | 40 | 2,400 | 2,400,000 |
| 100 minutes | `1 hr 40 mins` | 100 | 6,000 | 6,000,000 |
| 1 hour, 1 minute and 1 second | `1 hr 1 min 1 sec` | ≈61.0167 | 3,661 | 3,661,000 |
| 25 hours | `25 hrs` | 1,500 | 90,000 | 90,000,000 |

**These three sensors now have text states.** The former numeric
duration device class, state class and unit have been removed. Each numeric
attribute represents the **entire duration** in that unit. For a threshold
previously expressed in minutes, keep the same entity ID and threshold and
add `attribute: minutes`. Replace the example entity ID with your existing ID.

```yaml
triggers:
  - trigger: numeric_state
    entity_id: sensor.jupiter_2_remaining_print_time
    attribute: minutes
    below: 10
```

Templates can read `state_attr('sensor.jupiter_2_remaining_print_time', 'seconds')`.
Check for a missing value before doing arithmetic. Graphs and statistics that
require a numeric sensor state can no longer use these text states directly.

### 5.2 Status, controls and camera

| Entity or capability | Behavior |
| --- | --- |
| Status and progress | Machine and print state, filename, current and total layers, remaining layers, percentage complete and shared diagnostics |
| Resin and heater | Vat Temp, Target Vat Temp, Vat Heating, UV LED Temp and release film readings |
| Chamber Light | Read-only `chamber_light` binary sensor with the `mdi:lamp` icon. Removing `BinarySensorDeviceClass.LIGHT` changes “Light detected” and “No light” to **On** and **Off** while preserving the entity ID and Boolean state. |
| Pause Print | Available when machine status is printing |
| Resume Print | Available when print status is paused |
| Stop Print | Available when machine status is printing or print status is paused |
| Camera | Standard resin camera entity using FFmpeg. Setup chooses the initial enabled state. |
| Chamber Snapshot | Jupiter 2 image entity with the same initial enabled setting as the camera. Open it, refresh or reopen to capture one frame. |
| History and thumbnails | Cover Image shows the slicer's model preview, using the current print's history details or the latest history entry while idle. It publishes an image link only after a thumbnail is loaded. New jobs clear the previous model's image and refresh when their history details arrive. The image platform registers it for Jupiter HTTP independently of its V1 protocol designation. Raw RGB565 thumbnails are converted to PNG data URLs that the shared API decodes locally. There is no separate Jupiter 2 print-history sensor. |
| Printer files | Listing and deletion exist as client methods. The CC2 file selector and cleanup service do not apply to this printer. |

The dedicated Jupiter 2 button set excludes FDM controls. Upload and start are
service actions. Button availability only indicates that the printer reported a
matching state. It does not verify firmware support for the command.

## 6. Validation

### 6.1 Physical Jupiter 2, firmware 01.00.02.25

These are the recorded hardware results from 25 December 2026. The later
browser upload and sensor changes were checked separately.

| Check | Observed result |
| --- | --- |
| Discovery and session | `/info` returned identity, firmware, camera and binding data. Login returned a key and logout released the binding. |
| Polling | `/status` responded without an API key. Machine and print state mapped correctly for the observed responses. |
| Temperature and heater | API values were 29 °C actual, 30 °C target and `TankHeater=1`. The screen showed 84 °F for the actual temperature. |
| Light | `/status` exposed the lamp state. No usable local control route was identified. |
| Camera | Captured a 92 KB JPEG from the H.264 1280 × 720 stream at 30 fps. The camera also worked while idle. |
| Storage and listing | `/api/space` returned about 5.2 GB free. The port 80 listing showed the three original files and the subsequent upload. |
| Upload | A 27 MB file reached the printer in six chunks. The printer confirmed completion and listed the file. |
| History | 33 entries with 116 × 116 thumbnails. A running-job image response was confirmed as raw RGB565 and successfully decoded into PNG using the corrected client helper. |
| Print start | HTTP server crashed twice and required reboot. |
| Pause, resume, stop and delete | No live result. Pause, resume and stop were not exercised after the crash. File deletion was intentionally left untested. |

### 6.2 Dashboard, browser and transfer checks

| Environment | Evidence |
| --- | --- |
| Live Home Assistant dashboard | The earlier `1.0.0` resource was served, but an existing tab reported a missing custom element. A fresh dashboard tab loaded the element and rendered a manual-card preview with the correct config entry ID. |
| Isolated Chrome with mock Home Assistant calls | **11 checks passed** on the `1.1.0` card, including file selection across state updates, empty-file rejection, renaming, optional start, error feedback, part ordering and cleanup before service dispatch. |
| Snapshot dialog in isolated Chrome | **15 checks passed** with simulated Home Assistant calls. Eight covered capture, refresh, reopen, idle behavior, stale responses and retries. Seven covered zoom buttons and limits, panning, reset, wheel and pinch gestures, refresh behavior and a 280 px viewport. Zooming did not request another frame. |
| Local snapshot capture | Two Home Assistant entity updates produced two distinct JPEGs using synthetic FFmpeg input. Four reads through the image proxy returned the expected frames with only two captures. |
| JPEG quality | On a noisy synthetic 1280 × 720 H.264 frame, the decoded JPEG matched the source more closely. RGB peak signal-to-noise ratio rose from 34.29 to 42.73 dB and size grew from 93,491 to 381,988 bytes. The image proxy preserved the encoded bytes. Results depend on the scene. |
| Actual pixels in isolated Chrome | At display pixel ratios of 1 and 2, all 18 screenshots matched the corresponding regions of a synthetic 1280 × 720 test pattern. The checks covered initial **1:1** display, panning and refresh at three dialog widths. |
| Local HTTP transfer | The real Home Assistant file upload handler received **100 MiB + 7 bytes** in three parts. A simulated printer received twenty 5 MiB chunks and a final seven bytes. The whole-file checksum matched and **zero temporary files remained**. |
| Local entity check | With the previous suggested unit of minutes still saved, elapsed 2,400 seconds and remaining 6,000 seconds displayed as `40 mins`, `1 hr 40 mins` and `2 hrs 20 mins` total. The remaining `minutes` attribute was 100. |

The browser and local HTTP checks were separate development checks outside
pytest. They did not send the large file to a physical printer or start a real
job. The full `1.1.0` browser-to-printer transfer still needs hardware validation.

### 6.3 Automated tests

The project pins Home Assistant 2025.4.0. The working tree was checked with
Python 3.13.18 using the following commands from the repository root.

```bash
make format
make lint
make test
```

Formatting and lint passed. Both CI environments were checked locally, with no
failures:

| Home Assistant | Python | Full-suite result |
| --- | --- | --- |
| 2025.4.0 (project pin) | 3.13.18 | 1,416 passed, 12 warnings |
| 2026.12.3 (latest at verification) | 3.14.11 | 1,416 passed, 18 warnings |

The latest-version run used an isolated virtual environment with the dependencies
listed in `.github/workflows/test.yml` and invoked its Python interpreter with
`-m pytest`. Running `make test` alone checks the project pin, not the latest HA
compatibility job.

Image tests patch the HTTP client factory in `ImageEntity.__module__`, so they
work before and after HA moved the class into `image.entity`. Warning-state tests
call `add_to_platform_start` before reading sensor state, allowing HA to populate
the platform translation data. These fixture fixes address the six failures and
26 setup errors previously seen in the latest-HA job without bypassing enum
validation or changing production behavior.

The **206 Jupiter 2 tests** below are included in both totals.

| Module in `jupiter2/tests/` | Tests | Scope |
| --- | ---: | --- |
| `test_status_mapping.py` | 70 | Status codes, resin warning-state validation, lowering progress, stale-progress guards, layers, temperatures, film counters, light labels, duration text, free-storage unit conversion, attributes and unchanged behavior for other printers |
| `test_client.py` | 34 | Login, binding refusal, coordinator polling, authentication recovery, failed-logout unload, disconnect cancellation and cleanup, request bodies, session loss, JPEG decoding, current-task matching, repeated filenames, refresh and fallback |
| `test_cover_image.py` | 9 | Idle history preview, missing thumbnails, new-job cache clearing, history arrival, running-job RGB565 decoding, active jobs without filenames, other transports and refresh cleanup |
| `test_thumbnail.py` | 14 | RGB565 channels and pixel order, JPEG/PNG compatibility, invalid dimensions, malformed image data and raw pixels resembling a JPEG signature |
| `test_discovery.py` | 7 | Directed discovery, missing camera, unreachable host, invalid responses and list conversion |
| `test_upload.py` | 12 | Single and multiple chunks, headers, empty or missing files, failed completion, HTTP errors, abort after a lost start reply and original-error preservation when abort fails |
| `test_upload_service.py` | 35 | Admin checks, allowed directories, traversal and symlinks, frontend upload IDs, source validation, byte order, checksum, cleanup, login refusal, optional print start and preserved host files |
| `test_snapshot.py` | 17 | On-demand capture, JPEG quality, camera renames, saved RTSP transport for snapshots and live video, transport fallbacks, live viewers, concurrent reads, errors, retry and printer selection |
| `test_ws_bridge.py` | 8 | Upload and snapshot registration, version updates, YAML mode, manifest dependencies, transport detection and removal with one or multiple entries |

The shared `tests/test_memory_units.py` adds nine cases for the MB/GB threshold,
numeric conversion, existing registry suggestions, repeated updates and manual
unit overrides. These are also included in the full-suite total.

Firmware registry sync uses `async_get_device_by_identifier` with the owning
config entry ID when available, as required by Home Assistant's
[device registry migration](https://contributors.home-assistant.io/blog/2026/07/21/device-registry-single-config-entry/).
Older supported versions retain their legacy lookup. The shared firmware tests
cover both paths and ensure a missing device cannot update another entry's device.

## 7. Known limitations and remaining verification

- **Printer control.** Keep automatic start disabled on 01.00.02.25. Confirm
  the firmware version and test each control separately before marking it
  supported. A successful upload alone gives no evidence about print start.
- **Storage.** The file picker suggests `.goo` and `.ctb`. The live transfer
  evidence covers `.goo`. Printer acceptance of other formats requires
  separate verification. Interrupted staging can leave unclaimed parts on
  Home Assistant as described in section 4.4.
- **Session and camera.** A competing client can block login and camera
  activation. The current implementation polls HTTP. The observed WebSocket
  endpoint `ws://<printer-ip>:8081/state/updates?api_key=…` remains a possible
  way to reduce status latency.
- **Snapshot follow-up.** Verify open, refresh and reopen on a live Home Assistant
  device page with a physical Jupiter 2, including while a live viewer is active.
- **Hardware follow-up.** Verify the current upload card with a large sliced
  file on a physical printer, confirm that only one file appears, and check
  temporary storage afterward. Validate file deletion only with a disposable
  test file. No local chamber light control was established.

## 8. File manifest

Paths in the first two tables are relative to
[`custom_components/elegoo_printer/`](../../custom_components/elegoo_printer/).

### 8.1 Jupiter 2 package

| Files under [`jupiter2/`](../../custom_components/elegoo_printer/jupiter2/) | Responsibility |
| --- | --- |
| `__init__.py`, `const.py`, `types.py` | Package exports, endpoints, timeouts, card URL and version, protocol payload types |
| `discovery.py`, `client.py`, `models.py` | Directed discovery, authenticated session, status polling, controls and mapping |
| `upload.py` | Whole-file checksum, part reads and chunked transfer |
| `ws_bridge.py`, `static/jupiter2-upload-card.js` | Static serving, frontend and Lovelace registration, browser file picker |
| `static/jupiter2-snapshot.js` | Snapshot dialog, zoom and pan, refresh button, capture time and retry messages |
| `tests/__init__.py` and the seven modules in section 6.3 | Automated Jupiter 2 coverage |

### 8.2 Shared integration files

| Files | Change |
| --- | --- |
| `__init__.py`, `services.yaml`, `tests/test_services.py` | Card lifecycle, service registration, file selector, host path support and start handling |
| `manifest.json` | Load HTTP, frontend and Lovelace dependencies before resource registration |
| `api.py`, `config_flow.py`, `const.py`, `entity.py` | Client selection, connection checks, IP and RTSP options, device URL |
| `sdcp/models/enums.py`, `sdcp/models/printer.py`, `sdcp/models/status.py` | HTTP transport, resin classification, vat heater capability and light state |
| `definitions.py`, `sensor.py`, `binary_sensor.py`, `button.py` | Print durations, numeric attributes, light status and dedicated controls |
| `camera.py`, `image.py` | FFmpeg RTSP transport selection, on-demand image entity and in-memory frame |
| `translations/*.json` | Jupiter 2 setup and options keys across 19 locales |

### 8.3 Project files and supporting material

- [`pyproject.toml`](../../pyproject.toml) includes lint settings for the Jupiter 2 tests.
- [README](../../README.md) covers setup, chamber snapshots and uploading from a computer.
- [Connectivity research](../research/elegoo-jupiter-2-connectivity.md) records
  protocol findings and earlier hypotheses.
