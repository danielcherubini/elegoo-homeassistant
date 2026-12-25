/**
 * Jupiter 2 Chamber Camera — WebCodecs H.264 decoder card.
 *
 * Connects to the WebSocket RTSP bridge at /api/jupiter2/rtsp, feeds H.264
 * NAL units to the browser's native VideoDecoder (WebCodecs), and renders
 * to a <video> element. No transcoding — hardware-accelerated decode.
 *
 * Usage in Lovelace:
 *   type: custom:jupiter2-camera-card
 *   printer_name: Jupiter 2   # optional, for the title bar
 *
 * Falls back to a message when WebCodecs is not available (Firefox, older
 * browsers). The standard HA camera entity (ffmpeg MJPEG) remains as the
 * always-available path.
 */

const HA_URL = window.location.origin;
const WS_PATH = "/api/jupiter2/rtsp";

function makeCard(hass, config) {
  const root = document.createElement("ha-card");
  const style = document.createElement("style");
  style.textContent = `
    .cam-title {
      padding: 8px 16px 0;
      font-weight: 600;
      font-size: 15px;
    }
    .cam-wrap {
      position: relative;
      width: 100%;
      padding: 8px 16px 16px;
    }
    .cam-video {
      width: 100%;
      aspect-ratio: 16 / 9;
      background: #000;
      border-radius: 8px;
      object-fit: contain;
    }
    .cam-overlay {
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      color: #fff;
      font-size: 14px;
      background: rgba(0, 0, 0, 0.6);
      border-radius: 8px;
      padding: 16px;
      text-align: center;
    }
  `;
  root.appendChild(style);

  const title = document.createElement("div");
  title.className = "cam-title";
  title.textContent = config.printer_name || "Jupiter 2 Camera";
  root.appendChild(title);

  const wrap = document.createElement("div");
  wrap.className = "cam-wrap";
  root.appendChild(wrap);

  const video = document.createElement("video");
  video.className = "cam-video";
  video.autoplay = true;
  video.muted = true;
  video.playsInline = true;
  wrap.appendChild(video);

  const overlay = document.createElement("div");
  overlay.className = "cam-overlay";
  overlay.textContent = "Connecting\u2026";
  wrap.appendChild(overlay);

  function showOverlay(msg) {
    overlay.textContent = msg;
    overlay.style.display = "flex";
  }
  function hideOverlay() {
    overlay.style.display = "none";
  }

  let decoder = null;
  let ws = null;
  let cleanup = null;
  let nalChunks = [];

  function checkWebCodecs() {
    if (typeof VideoDecoder === "undefined") {
      showOverlay(
        "WebCodecs not available in this browser.<br>" +
        "Use Chrome 107+ or Edge 107+ for hardware H.264 decoding."
      );
      return false;
    }
    return true;
  }

  function makeConfigDescriptor(nal) {
    // Extract the SPS/PPS from the first NAL unit(s).
    // NAL type 7 = SPS, type 8 = PPS (lower 5 bits of first byte after start code).
    const type = nal[nal.length - 4 + 1] & 0x1f;
    if (type === 7 || type === 8) {
      return { description: new Uint8Array(nal.slice(0, nal.length)) };
    }
    return null;
  }

  function feedDecoder(nal) {
    // Strip start code for VideoDecoder (it expects raw NAL units without start codes
    // when using an avcC description, OR with start codes when using a raw bitstream).
    // WebCodecs VideoDecoder expects the description in the config, and frames without
    // start codes. We'll strip the 3 or 4 byte start code.
    let data = nal;
    if (data.length >= 4 && data[0] === 0 && data[1] === 0 && data[2] === 0 && data[3] === 1) {
      data = data.slice(4);
    } else if (data.length >= 3 && data[0] === 0 && data[1] === 0 && data[2] === 1) {
      data = data.slice(3);
    }
    if (data.length === 0) return;
    decoder.decode(new VideoFrame(data, { timestamp: performance.now() * 1000 }));
  }

  async function start() {
    if (!checkWebCodecs()) return;

    try {
      // Open WebSocket to the bridge.
      const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(wsProto + "//" + window.location.host + WS_PATH);
      ws.binaryType = "arraybuffer";

      ws.onopen = () => {
        showOverlay("Stream starting\u2026");
      };

      ws.onmessage = (event) => {
        if (typeof event.data === "string") {
          const msg = JSON.parse(event.data);
          if (msg.type === "ready") {
            hideOverlay();
          } else if (msg.type === "error") {
            showOverlay("Error: " + msg.message);
          }
          return;
        }

        const nal = new Uint8Array(event.data);

        // First NAL: try to configure the decoder.
        if (!decoder) {
          const config = makeConfigDescriptor(nal);
          if (config) {
            // We got an SPS/PPS. Buffer it and wait for more.
            nalChunks.push(nal);
            return;
          }
          // If the first NAL isn't SPS/PPS, we need to collect them.
          // The stream should start with SPS+PPS+IDR.
          nalChunks.push(nal);
          return;
        }

        feedDecoder(nal);
      };

      ws.onerror = (e) => {
        showOverlay("WebSocket error. Is the printer reachable?");
      };

      ws.onclose = (e) => {
        if (!cleanup) {
          showOverlay(
            "Disconnected (code " + e.code + ").<br>Click the card to reconnect."
          );
        }
      };

      // Wait for the first few NALs to configure the decoder.
      // The RTSP stream should begin with SPS (type 7), PPS (type 8), then IDR (type 5).
      const waitFirstFrame = new Promise((resolve) => {
        const interval = setInterval(() => {
          if (nalChunks.length >= 2) {
            clearInterval(interval);
            resolve();
          }
        }, 50);
        // Timeout after 15s.
        setTimeout(() => {
          clearInterval(interval);
          resolve();
        }, 15000);
      });

      await waitFirstFrame;

      if (nalChunks.length === 0) {
        showOverlay("No video data received. Printer may be idle.");
        return;
      }

      // Find SPS/PPS in the collected chunks.
      let sps = null, pps = null;
      for (const nal of nalChunks) {
        // Strip start code.
        let d = nal;
        if (d.length >= 4 && d[0] === 0 && d[1] === 0 && d[2] === 0 && d[3] === 1) d = d.slice(4);
        else if (d.length >= 3 && d[0] === 0 && d[1] === 0 && d[2] === 1) d = d.slice(3);
        if (d.length === 0) continue;
        const type = d[0] & 0x1f;
        if (type === 7) sps = d;
        else if (type === 8) pps = d;
      }

      if (!sps) {
        showOverlay("No SPS found in stream. Cannot configure decoder.");
        return;
      }

      // Build avcC (AVCDecoderConfigurationRecord).
      // Format:
      //   1 byte: 1 (version)
      //   1 byte: profile
      //   1 byte: profile compat
      //   1 byte: level
      //   1 byte: 0xFF (lengthSizeMinusOne=3 => 4-byte length)
      //   1 byte: 0xE1 (numberOfSPS=1)
      //   2 bytes: SPS length
      //   N bytes: SPS data
      //   1 byte: 0xFF (numberOfPPS)
      //   2 bytes: PPS length
      //   N bytes: PPS data
      const spsLen = sps.length;
      const ppsLen = pps ? pps.length : 0;
      const avcC = new Uint8Array([
        1,                          // version
        sps[0],                     // profile
        sps[1],                     // profile compat
        sps[2],                     // level
        0xFF,                       // 4-byte NAL length
        0xE0 | (sps ? 1 : 0),      // numberOfSPS
        (spsLen >> 8) & 0xFF,       // SPS length high
        spsLen & 0xFF,              // SPS length low
        ...sps,                     // SPS data
        0xFF,                       // numberOfPPS (0xE0 | count => 0xFF means no PPS count byte, just data)
      ]);

      // Actually, the proper avcC format:
      //   1 byte: 1
      //   1 byte: profile
      //   1 byte: compat
      //   1 byte: level
      //   1 byte: 0xFC (4-byte length, all spatial sync)
      //   1 byte: 0xE1 (1 SPS follows)
      //   2 bytes: SPS length
      //   N bytes: SPS
      //   1 byte: PPS count
      //   2 bytes: PPS length
      //   N bytes: PPS
      const avcCParts = [
        1, sps[0], sps[1], sps[2],
        0xFC,                    // 4-byte NAL length, SPS present
        0xE1,                    // 1 SPS
        (spsLen >> 8) & 0xFF, spsLen & 0xFF,
        ...sps,
        pps ? 1 : 0,             // PPS count
      ];
      if (pps) {
        avcCParts.push((ppsLen >> 8) & 0xFF, ppsLen & 0xFF, ...pps);
      }
      const avcCBytes = new Uint8Array(avcCParts);

      decoder = new VideoDecoder({
        output: (frame) => {
          video.srcObject = new MediaStream([
            new MediaStreamTrack(frame, "video"),
          ]);
          frame.close();
        },
        error: (e) => {
          showOverlay("Decode error: " + e);
        },
      });

      decoder.configure({
        codec: "avc1." +
          sps[0].toString(16).padStart(2, "0") +
          sps[1].toString(16).padStart(2, "0") +
          sps[2].toString(16).padStart(2, "0"),
        description: avcCBytes,
      });

      // Flush any buffered NALs.
      for (const nal of nalChunks) {
        feedDecoder(nal);
      }
      nalChunks = [];

      hideOverlay();
    } catch (e) {
      showOverlay("Failed to start: " + e.message);
    }
  }

  // Reconnect on click.
  root.addEventListener("click", () => {
    if (ws && (ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING)) {
      ws.close();
      ws = null;
      decoder?.close();
      decoder = null;
      nalChunks = [];
      showOverlay("Reconnecting\u2026");
      start();
    }
  });

  cleanup = () => {
    if (ws) {
      ws.close();
      ws = null;
    }
    if (decoder) {
      decoder.close();
      decoder = null;
    }
    nalChunks = [];
  };

  start();

  root.addEventListener("ha-card-more", cleanup, { once: true });
  return root;
}

class Jupiter2CameraCard extends HTMLElement {
  setConfig(config) {
    if (!config) throw new Error("No config");
    this._config = config;
  }

  set hass(hass) {
    this._hass = hass;
    this._render(hass);
  }

  _render(hass) {
    const existing = this.lastChild;
    const card = makeCard(hass, this._config);
    if (existing && existing._j2card_cleanup) {
      existing._j2card_cleanup();
    }
    card._j2card_cleanup = () => {
      // Clean up WebSocket + decoder when the card is replaced.
      const vid = card.querySelector(".cam-video");
      if (vid) vid.srcObject = null;
    };
    this.replaceChildren(card);
  }

  getCardSize() {
    return 3;
  }
}

customElements.define("jupiter2-camera-card", Jupiter2CameraCard);
console.info("jupiter2-camera-card registered");
