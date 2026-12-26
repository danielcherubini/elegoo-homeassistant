// Home Assistant mounts this control in the Chamber Snapshot entity dialog.
const SNAPSHOT_TAG = "elegoo-jupiter2-snapshot";
const MAX_ZOOM = 4;
const ZOOM_STEP = 0.5;
const CENTER = { x: 0, y: 0 };

if (!customElements.get(SNAPSHOT_TAG)) {
  class JupiterChamberSnapshot extends HTMLElement {
    constructor() {
      super();
      const root = this.attachShadow({ mode: "open" });
      root.innerHTML = `
        <style>
          :host { display: block; }
          #frame {
            display: grid;
            place-items: center;
            position: relative;
            margin-inline: auto;
            aspect-ratio: var(--ratio, 16 / 9);
            max-width: calc(var(--more-info-media-max-height, 60vh) * var(--ratio, 1.7778));
            border-radius: 10px;
            overflow: hidden;
            background: var(--secondary-background-color);
            color: var(--secondary-text-color);
          }
          #frame.ready { touch-action: none; user-select: none; }
          #frame.zoomed { cursor: grab; }
          #frame.zoomed:active { cursor: grabbing; }
          img {
            position: absolute;
            inset: 0;
            width: 100%;
            height: 100%;
            pointer-events: none;
          }
          footer, #tools, #zoom { display: flex; align-items: center; }
          footer { gap: 8px; flex-wrap: wrap; margin-top: 8px; }
          #status { flex: 1 1 155px; font-size: 14px; color: var(--secondary-text-color); }
          #status.error { color: var(--error-color); }
          #tools { flex: 1 0 auto; gap: 8px; justify-content: space-between; }
          #zoom { border-radius: 22px; background: var(--secondary-background-color); }
          button {
            display: grid;
            place-items: center;
            width: 44px;
            height: 44px;
            border: 0;
            border-radius: 50%;
            color: var(--primary-color);
            background: var(--secondary-background-color);
            cursor: pointer;
          }
          #reset {
            width: 60px;
            font: inherit;
            font-size: 14px;
            font-variant-numeric: tabular-nums;
            border-radius: 8px;
          }
          button:disabled { opacity: 0.5; cursor: default; }
          #native { margin-inline-end: auto; font: inherit; font-size: 14px; }
          #native[hidden] { display: none; }
          #native[aria-pressed="true"] {
            color: var(--text-primary-color);
            background: var(--primary-color);
          }
          #refresh:disabled { cursor: wait; }
          button:hover:enabled { background: var(--divider-color); }
        </style>
        <div id="frame"><ha-icon icon="mdi:camera-outline"></ha-icon></div>
        <footer>
          <span id="status" role="status"></span>
          <div id="tools">
            <div id="zoom" role="group" aria-label="Snapshot zoom">
              <button id="out" type="button" title="Zoom out" aria-label="Zoom out" disabled>
                <ha-icon icon="mdi:minus"></ha-icon>
              </button>
              <button id="reset" type="button" title="Reset zoom" aria-label="Reset zoom" disabled>100%</button>
              <button id="in" type="button" title="Zoom in" aria-label="Zoom in" disabled>
                <ha-icon icon="mdi:plus"></ha-icon>
              </button>
            </div>
            <button id="native" type="button" title="Show actual pixels (1:1)"
                    aria-label="Actual pixels (1:1)" aria-pressed="false" hidden>1:1</button>
            <button id="refresh" type="button" title="Refresh snapshot" aria-label="Refresh snapshot">
              <ha-icon icon="mdi:refresh"></ha-icon>
            </button>
          </div>
        </footer>
      `;
      this._frame = root.getElementById("frame");
      this._placeholder = this._frame.firstElementChild;
      this._status = root.getElementById("status");
      this._button = root.getElementById("refresh");
      this._button.addEventListener("click", () => this._capture());
      this._zoomIn = root.getElementById("in");
      this._zoomOut = root.getElementById("out");
      this._resetZoom = root.getElementById("reset");
      this._native = root.getElementById("native");
      this._native.addEventListener("click", () => {
        this._setView(this._zoom === this._nativeZoom ? 1 : this._nativeZoom);
      });
      this._resize = new ResizeObserver(() => this._updateSize());
      this._zoomIn.addEventListener("click", () => this._setView(this._zoom + ZOOM_STEP));
      this._zoomOut.addEventListener("click", () => this._setView(this._zoom - ZOOM_STEP));
      this._resetZoom.addEventListener("click", () => this._setView(1));
      this._pointers = new Map();
      this._frame.addEventListener("pointerdown", (event) => {
        if (!this._url || event.button !== 0 || this._pointers.size >= 2) return;
        this._frame.setPointerCapture(event.pointerId);
        this._pointers.set(event.pointerId, event);
      });
      this._frame.addEventListener("pointermove", (event) => this._move(event));
      this._frame.addEventListener("lostpointercapture", (event) => {
        this._pointers.delete(event.pointerId);
      });
      this._frame.addEventListener("wheel", (event) => {
        if (!this._url || !event.deltaY) return;
        event.preventDefault();
        const factor = event.deltaMode === 0 ? 0.002 : 0.1;
        this._setView(this._zoom * Math.exp(-event.deltaY * factor), this._point(event));
      }, { passive: false });
    }

    connectedCallback() {
      // A dialog opened while the module was loading can already have
      // properties on the element. Route those values through the setters.
      for (const name of ["hass", "stateObj"]) {
        if (Object.hasOwn(this, name)) {
          const value = this[name];
          delete this[name];
          this[name] = value;
        }
      }
      this._open();
    }

    disconnectedCallback() {
      this._reset();
    }

    set hass(value) {
      this._hass = value;
      this._open();
    }

    set stateObj(value) {
      this._state = value;
      this._open();
    }

    _open() {
      const id = this._state?.entity_id;
      // HA passes fresh state objects on ordinary updates, including the
      // timestamp change caused by this capture. Only capture once per open.
      if (!this.isConnected || !this._hass || !id || id === this._entityId) return;
      this._reset();
      this._entityId = id;
      this._capture();
    }

    _reset() {
      this._request?.abort();
      this._request = null;
      this._entityId = null;
      if (this._url) URL.revokeObjectURL(this._url);
      this._url = null;
      this._resize.disconnect();
      this._nativeZoom = null;
      this._native.hidden = true;
      this._pointers.clear();
      this._zoom = 1;
      this._offset = CENTER;
      this._frame.className = "";
      this._frame.style.removeProperty("--ratio");
      this._frame.replaceChildren(this._placeholder);
      this._setView(1);
    }

    _updateSize() {
      if (!this._url) return;
      const wasNative = this._zoom === this._nativeZoom;
      const width = this._frame.getBoundingClientRect().width * window.devicePixelRatio;
      const scale = this._frame.firstElementChild.naturalWidth / width;
      this._nativeZoom = scale > 1 && scale <= MAX_ZOOM ? scale : null;
      this._native.hidden = this._nativeZoom === null;
      this._setView(wasNative && this._nativeZoom ? this._nativeZoom : this._zoom);
    }

    // Use fractions of the image dimensions, with the origin at its center.
    // The same offsets work when the dialog resizes or the frame is replaced.
    _point(first, second = first) {
      const rect = this._frame.getBoundingClientRect();
      return {
        x: ((first.clientX + second.clientX) / 2 - rect.left) / rect.width - 0.5,
        y: ((first.clientY + second.clientY) / 2 - rect.top) / rect.height - 0.5,
        distance: Math.hypot(first.clientX - second.clientX, first.clientY - second.clientY),
      };
    }

    _move(event) {
      if (!this._pointers.has(event.pointerId)) return;
      const start = this._point(...this._pointers.values());
      this._pointers.set(event.pointerId, event);
      const end = this._point(...this._pointers.values());
      const factor = start.distance ? end.distance / start.distance : 1;
      this._setView(this._zoom * factor, start, end);
    }

    _setView(scale, from = CENTER, to = from) {
      const zoom = Math.min(MAX_ZOOM, Math.max(1, scale));
      const ratio = zoom / this._zoom;
      // Keep the point under the pointer stationary while zooming. Stop at
      // the photo edges so dragging cannot expose empty space.
      const limit = (zoom - 1) / 2;
      const clamp = (value) => Math.max(-limit, Math.min(limit, value));
      const x = clamp(to.x + (this._offset.x - from.x) * ratio);
      const y = clamp(to.y + (this._offset.y - from.y) * ratio);
      this._offset = { x, y };
      this._zoom = zoom;
      this._zoomIn.disabled = !this._url || zoom === MAX_ZOOM;
      this._zoomOut.disabled = this._resetZoom.disabled = zoom === 1;
      this._resetZoom.textContent = Math.round(zoom * 100) + "%";
      this._frame.classList.toggle("zoomed", zoom > 1);
      const native = zoom === this._nativeZoom;
      this._native.setAttribute("aria-pressed", String(native));
      if (!this._url) return;
      const image = this._frame.firstElementChild;
      if (native) {
        // Align the original pixels to the display grid. Even half a pixel
        // of translation can blur fine lines after dragging.
        const dpr = window.devicePixelRatio;
        const rect = this._frame.getBoundingClientRect();
        const left = Math.round((0.5 + x) * rect.width * dpr - image.naturalWidth / 2);
        const top = Math.round((0.5 + y) * rect.height * dpr - image.naturalHeight / 2);
        image.style.width = `${image.naturalWidth / dpr}px`;
        image.style.height = `${image.naturalHeight / dpr}px`;
        image.style.transform = `translate(${left / dpr}px, ${top / dpr}px)`;
      } else {
        image.style.width = "";
        image.style.height = "";
        image.style.transform = `translate(${x * 100}%, ${y * 100}%) scale(${zoom})`;
      }
    }

    async _capture() {
      if (this._request || !this._entityId) return;
      const entityId = this._entityId;
      const request = new AbortController();
      this._request = request;
      this._button.disabled = true;
      this._status.className = "";
      this._status.textContent = "Taking snapshot…";
      let url;
      try {
        await this._hass.callWS({
          type: "call_service",
          domain: "homeassistant",
          service: "update_entity",
          service_data: { entity_id: entityId },
        });
        if (request.signal.aborted) return;
        const response = await this._hass.fetchWithAuth(
          "/api/image_proxy/" + encodeURIComponent(entityId),
          { cache: "no-store", signal: request.signal }
        );
        if (!response.ok) throw new Error("Snapshot unavailable");
        const image = new Image();
        image.alt = this._state.attributes?.friendly_name || "Chamber snapshot";
        url = URL.createObjectURL(await response.blob());
        image.src = url;
        await image.decode();
        if (request.signal.aborted) return;

        this._frame.replaceChildren(image);
        if (this._url) URL.revokeObjectURL(this._url);
        this._url = url;
        url = null;
        this._frame.style.setProperty("--ratio", image.naturalWidth / image.naturalHeight);
        this._frame.classList.add("ready");
        this._updateSize();
        this._resize.observe(this._frame);
        this._status.textContent = "Captured " + new Date().toLocaleTimeString();
        this.dispatchEvent(new CustomEvent("media-size-changed", {
          bubbles: true, composed: true,
          detail: {
            aspectRatio: image.naturalWidth / image.naturalHeight,
            naturalWidth: image.naturalWidth,
          },
        }));
      } catch {
        if (request.signal.aborted) return;
        this._status.className = "error";
        this._status.textContent = this._url
          ? "Refresh failed. Showing the previous snapshot."
          : "Snapshot unavailable. Check the chamber camera and try again.";
      } finally {
        if (url) URL.revokeObjectURL(url);
        if (this._request === request) {
          this._request = null;
          this._button.disabled = false;
        }
      }
    }
  }

  customElements.define(SNAPSHOT_TAG, JupiterChamberSnapshot);
}
