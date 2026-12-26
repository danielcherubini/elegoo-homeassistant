// Home Assistant mounts this control in the Chamber Snapshot entity dialog.
const SNAPSHOT_TAG = "elegoo-jupiter2-snapshot";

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
            aspect-ratio: 16 / 9;
            border-radius: 10px;
            overflow: hidden;
            background: var(--secondary-background-color);
            color: var(--secondary-text-color);
          }
          img {
            display: block;
            width: 100%;
            max-height: var(--more-info-media-max-height, 60vh);
            object-fit: contain;
          }
          footer { display: flex; gap: 12px; align-items: center; margin-top: 8px; }
          #status { flex: 1; font-size: 14px; color: var(--secondary-text-color); }
          #status.error { color: var(--error-color); }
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
          button:disabled { opacity: 0.5; cursor: wait; }
          button:hover:enabled { background: var(--divider-color); }
        </style>
        <div id="frame"><ha-icon icon="mdi:camera-outline"></ha-icon></div>
        <footer>
          <span id="status" role="status"></span>
          <button type="button" title="Refresh snapshot" aria-label="Refresh snapshot">
            <ha-icon icon="mdi:refresh"></ha-icon>
          </button>
        </footer>
      `;
      this._frame = root.getElementById("frame");
      this._placeholder = this._frame.firstElementChild;
      this._status = root.getElementById("status");
      this._button = root.querySelector("button");
      this._button.addEventListener("click", () => this._capture());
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
      this._frame.replaceChildren(this._placeholder);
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
