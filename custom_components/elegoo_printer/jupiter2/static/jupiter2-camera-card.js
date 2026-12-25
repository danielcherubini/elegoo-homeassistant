/**
 * Jupiter 2 Chamber Camera — WebCodecs H.264 decoder card.
 *
 * This file must be loaded as an HA resource before the card can be used.
 * The integration auto-registers it at /local/jupiter2-camera-card.js.
 *
 * To set up:
 *   1. Dashboard menu (⋮) → Resources → Add
 *   2. URL: /local/jupiter2-camera-card.js
 *   3. Type: JavaScript Module
 *   4. After adding, refresh the dashboard
 *   5. Add card → Custom → jupiter2-camera-card
 *
 * Connects to the WebSocket RTSP bridge at /api/jupiter2/rtsp, feeds H.264
 * NAL units to the browser's native VideoDecoder (WebCodecs), and renders
 * to a <canvas> element. No transcoding — hardware-accelerated decode.
 */

const WS_PATH = "/api/jupiter2/rtsp";

function stripStartCode(nal) {
  if (nal.length >= 4 && nal[0] === 0 && nal[1] === 0 && nal[2] === 0 && nal[3] === 1)
    return nal.slice(4);
  if (nal.length >= 3 && nal[0] === 0 && nal[1] === 0 && nal[2] === 1)
    return nal.slice(3);
  return nal;
}

function findSpsPps(nals) {
  let sps = null, pps = null;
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

function buildAvcC(sps, pps) {
  const parts = [
    1, sps[0], sps[1], sps[2], 0xfc, 0xe1,
    (sps.length >> 8) & 0xff, sps.length & 0xff, ...sps,
  ];
  if (pps) {
    parts.push(1, (pps.length >> 8) & 0xff, pps.length & 0xff, ...pps);
  } else {
    parts.push(0);
  }
  return new Uint8Array(parts);
}

function makeCard(config) {
  const root = document.createElement("ha-card");
  const style = document.createElement("style");
  style.textContent = `
    .cam-title { padding: 8px 16px 0; font-weight: 600; font-size: 15px; }
    .cam-wrap { position: relative; width: 100%; padding: 8px 16px 16px; }
    .cam-canvas { width: 100%; aspect-ratio: 16/9; background: #000; border-radius: 8px; display: block; }
    .cam-overlay {
      position: absolute; inset: 0; display: flex; align-items: center;
      justify-content: center; color: #fff; font-size: 14px;
      background: rgba(0,0,0,0.6); border-radius: 8px; padding: 16px;
      text-align: center; cursor: pointer;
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
  wrap.appendChild(canvas);

  const overlay = document.createElement("div");
  overlay.className = "cam-overlay";
  overlay.textContent = "Connecting\u2026";
  wrap.appendChild(overlay);

  let decoder = null, ws = null, nalChunks = [];
  let started = false, disposed = false, decoderConfigured = false;
  let frameCount = 0, nalCount = 0, bytesReceived = 0;

  function showOverlay(msg) {
    overlay.innerHTML = msg;
    overlay.style.display = "flex";
  }

  function dispose() {
    disposed = true;
    if (ws) {
      ws.onclose = ws.onerror = ws.onmessage = null;
      if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)
        ws.close();
      ws = null;
    }
    if (decoder) { try { decoder.close(); } catch (_) {} decoder = null; }
    nalChunks = [];
    started = false;
    decoderConfigured = false;
    frameCount = 0;
    nalCount = 0;
    bytesReceived = 0;
    canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
  }

  root._j2card_dispose = dispose;

  function feedDecoder(nal) {
    if (!decoder) return;
    const data = stripStartCode(nal);
    if (data.length === 0) return;
    try {
      const frame = new VideoFrame(data, { timestamp: frameCount * 33333 });
      decoder.decode(frame);
      frame.close();
    } catch (_) {}
  }

  function configureDecoder() {
    if (decoderConfigured) return true;
    const { sps, pps } = findSpsPps(nalChunks);
    if (!sps) return false;
    const avcC = buildAvcC(sps, pps);
    const codecStr = "avc1." +
      sps[0].toString(16).padStart(2, "0") +
      sps[1].toString(16).padStart(2, "0") +
      sps[2].toString(16).padStart(2, "0");
    try {
      decoder = new VideoDecoder({
        output: (frame) => {
          if (disposed) { frame.close(); return; }
          canvas.getContext("2d").drawImage(frame, 0, 0, canvas.width, canvas.height);
          frame.close();
          frameCount++;
          if (frameCount === 1) overlay.style.display = "none";
        },
        error: (e) => { if (!disposed) showOverlay("Decode error: " + e); },
      });
      decoder.configure({ codec: codecStr, description: avcC });
      decoderConfigured = true;
      for (const nal of nalChunks) feedDecoder(nal);
      nalChunks = [];
      return true;
    } catch (e) {
      showOverlay("Decoder config failed: " + e.message);
      return false;
    }
  }

  function start() {
    if (started || disposed) return;
    if (typeof VideoDecoder === "undefined") {
      showOverlay("WebCodecs not available.<br>Use Chrome 107+ or Edge 107+.");
      return;
    }
    started = true;
    try {
      const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
      const wsUrl = wsProto + "//" + window.location.host + WS_PATH;
      showOverlay("Connecting to bridge\u2026");
      ws = new WebSocket(wsUrl);
      ws.binaryType = "arraybuffer";

      ws.onopen = () => {
        if (disposed) return;
        showOverlay("Connected. Waiting for stream\u2026");
      };

      ws.onmessage = (event) => {
        if (disposed) return;
        if (typeof event.data === "string") {
          const msg = JSON.parse(event.data);
          if (msg.type === "ready") showOverlay("Decoding\u2026");
          else if (msg.type === "error") {
            showOverlay("Error: " + msg.message + "<br>Click to retry.");
            started = false;
          }
          return;
        }
        const nal = new Uint8Array(event.data);
        nalCount++;
        bytesReceived += nal.length;
        if (!decoderConfigured) {
          nalChunks.push(nal);
          if (nalChunks.length >= 2) {
            if (!configureDecoder() && nalChunks.length > 100) {
              showOverlay("No SPS after 100 NALs.<br>Click to retry.");
              started = false;
            }
          }
        } else {
          feedDecoder(nal);
        }
      };

      ws.onerror = () => {
        if (!disposed) {
          showOverlay("WebSocket error.<br>Is the printer reachable?<br>Click to retry.");
          started = false;
        }
      };

      ws.onclose = (e) => {
        if (disposed) return;
        showOverlay("Disconnected (code " + e.code + ").<br>Click to reconnect.");
        started = false;
      };
    } catch (e) {
      showOverlay("Failed to start: " + e.message);
      started = false;
    }
  }

  root.addEventListener("click", () => {
    if (disposed) return;
    if (!started && !decoderConfigured) { dispose(); start(); }
  });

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
    this._render();
  }

  _render() {
    if (this.lastChild && this.lastChild._j2card_dispose)
      this.lastChild._j2card_dispose();
    this.replaceChildren(makeCard(this._config));
  }

  disconnectedCallback() {
    if (this.lastChild && this.lastChild._j2card_dispose)
      this.lastChild._j2card_dispose();
  }

  getCardSize() { return 3; }
}

if (!customElements.get("jupiter2-camera-card")) {
  customElements.define("jupiter2-camera-card", Jupiter2CameraCard);
}
console.info("[jupiter2-camera-card] registered — add a custom card of type 'jupiter2-camera-card'");
