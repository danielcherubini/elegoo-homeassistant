"""Constants for the Jupiter 2 ("Elegoo5") HTTP protocol implementation."""

from logging import Logger, getLogger

LOGGER: Logger = getLogger(__package__)

# HTTP settings (printer runs its own HTTP server)
JUPITER_HTTP_PORT = 8080
# The slicer declares a websocket port too, but never uses it for the Jupiter 2.
JUPITER_WS_PORT = 8081
# Port 80 runs a separate BusyBox httpd that serves the printer's .goo files
# from /video/. Used for file listing when /api/files is not available.
JUPITER_FILE_SERVER_PORT = 80
JUPITER_FILE_SERVER_PATH = "/video/"

# Routes (relative to http://<ip>:8080)
JUPITER_ROUTE_INFO = "/info"
JUPITER_ROUTE_STATUS = "/status"
JUPITER_ROUTE_LOGIN = "/login"
JUPITER_ROUTE_LOGOUT = "/logout"
JUPITER_ROUTE_SPACE = "/api/space"
JUPITER_ROUTE_UPLOAD_START = "/api/upload/start"
JUPITER_ROUTE_UPLOAD_STOP = "/api/upload/stop"
JUPITER_ROUTE_UPLOAD_CHUNK = "/api/files/internal"
JUPITER_ROUTE_FILES = "/api/files"
JUPITER_ROUTE_HISTORY = "/api/history"
JUPITER_ROUTE_DELETE = "/api/delete"
JUPITER_ROUTE_PRINT_START = "/api/print/start"
JUPITER_ROUTE_PRINT_PAUSE = "/api/print/pause"
JUPITER_ROUTE_PRINT_STOP = "/api/print/stop"
JUPITER_ROUTE_LIVE_CAMERA = "/api/printer/livecamera"

# Auth headers
JUPITER_HEADER_API_KEY = "x-api-key"
JUPITER_HEADER_CLIENT_IP = "X-Client-IP"

# Timeouts
JUPITER_STATUS_TIMEOUT = 5.0  # seconds, per request (matches the slicer)

# Upload settings (from the Lychee slicer's WifiElegoo5Printer implementation)
JUPITER_UPLOAD_CHUNK_SIZE = 5 * 1024 * 1024  # 5 MiB per chunk
JUPITER_UPLOAD_START_TIMEOUT = 30.0  # seconds, per chunk

# Connection health: after this many consecutive status failures the printer
# is considered disconnected and the session (api key) is dropped.
JUPITER_MAX_CONSECUTIVE_FAILURES = 3

# The model string registered for a Jupiter 2. "jupiter" must stay in
# PrinterType.from_model's resin keywords so the model resolves to RESIN.
JUPITER2_MODEL = "Jupiter 2"

# WebSocket RTSP bridge (H.264 → WebCodecs). The bridge pulls the printer's
# RTSP stream via ffmpeg and forwards raw NAL units over a WebSocket to the
# browser, where WebCodecs decodes them natively (hardware-accelerated, no
# MJPEG transcoding). See ws_bridge.py.
JUPITER_WS_BRIDGE_PORT = 8554  # RTSP camera port
JUPITER_WS_BRIDGE_PATH = "/api/jupiter2/rtsp"  # aiohttp route on HA's webserver
# How long to wait for the first NAL unit after ffmpeg starts. A black screen
# for longer than this usually means the RTSP stream is idle (no active login).
JUPITER_WS_BRIDGE_FIRST_FRAME_TIMEOUT = 10.0
# ffmpeg reads this much per loop iteration from its stdout pipe.
JUPITER_WS_BRIDGE_READ_SIZE = 65536  # 64 KiB
