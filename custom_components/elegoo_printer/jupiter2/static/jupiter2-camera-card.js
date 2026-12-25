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

/**
 * Strip the H.264 start code (3 or 4 bytes) from a NAL unit.
 * @param {Uint8Array} nal - NAL unit with start code prefix.
 * @returns {Uint8Array} NAL unit without start code.
 */
function stripStartCode(nal) {
  if (
    nal.length >= 4 &&
    nal[0] === 0 &&
    nal[1] === 0 &&
    nal[2] === 0 &&
    nal[3] === 1
  ) {
    return nal.slice(4);
  }
  if (
    nal.length >= 3 &&
    nal[0] === 0 &&
    nal[1] === 0 &&
    nal[2] === 1
  ) {
    return nal.slice(3);
  }
  return nal;
}

/**
 * Find SPS (type 7) and PPS (type 8) in a list of NAL units.
 * @param {Uint8Array[]} nals - NAL units (with start codes).
 * @returns {{sps: Uint8Array|null, pps: Uint8Array|null}}
 */
function findSpsPps(nals) {
  let sps = null;
  let pps = null;
  for (const nal of nals) {
    const d = stripStartCode(nal);
    if (d.length === 0) continue;
    const type = d[0] & 0x1f;
    if (type === 7) sps = d;
    else if (type === 8) pps = d;
    if (sps && pps) break;
  }
  return { sps, pps };
}

/**
 * Build an AVCDecoderConfigurationRecord (avcC) from SPS/PPS.
 * @param {Uint8Array} sps - Sequence Parameter Set (without start code).
 * @param {Uint8Array|null} pps - Picture Parameter Set (without start code).
 * @returns {Uint8Array} avcC bytes.
 */
function buildAvcC(sps, pps) {
  const parts = [
    1, // configurationVersion
    sps[0], // profileIndication
    sps[1], // profileCompatibility
    sps[2], // levelIndication
    0xfc, // lengthSizeMinusOne (4-byte NAL length) | reserved
    0xe1, // numberOfSequenceParameterSets (1)
    (sps.length >> 8) & 0xff, // sequenceParameterLength high
    sps.length & 0xff, // sequenceParameterLength low
    ...sps, // SPS data
  ];
  if (pps) {
    parts.push(
      1, // numberOfPictureParameterSets
      (pps.length >> 8) & 0xff,
      pps.length & 0xff,
      ...pps
    );
  } else {
    parts.push(0);
  }
  return new Uint8Array(parts);
}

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
      cursor: pointer;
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

  const canvas = document.createElement("canvas");
  canvas.className = "cam-canvas";
  canvas.width = 1280;
  canvas.height = 720;
  canvas.style.width = "100%";
  canvas.style.aspectRatio = "16 / 9";
  canvas.style.background = "#000";
  canvas.style.borderRadius = "8px";
  wrap.appendChild(canvas);

  const video = document.createElement("video");
  video.className = "cam-video";
  video.autoplay = true;
  video.muted = true;
  video.playsInline = true;
  video.style.display = "none"; // hidden; canvas is the visible element
  wrap.appendChild(video);

  const overlay = document.createElement("div");
  overlay.className = "cam-overlay";
  overlay.textContent = "Connecting\u2026";
  wrap.appendChild(overlay);

  function showOverlay(msg) {
    overlay.innerHTML = msg;
    overlay.style.display = "flex";
  }
  function hideOverlay() {
    overlay.style.display = "none";
  }

  let decoder = null;
  let ws = null;
  let nalChunks = [];
  let started = false;
  let disposed = false;

  /**
   * Fully tear down the WebSocket and decoder.
   * Safe to call multiple times.
   */
  function dispose() {
    disposed = true;
    if (ws) {
      ws.onclose = null;
      ws.onerror = null;
      ws.onmessage = null;
      if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
        ws.close();
      }
      ws = null;
    }
    if (decoder) {
      try {
        decoder.close();
      } catch (_) {
        /* already closed */
      }
      decoder = null;
    }
    nalChunks = [];
    started = false;
    if (video.srcObject) {
      video.srcObject = null;
    }
  }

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

  function feedDecoder(nal) {
    const data = stripStartCode(nal);
    if (data.length === 0) return;
    const frame = new VideoFrame(data, {
      timestamp: performance.now() * 1000,
    });
    decoder.decode(frame);
    frame.close();
  }

  function configureDecoder() {
    const { sps, pps } = findSpsPps(nalChunks);
    if (!sps) {
      showOverlay("No SPS found in stream. Cannot configure decoder.");
      return false;
    }

    const avcC = buildAvcC(sps, pps);
    const codecStr =
      "avc1." +
      sps[0].toString(16).padStart(2, "0") +
      sps[1].toString(16).padStart(2, "0") +
      sps[2].toString(16).padStart(2, "0");

    decoder = new VideoDecoder({
      output: (frame) => {
        if (disposed) {
          frame.close();
          return;
        }
        // Draw the decoded frame to a canvas, then update the video element.
        // MediaStreamTrack from VideoDecoder output is not directly usable
        // in all browsers; canvas drawImage is the reliable path.
        const canvas = video.parentElement.querySelector(".cam-canvas");
        if (canvas) {
          const ctx = canvas.getContext("2d");
          ctx.drawImage(frame, 0, 0, canvas.width, canvas.height);
        }
        frame.close();
      },
      error: (e) => {
        showOverlay("Decode error: " + e);
      },
    });

    decoder.configure({
      codec: codecStr,
      description: avcC,
    });

    // Flush any buffered NALs.
    for (const nal of nalChunks) {
      feedDecoder(nal);
    }
    nalChunks = [];
    return true;
  }

  async function start() {
    if (started || disposed) return;
    if (!checkWebCodecs()) return;
    started = true;

    try {
      const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(wsProto + "//" + window.location.host + WS_PATH);
      ws.binaryType = "arraybuffer";

      ws.onopen = () => {
        showOverlay("Stream starting\u2026");
      };

      ws.onmessage = (event) => {
        if (disposed) return;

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

        if (!decoder) {
          nalChunks.push(nal);
          // Try to configure once we have at least 2 NALs (SPS + PPS,
          // or SPS + IDR).
          if (nalChunks.length >= 2) {
            configureDecoder();
          }
          return;
        }

        feedDecoder(nal);
      };

      ws.onerror = () => {
        if (!disposed) {
          showOverlay("WebSocket error. Is the printer reachable?");
        }
      };

      ws.onclose = (e) => {
        if (disposed) return;
        showOverlay(
          "Disconnected (code " +
            e.code +
            ").<br>Click the card to reconnect."
        );
        started = false;
      };
    } catch (e) {
      showOverlay("Failed to start: " + e.message);
      started = false;
    }
  }

  // Reconnect on click when not actively streaming.
  root.addEventListener("click", () => {
    if (disposed) return;
    if (ws && (ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING)) {
      dispose();
      showOverlay("Reconnecting\u2026");
      start();
    }
  });

  // Expose dispose so _render can call it when replacing the card.
  root._j2card_dispose = dispose;

  // Clean up when the element is removed from the DOM.
  const observer = new MutationObserver(() => {
    if (!root.isConnected) {
      dispose();
      observer.disconnect();
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });

  root._j2card_observer = observer;

  start();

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
    // Dispose the old card's WebSocket + decoder before replacing.
    if (this.lastChild && this.lastChild._j2card_dispose) {
      this.lastChild._j2card_dispose();
    }
    if (this.lastChild && this.lastChild._j2card_observer) {
      this.lastChild._j2card_observer.disconnect();
    }
    const card = makeCard(hass, this._config);
    this.replaceChildren(card);
  }

  disconnectedCallback() {
    if (this.lastChild && this.lastChild._j2card_dispose) {
      this.lastChild._j2card_dispose();
    }
    if (this.lastChild && this.lastChild._j2card_observer) {
      this.lastChild._j2card_observer.disconnect();
    }
  }

  getCardSize() {
    return 3;
  }
}

customElements.define("jupiter2-camera-card", Jupiter2CameraCard);
console.info("jupiter2-camera-card registered");
