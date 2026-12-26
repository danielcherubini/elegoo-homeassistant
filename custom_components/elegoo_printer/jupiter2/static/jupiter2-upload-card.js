/**
 * Jupiter 2 Upload Card
 * 
 * Custom Lovelace card for uploading files to Jupiter 2 printers.
 * Served by the elegoo_printer integration at /local/jupiter2-upload-card.js
 * 
 * Setup:
 * 1. Add HA Resource: Settings → Dashboards → Main Dashboard (⋮) → Resources
 *    → Add Resource → URL: /local/jupiter2-upload-card.js → Type: JavaScript Module
 * 2. Add card to Lovelace:
 *    type: custom:jupiter2-upload-card
 *    entry_id: "abc123..."  # From Settings → Devices & Services → Elegoo Printer → your J2
 * 
 * Usage:
 * - Enter file path (local to HA, e.g. /config/www/print.goo)
 * - Optional: filename override
 * - Optional: start print after upload
 * - Click Upload
 */

const J2_UPLOAD_CARD_TAG = "jupiter2-upload-card";

if (!customElements.get(J2_UPLOAD_CARD_TAG)) {
  class Jupiter2UploadCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._config = {};
    }

    setConfig(config) {
      if (!config.entry_id) {
        throw new Error("entry_id is required");
      }
      this._config = {
        ...config,
        printer_name: config.printer_name || "Jupiter 2",
      };
    }

    getCardSize() {
      return 4;
    }

    set hass(value) {
      this._hass = value;
      this._render();
    }

    _render() {
      if (!this._hass) return;

      this.shadowRoot.innerHTML = `
        <style>
          :host {
            display: block;
            padding: 16px;
          }
          ha-card {
            margin: 0;
          }
          .header {
            display: flex;
            align-items: center;
            gap: 8px;
            margin-bottom: 16px;
          }
          .header h3 {
            margin: 0;
            font-size: 16px;
            font-weight: 600;
          }
          .field {
            margin-bottom: 12px;
          }
          .field label {
            display: block;
            margin-bottom: 4px;
            font-size: 13px;
            color: var(--secondary-text-color);
          }
          .field input[type="text"] {
            width: 100%;
            padding: 8px 12px;
            border: 1px solid var(--divider-color);
            border-radius: 4px;
            font-size: 14px;
            box-sizing: border-box;
          }
          .field input[type="text"]:focus {
            outline: none;
            border-color: var(--primary-color);
          }
          .checkbox-row {
            display: flex;
            align-items: center;
            gap: 8px;
            margin-bottom: 16px;
          }
          .checkbox-row label {
            font-size: 14px;
            cursor: pointer;
          }
          .btn-row {
            display: flex;
            gap: 8px;
          }
          .btn {
            flex: 1;
            padding: 12px 16px;
            border: none;
            border-radius: 4px;
            font-size: 14px;
            font-weight: 500;
            cursor: pointer;
            transition: background 0.2s;
          }
          .btn-primary {
            background: var(--primary-color);
            color: white;
          }
          .btn-primary:hover {
            background: var(--primary-color, #03a9f4);
            filter: brightness(1.1);
          }
          .btn-primary:disabled {
            background: var(--divider-color);
            cursor: not-allowed;
          }
          .btn-secondary {
            background: var(--secondary-background-color);
            color: var(--primary-text-color);
          }
          .btn-secondary:hover {
            background: var(--divider-color);
          }
          .status {
            margin-top: 12px;
            padding: 8px 12px;
            border-radius: 4px;
            font-size: 13px;
            display: none;
          }
          .status-info {
            background: var(--primary-color);
            color: white;
            display: block;
          }
          .status-success {
            background: #4caf50;
            color: white;
            display: block;
          }
          .status-error {
            background: #f44336;
            color: white;
            display: block;
          }
          .progress {
            margin-top: 8px;
            height: 4px;
            background: var(--divider-color);
            border-radius: 2px;
            overflow: hidden;
            display: none;
          }
          .progress-bar {
            height: 100%;
            background: var(--primary-color);
            width: 0%;
            transition: width 0.3s;
          }
        </style>
        <ha-card>
          <div class="header">
            <ha-icon icon="mdi:cloud-upload"></ha-icon>
            <h3>Upload to ${this._config.printer_name}</h3>
          </div>
          
          <div class="field">
            <label for="file-path">File Path (on HA)</label>
            <input 
              type="text" 
              id="file-path" 
              placeholder="/config/www/print.goo"
              value="${this._lastFilePath || ''}"
            />
          </div>
          
          <div class="field">
            <label for="filename">Filename (optional)</label>
            <input 
              type="text" 
              id="filename" 
              placeholder="print.goo"
              value="${this._lastFilename || ''}"
            />
          </div>
          
          <div class="checkbox-row">
            <input 
              type="checkbox" 
              id="start-after"
              ${this._lastStartAfter ? "checked" : ""}
            />
            <label for="start-after">Start print after upload</label>
          </div>
          
          <div class="btn-row">
            <button class="btn btn-primary" id="upload-btn">Upload</button>
            <button class="btn btn-secondary" id="clear-btn">Clear</button>
          </div>
          
          <div class="progress" id="progress">
            <div class="progress-bar" id="progress-bar"></div>
          </div>
          
          <div class="status" id="status"></div>
        </ha-card>
      `;

      // Attach event listeners
      const uploadBtn = this.shadowRoot.getElementById("upload-btn");
      const clearBtn = this.shadowRoot.getElementById("clear-btn");
      const filePathInput = this.shadowRoot.getElementById("file-path");
      const filenameInput = this.shadowRoot.getElementById("filename");
      const startAfterCheckbox = this.shadowRoot.getElementById("start-after");

      // Persist last values
      filePathInput.addEventListener("change", () => {
        this._lastFilePath = filePathInput.value;
      });
      filenameInput.addEventListener("change", () => {
        this._lastFilename = filenameInput.value;
      });
      startAfterCheckbox.addEventListener("change", () => {
        this._lastStartAfter = startAfterCheckbox.checked;
      });

      uploadBtn.addEventListener("click", () => this._handleUpload());
      clearBtn.addEventListener("click", () => {
        filePathInput.value = "";
        filenameInput.value = "";
        startAfterCheckbox.checked = false;
        this._lastFilePath = "";
        this._lastFilename = "";
        this._lastStartAfter = false;
        this._showStatus("", "");
      });
    }

    async _handleUpload() {
      const filePath = this.shadowRoot.getElementById("file-path").value.trim();
      const filename = this.shadowRoot.getElementById("filename").value.trim();
      const startAfter = this.shadowRoot.getElementById("start-after").checked;
      const uploadBtn = this.shadowRoot.getElementById("upload-btn");
      const progress = this.shadowRoot.getElementById("progress");
      const progressBar = this.shadowRoot.getElementById("progress-bar");

      if (!filePath) {
        this._showStatus("Please enter a file path", "error");
        return;
      }

      // Disable button, show progress
      uploadBtn.disabled = true;
      progress.style.display = "block";
      progressBar.style.width = "0%";
      this._showStatus("Uploading...", "info");

      try {
        const data = {
          entry_id: this._config.entry_id,
          file_path: filePath,
          start: startAfter,
        };
        if (filename) {
          data.filename = filename;
        }

        // Call the service
        await this._hass.callService("elegoo_printer", "jupiter2_upload", data);

        this._showStatus("Upload complete!", "success");
        progressBar.style.width = "100%";
      } catch (err) {
        console.error("Upload failed:", err);
        this._showStatus(`Error: ${err.message}`, "error");
      } finally {
        uploadBtn.disabled = false;
        setTimeout(() => {
          progress.style.display = "none";
        }, 2000);
      }
    }

    _showStatus(message, type) {
      const statusEl = this.shadowRoot.getElementById("status");
      if (message) {
        statusEl.textContent = message;
        statusEl.className = `status status-${type}`;
      } else {
        statusEl.textContent = "";
        statusEl.className = "status";
      }
    }
  }

  customElements.define(J2_UPLOAD_CARD_TAG, Jupiter2UploadCard);
  console.info("[j2-upload-card v1] registered");
}
