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

# Static card path (served by the integration)
JUPITER_UPLOAD_CARD_PATH = "/elegoo/jupiter2-upload-card.js"
JUPITER_UPLOAD_CARD_VERSION = "1.1.0"

# The snapshot dialog is used on device pages as well as dashboards.
JUPITER_SNAPSHOT_MODULE = "/elegoo/jupiter2-snapshot.js?v=1.0.0"
JUPITER_SNAPSHOT_ELEMENT = "elegoo-jupiter2-snapshot"
