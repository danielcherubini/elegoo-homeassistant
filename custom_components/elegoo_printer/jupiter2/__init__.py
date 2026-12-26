"""
Jupiter 2 (Elegoo5) protocol implementation.

The Jupiter 2 is a resin MSLA printer that speaks a plain HTTP/JSON LAN
API on port 8080, not SDCP. The protocol was reverse-engineered from the
Lychee Slicer's WifiElegoo5Printer driver.

Architecture:
- The printer runs its own HTTP server (inverted, like CC2's MQTT broker)
- Discovery is a directed probe of GET /info (no broadcast mechanism)
- Authentication: GET /login returns an api_key used on every request
- Status: GET /info + GET /status, polled
- Upload: MD5-verified 5 MiB multipart chunks to /api/files/internal
- Camera: RTSP URL from /api/printer/livecamera
"""

from .client import Jupiter2Client
from .discovery import JupiterDiscovery

__all__ = ["Jupiter2Client", "JupiterDiscovery"]
