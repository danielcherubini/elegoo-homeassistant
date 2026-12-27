"""Constants for the Elegoo Printer integration."""

from logging import getLogger

# Integration domain
DOMAIN = "elegoo_printer"
LOGGER = getLogger(__package__)

# Attributes
ATTRIBUTION = "Data provided by Elegoo"

# Configuration keys
CONF_BRAND = "brand"
CONF_CAMERA_ENABLED = "camera_enabled"
CONF_EXTERNAL_IP = "external_ip"
CONF_FIRMWARE = "firmware"
CONF_ID = "id"
CONF_IP = "ip_address"
CONF_MODEL = "model"
CONF_NAME = "name"
CONF_PRINTER_TYPE = "printer_type"
CONF_HAS_CANVAS = "has_canvas"
CONF_PROXY_ENABLED = "proxy_enabled"
CONF_PROXY_WEBSOCKET_PORT = "proxy_websocket_port"
CONF_PROXY_VIDEO_PORT = "proxy_video_port"

# Offline tolerance (#171): when a printer is switched off most of the time, a
# failed connection at setup is expected, not an error. See README.
CONF_ALLOW_PRINTER_OFFLINE = "allow_printer_offline"

# Idle polling (#470): a printer that is doing nothing is polled far less often
# than one that is printing. The interval is a per-printer option; the busy and
# offline cadences are fixed. See README.
CONF_IDLE_POLL_INTERVAL = "idle_poll_interval"

# MQTT settings
CONF_MQTT_BROKER_ENABLED = "mqtt_broker_enabled"
CONF_MQTT_EXTERNAL_HOST = "mqtt_external_host"
CONF_MQTT_EXTERNAL_PORT = "mqtt_external_port"

# Jupiter 2 RTSP transport (TCP is the default for cross-subnet reliability)
CONF_RTSP_TRANSPORT = "rtsp_transport"
DEFAULT_RTSP_TRANSPORT = "tcp"

# CC2-specific settings
CONF_CC2_ACCESS_CODE = "cc2_access_code"
CONF_CC2_TOKEN_STATUS = "cc2_token_status"  # noqa: S105
CONF_GCODE_PROXY_URL = "gcode_proxy_url"
# Read each print's G-code back from the printer for the per-slot filament sensors
# (CC2 and SDCP/WebSocket FDM printers). Ignored while a GCode proxy URL is set.
CONF_GCODE_PRINTER_DOWNLOAD = "gcode_printer_download"
DEFAULT_GCODE_PRINTER_DOWNLOAD = True
CONF_PROXY_HOST = "proxy_host"
CONF_SERIAL = "serial"

# Websocket and proxy settings
DEFAULT_BROADCAST_ADDRESS = "255.255.255.255"
DEFAULT_FALLBACK_IP = "8.8.8.8"
DISCOVERY_MESSAGE = "M99999"
DISCOVERY_PORT = 3000
DISCOVERY_TIMEOUT = 5
PROXY_HOST = "127.0.0.1"
VIDEO_ENDPOINT = "video"
VIDEO_PORT = 3031
WEBSOCKET_PORT = 3030

# Poll cadence (#470). ACTIVE is what a printer that is doing something gets,
# OFFLINE is the retry cadence for a failed poll (unchanged since #171), and
# IDLE is the default for a printer reporting ElegooMachineStatus.IDLE --
# overridable per printer via CONF_IDLE_POLL_INTERVAL.
POLL_INTERVAL_ACTIVE_SECONDS = 2
POLL_INTERVAL_OFFLINE_SECONDS = 30
DEFAULT_IDLE_POLL_INTERVAL_SECONDS = 30
# The bounds the options form offers and the coordinator re-enforces, because a
# hand-edited entry can hold anything. An idle poll cannot be faster than the
# busy poll: below this the option would make an idle printer busier than a
# printing one, which is the opposite of the feature.
IDLE_POLL_INTERVAL_MIN_SECONDS = 5
IDLE_POLL_INTERVAL_MAX_SECONDS = 3600

# Budget for the live TCP reachability probe (#429/#431). It runs only after
# both UDP discovery attempts have already timed out, so the printer has had
# DISCOVERY_TIMEOUT seconds to answer the cheaper question first; this covers a
# bare ``asyncio.open_connection`` to TCP 3030 and nothing else.
TCP_PROBE_TIMEOUT = 3.0

# CC2 video stream, served by the printer's own MJPEG streamer and forwarded on
# the same port by a forward proxy. Not the CC1 proxy's VIDEO_PORT/ENDPOINT
# above: the proxy exposes the CC2 stream on 8080 only, so a CC2 URL built on
# 3031 cannot be served through it.
CC2_VIDEO_PORT = 8080
CC2_VIDEO_PATH = "/?action=stream"

# Firmware service settings
FIRMWARE_SERVICE_BASE_URL = "https://mms.chituiot.com"
FIRMWARE_UPDATE_ENDPOINT = "/mainboardVersionUpdate/getInfo.do7"

# Error messages
MIGRATE_V4_ERROR = (
    "Migration v3->v4 failed: 'name' or 'id' field is missing from config."
)
SETUP_ERROR = "Failed to connect to the printer"

# Migration versions
CONFIG_VERSION_1 = 1
CONFIG_VERSION_2 = 2
CONFIG_VERSION_3 = 3
CONFIG_VERSION_4 = 4
CONFIG_VERSION_5 = 5
