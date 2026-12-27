/**
 * Lovelace card for the elegoo_printer.jupiter2_upload service.
 * type: custom:jupiter2-upload-card
 * entry_id: "your Jupiter 2 config entry ID"
 */
const J2_UPLOAD_CARD_TAG = "jupiter2-upload-card";
// Keep each request below Home Assistant's 100 MiB file upload limit.
const J2_PART_SIZE = 50 * 1024 * 1024;
// These responses mean Home Assistant rejected the call before dispatch.
const J2_REJECTED = new Set([
  "invalid_format", "not_found", "service_validation_error", "unauthorized", "unknown_command",
]);

if (!customElements.get(J2_UPLOAD_CARD_TAG)) {
  class Jupiter2UploadCard extends HTMLElement {
    constructor() {
      super();
      const root = this.attachShadow({ mode: "open" });
      root.innerHTML = `
        <style>
          :host { display: block; }
          ha-card { padding: 16px; }
          h3 {
            display: flex;
            align-items: center;
            gap: 8px;
            margin: 0 0 16px;
            font-size: 17px;
            font-weight: 500;
            overflow-wrap: anywhere;
          }
          fieldset {
            display: grid;
            gap: 14px;
            min-width: 0;
            padding: 0;
            margin: 0;
            border: 0;
          }
          label { display: block; font-size: 14px; }
          input, button {
            color: inherit;
            font: inherit;
            accent-color: var(--primary-color);
          }
          input[type=file], input[type=text] {
            display: block;
            width: 100%;
            min-width: 0;
            box-sizing: border-box;
            margin-top: 6px;
            background: transparent;
            border: 1px solid var(--divider-color);
            border-radius: 8px;
          }
          input[type=text] { padding: 11px 12px; }
          input[type=file] { padding: 4px; text-overflow: ellipsis; }
          input::placeholder { color: var(--secondary-text-color); }
          button, input::file-selector-button {
            border: 0;
            border-radius: 6px;
            padding: 9px 16px;
            background: var(--secondary-background-color);
            color: var(--primary-text-color);
            cursor: pointer;
            font: inherit;
            font-weight: 500;
          }
          input::file-selector-button { margin-inline-end: 10px; }
          button:disabled, fieldset:disabled { opacity: 0.6; cursor: default; }
          .row { display: flex; align-items: center; gap: 8px; }
          #upload-btn {
            flex: 1;
            color: var(--text-primary-color, white);
            background: var(--primary-color);
          }
          #status { overflow-wrap: anywhere; font-size: 14px; }
          #status:not(:empty) { margin-top: 12px; }
          .error { color: var(--error-color); }
          .success { color: var(--success-color); }
          progress {
            margin-top: 12px;
            width: 100%;
            height: 6px;
            accent-color: var(--primary-color);
          }
        </style>
        <ha-card>
          <h3><ha-icon icon="mdi:upload"></ha-icon><span id="title"></span></h3>
          <fieldset>
            <label>Print file
              <input type="file" id="file" accept=".goo,.ctb" />
            </label>
            <label>Filename on printer (optional)
              <input type="text" id="filename" placeholder="Use original filename" />
            </label>
            <label class="row">
              <input type="checkbox" id="start-after" />
              Start print after upload
            </label>
            <div class="row">
              <button type="button" id="upload-btn" disabled>Upload</button>
              <button type="button" id="clear-btn">Clear</button>
            </div>
          </fieldset>
          <progress hidden aria-label="Uploading print file"></progress>
          <div id="status" role="status"></div>
        </ha-card>
      `;

      this._fields = root.querySelector("fieldset");
      this._file = root.getElementById("file");
      this._filename = root.getElementById("filename");
      this._start = root.getElementById("start-after");
      this._upload = root.getElementById("upload-btn");
      this._progress = root.querySelector("progress");
      this._status = root.getElementById("status");
      this._file.addEventListener("change", () => this._selectionChanged());
      this._upload.addEventListener("click", () => this._handleUpload());
      root.getElementById("clear-btn").addEventListener("click", () => {
        this._file.value = "";
        this._selectionChanged();
      });
    }

    setConfig(config) {
      if (!config.entry_id) throw new Error("entry_id is required");
      this._entryId = config.entry_id;
      this.shadowRoot.getElementById("title").textContent =
        "Upload to " + (config.printer_name || "Jupiter 2");
    }

    set hass(value) {
      // Replacing the file input on a state update would lose the selection.
      this._hass = value;
    }

    getCardSize() {
      return 6;
    }

    _selectionChanged() {
      const file = this._file.files[0];
      this._filename.value = "";
      this._filename.placeholder = file?.name || "Use original filename";
      this._start.checked = false;
      this._upload.disabled = !file?.size;
      this._showStatus(file && !file.size ? "The selected file is empty." : "", "error");
    }

    async _uploadPart(file, offset) {
      const body = new FormData();
      body.append("file", file.slice(offset, offset + J2_PART_SIZE), file.name);
      const result = await this._hass.fetchWithAuth("/api/file_upload", {
        method: "POST",
        body,
      });
      if (!result.ok) {
        throw new Error("Home Assistant rejected the upload (HTTP " + result.status + ").");
      }
      const { file_id } = await result.json();
      if (!file_id) throw new Error("Home Assistant did not return a file ID.");
      return file_id;
    }

    async _handleUpload() {
      const file = this._file.files[0];
      if (!file?.size || this._fields.disabled) return;

      const entryId = this._entryId;
      const filename = this._filename.value.trim() || file.name;
      const start = this._start.checked;
      const count = Math.ceil(file.size / J2_PART_SIZE);
      const ids = [];
      this._fields.disabled = true;
      this._progress.hidden = false;
      try {
        for (let i = 0; i < count; i++) {
          const part = count > 1 ? " (part " + (i + 1) + " of " + count + ")" : "";
          this._showStatus("Uploading to Home Assistant" + part + "…");
          ids.push(await this._uploadPart(file, i * J2_PART_SIZE));
        }

        this._showStatus("Sending " + filename + " to the printer…");
        const { response } = await this._hass.callWS({
          type: "call_service",
          domain: "elegoo_printer",
          service: "jupiter2_upload",
          service_data: {
            entry_id: entryId,
            file: ids.length === 1 ? ids[0] : ids,
            file_size: file.size,
            filename,
            start,
          },
          return_response: true,
        });
        if (!response?.success) {
          throw new Error(response?.error || "The printer did not confirm the upload.");
        }
        this._file.value = "";
        this._selectionChanged();
        this._showStatus(response.message || "Upload complete.", "success");
      } catch (err) {
        this._showStatus(err?.message || "Upload failed.", "error");
        // On a lost WebSocket connection the printer may still be receiving
        // the file. Only delete parts we know the service did not take over.
        if (ids.length < count || J2_REJECTED.has(err?.code)) {
          await Promise.allSettled(ids.map((file_id) =>
            this._hass.callApi("DELETE", "file_upload", { file_id })
          ));
        }
      } finally {
        this._fields.disabled = false;
        this._progress.hidden = true;
      }
    }

    _showStatus(message, type = "") {
      this._status.textContent = message;
      this._status.className = type;
    }
  }

  customElements.define(J2_UPLOAD_CARD_TAG, Jupiter2UploadCard);
}
