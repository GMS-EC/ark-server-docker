// ARK Server Manager File Manager Script (Chunked 4 MB Uploads + Async File Jobs)
const Files = {
  CHUNK_SIZE: 4 * 1024 * 1024, // 4 MB nominal chunk (backend max 8 MB)
  MAX_CHUNK_RETRIES: 4,
  RETRY_BASE_DELAY_MS: 250,
  JOB_POLL_INTERVAL_MS: 1500,

  currentPath: '',
  activeEditingPath: '',
  activeRenamePath: '',
  activeInstanceId: null,
  initialized: false,
  selectedPaths: new Set(),

  uploadState: null,
  uploadAbortController: null,
  jobPollTimer: null,
  lastJobStatus: 'idle',
  lastJobSnapshot: null,

  init() {
    if (this.initialized) return;
    this.initialized = true;
    this.activeInstanceId = this.getInstanceId();

    // Global listener: close context menu on click outside
    window.addEventListener('click', (e) => {
      if (!e.target || typeof e.target.closest !== 'function' || !e.target.closest('#file-context-menu')) {
        this.hideContextMenu();
      }
    });

    // Close context menu and modals on Escape
    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        this.hideContextMenu();
        this.closeRenameModal();
        this.closeCreateFileModal();
      }
      // Ctrl+S / Cmd+S inside editor
      if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
        const modal = document.getElementById('file-editor-modal');
        if (modal && (modal.classList.contains('open') || modal.style.display === 'block' || modal.style.display === 'flex')) {
          e.preventDefault();
          this.saveCurrentFile();
        }
      }
    });

    // Close context menu on page scroll
    window.addEventListener('scroll', () => {
      this.hideContextMenu();
    }, true);

    // Background right-click on the table
    const table = document.getElementById('file-manager-table');
    if (table) {
      table.addEventListener('contextmenu', (e) => {
        if (e.target && typeof e.target.closest === 'function' && e.target.closest('.file-row')) return;
        this.showContextMenu(e, null);
      });
    }

    // Reconnect automatically if an async file job is already running for this instance
    this.checkAndReconnectJob();

    // Repaint dynamic upload/job widgets when language changes (no extra fetch)
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('ark:language_changed', () => {
        if (this.uploadState) this.renderUploadWidget(this.uploadState);
        if (this.lastJobSnapshot) this.renderJobWidget(this.lastJobSnapshot);
      });
    }
  },

  t(key, vars, fallback) {
    if (typeof window !== 'undefined' && window.I18n && typeof window.I18n.t === 'function') {
      try {
        return window.I18n.t(key, vars, fallback);
      } catch (_) {}
    }
    return fallback !== undefined ? fallback : key;
  },

  getInstanceId() {
    if (typeof window !== 'undefined' && window.App && typeof window.App.getInstanceId === 'function') {
      try {
        const fromApp = window.App.getInstanceId();
        if (typeof fromApp === 'string' && fromApp.trim()) return fromApp.trim();
      } catch (_) {}
    }
    if (typeof document !== 'undefined') {
      const shell = document.getElementById('app-shell');
      const attr = shell ? shell.getAttribute('data-active-instance') : null;
      if (attr && attr.trim()) return attr.trim();
    }
    return 'main';
  },

  buildHeaders(extraHeaders) {
    const headers = Object.assign({}, extraHeaders || {});
    headers['X-Ark-Instance'] = this.getInstanceId();
    return headers;
  },

  handleInstanceChangeIfNeeded() {
    const nextInstance = this.getInstanceId();
    if (this.activeInstanceId !== nextInstance) {
      this.activeInstanceId = nextInstance;
      this.stopJobPolling();
      this.lastJobStatus = 'idle';
      this.lastJobSnapshot = null;
      this.selectedPaths.clear();
      this.updateBulkToolbar();
      this.renderJobWidget(null);
      this.checkAndReconnectJob();
    }
  },

  notify(msg, type = 'info') {
    if (typeof window !== 'undefined' && window.App && typeof window.App.showToast === 'function') {
      window.App.showToast(msg, type);
    } else if (typeof App !== 'undefined' && App.showToast) {
      App.showToast(msg, type);
    } else if (typeof showToast === 'function') {
      showToast(msg, type);
    } else if (typeof console !== 'undefined' && console.log) {
      console.log(`[${type}] ${msg}`);
    }
  },

  async confirmDialog(options) {
    if (typeof window !== 'undefined' && window.App && typeof window.App.confirm === 'function') {
      return await window.App.confirm(options);
    }
    if (typeof App !== 'undefined' && App.confirm) {
      return await App.confirm(options);
    }
    const message = typeof options === 'string' ? options : (options.message || '¿Confirmar?');
    return typeof window !== 'undefined' && typeof window.confirm === 'function' ? window.confirm(message) : true;
  },

  async promptDialog(options) {
    if (typeof window !== 'undefined' && window.App && typeof window.App.prompt === 'function') {
      return await window.App.prompt(options);
    }
    if (typeof App !== 'undefined' && App.prompt) {
      return await App.prompt(options);
    }
    const message = typeof options === 'string' ? options : (options.message || 'Ingresa valor:');
    const defaultVal = typeof options === 'object' ? (options.defaultValue || '') : '';
    return typeof window !== 'undefined' && typeof window.prompt === 'function' ? window.prompt(message, defaultVal) : null;
  },

  generateUploadId() {
    let raw = '';
    const cryptoObj = (typeof window !== 'undefined' && window.crypto) ? window.crypto : (typeof globalThis !== 'undefined' ? globalThis.crypto : null);
    if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
      raw = `upl_${cryptoObj.randomUUID().replace(/-/g, '')}`;
    } else if (cryptoObj && typeof cryptoObj.getRandomValues === 'function') {
      const bytes = new Uint8Array(16);
      cryptoObj.getRandomValues(bytes);
      raw = 'upl_' + Array.from(bytes).map(b => b.toString(16).padStart(2, '0')).join('');
    } else {
      raw = `upl_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 14)}`;
    }
    const sanitized = raw.replace(/[^A-Za-z0-9_-]/g, '').slice(0, 64);
    if (sanitized.length >= 8) return sanitized;
    return `${sanitized}00000000`.slice(0, 12);
  },

  sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  },

  formatSpeed(bytesPerSec) {
    if (!Number.isFinite(bytesPerSec) || bytesPerSec <= 0) return '0 B/s';
    if (bytesPerSec >= 1024 * 1024) {
      return `${(bytesPerSec / (1024 * 1024)).toFixed(2)} MB/s`;
    }
    if (bytesPerSec >= 1024) {
      return `${(bytesPerSec / 1024).toFixed(1)} KB/s`;
    }
    return `${Math.round(bytesPerSec)} B/s`;
  },

  formatEta(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return '--';
    const total = Math.ceil(seconds);
    if (total < 60) return `${total}s`;
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    if (mins < 60) return `${mins}m ${String(secs).padStart(2, '0')}s`;
    const hours = Math.floor(mins / 60);
    const remMins = mins % 60;
    return `${hours}h ${String(remMins).padStart(2, '0')}m`;
  },

  updateActivityPanelVisibility() {
    const panel = document.getElementById('files-activity-panel');
    if (!panel) return;
    const uploadWidget = document.getElementById('files-upload-widget');
    const jobWidget = document.getElementById('files-job-widget');
    const showUpload = Boolean(uploadWidget && uploadWidget.style.display !== 'none');
    const showJob = Boolean(jobWidget && jobWidget.style.display !== 'none');
    panel.style.display = (showUpload || showJob) ? 'flex' : 'none';
  },

  renderUploadWidget(state) {
    const widget = document.getElementById('files-upload-widget');
    if (!widget) return;

    if (!state) {
      widget.style.display = 'none';
      this.updateActivityPanelVisibility();
      return;
    }

    widget.style.display = 'flex';
    const fileEl = document.getElementById('files-upload-filename');
    const statusEl = document.getElementById('files-upload-status');
    const barEl = document.getElementById('files-upload-progress-bar');
    const pctEl = document.getElementById('files-upload-percent');
    const bytesEl = document.getElementById('files-upload-bytes');
    const speedEl = document.getElementById('files-upload-speed');
    const etaEl = document.getElementById('files-upload-eta');
    const cancelBtn = document.getElementById('files-upload-cancel-btn');

    const pct = Math.max(0, Math.min(100, Number(state.percent) || 0));
    const statusTextMap = {
      uploading: this.t('files.upload_status_uploading', null, 'Subiendo'),
      retrying: this.t('files.upload_status_retrying', null, 'Reintentando'),
      completed: this.t('files.upload_status_completed', null, 'Completado'),
      cancelled: this.t('files.upload_status_cancelled', null, 'Cancelado'),
      error: this.t('files.upload_status_error', null, 'Error')
    };

    if (fileEl) fileEl.textContent = state.filename || '';
    if (statusEl) {
      let label = statusTextMap[state.status] || state.status || 'Subiendo';
      if (state.status === 'retrying' && state.retries > 0) {
        label += ` (${state.retries}/${this.MAX_CHUNK_RETRIES})`;
      }
      statusEl.textContent = label;
      statusEl.className = `files-progress-badge is-${state.status || 'uploading'}`;
    }
    if (barEl) {
      barEl.style.width = `${pct.toFixed(1)}%`;
      barEl.className = `files-progress-fill is-${state.status || 'uploading'}`;
    }
    if (pctEl) pctEl.textContent = `${pct.toFixed(1)}%`;
    if (bytesEl) bytesEl.textContent = `${this.formatBytes(state.bytesSent || 0)} / ${this.formatBytes(state.totalSize || 0)}`;
    if (speedEl) speedEl.textContent = this.formatSpeed(state.speedBps || 0);
    if (etaEl) etaEl.textContent = `ETA: ${state.status === 'completed' ? '0s' : this.formatEta(state.etaSeconds)}`;
    if (cancelBtn) {
      const canCancel = state.active && (state.status === 'uploading' || state.status === 'retrying');
      cancelBtn.style.display = canCancel ? 'inline-flex' : 'none';
      cancelBtn.disabled = !canCancel;
    }

    const errEl = document.getElementById('files-upload-error');
    if (errEl) {
      if (state.error) {
        errEl.textContent = state.error;
        errEl.style.display = 'block';
      } else {
        errEl.textContent = '';
        errEl.style.display = 'none';
      }
    }

    this.updateActivityPanelVisibility();
  },

  renderJobWidget(job) {
    const widget = document.getElementById('files-job-widget');
    if (!widget) return;

    if (!job || (!job.is_running && (!job.status || job.status === 'idle'))) {
      widget.style.display = 'none';
      this.updateActivityPanelVisibility();
      return;
    }

    widget.style.display = 'flex';
    const titleEl = document.getElementById('files-job-title');
    const stageEl = document.getElementById('files-job-stage');
    const badgeEl = document.getElementById('files-job-status-badge');
    const barEl = document.getElementById('files-job-progress-bar');
    const pctEl = document.getElementById('files-job-percent');
    const targetEl = document.getElementById('files-job-target');
    const etaEl = document.getElementById('files-job-eta');
    const errEl = document.getElementById('files-job-error');

    const actionLabels = {
      unzip: this.t('files.job_action_unzip', null, 'Extrayendo ZIP'),
      compress: this.t('files.job_action_compress', null, 'Comprimiendo a ZIP'),
      'bulk-compress': this.t('files.job_action_bulk_compress', null, 'Compresión múltiple')
    };
    const statusLabels = {
      running: this.t('files.job_status_running', null, 'En curso'),
      completed: this.t('files.job_status_completed', null, 'Completado'),
      failed: this.t('files.job_status_failed', null, 'Fallido')
    };

    const status = job.is_running ? 'running' : (job.status || 'idle');
    const pct = Math.max(0, Math.min(100, Number(job.percent) || 0));

    if (titleEl) {
      titleEl.textContent = actionLabels[job.action] || job.op || this.t('files.job_title_default', null, 'Tarea de archivos');
    }
    if (stageEl) {
      stageEl.textContent = job.stage || '';
    }
    if (badgeEl) {
      badgeEl.textContent = statusLabels[status] || status;
      badgeEl.className = `files-progress-badge is-${status}`;
    }
    if (barEl) {
      barEl.style.width = `${pct.toFixed(1)}%`;
      barEl.className = `files-progress-fill is-${status}`;
    }
    if (pctEl) pctEl.textContent = `${pct.toFixed(1)}%`;
    if (targetEl) targetEl.textContent = job.target || '';
    if (etaEl) etaEl.textContent = `ETA: ${status === 'completed' ? '0s' : this.formatEta(job.eta_seconds)}`;
    if (errEl) {
      if (job.error) {
        errEl.textContent = String(job.error);
        errEl.style.display = 'block';
      } else {
        errEl.textContent = '';
        errEl.style.display = 'none';
      }
    }

    this.updateActivityPanelVisibility();
  },

  startJobPolling() {
    if (this.jobPollTimer) return;
    this.jobPollTimer = setInterval(() => {
      this.pollJobStatus();
    }, this.JOB_POLL_INTERVAL_MS);
  },

  stopJobPolling() {
    if (this.jobPollTimer) {
      clearInterval(this.jobPollTimer);
      this.jobPollTimer = null;
    }
  },

  async checkAndReconnectJob() {
    return await this.pollJobStatus();
  },

  async pollJobStatus() {
    try {
      const res = await fetch('/api/files/jobs/status', {
        headers: this.buildHeaders()
      });
      if (!res.ok) return null;
      const data = await res.json();
      const prevStatus = this.lastJobStatus;
      const isRunning = Boolean(data.is_running || data.status === 'running');
      const nextStatus = isRunning ? 'running' : (data.status || 'idle');

      this.lastJobSnapshot = data;
      this.lastJobStatus = nextStatus;

      if (isRunning) {
        this.renderJobWidget(data);
        this.startJobPolling();
      } else if (nextStatus === 'completed') {
        this.stopJobPolling();
        this.renderJobWidget(data);
        if (prevStatus === 'running') {
          this.notify(this.t('files.job_done', null, 'Tarea de archivos completada.'), 'success');
          await this.loadDirectory(this.currentPath, true);
        }
      } else if (nextStatus === 'failed') {
        this.stopJobPolling();
        this.renderJobWidget(data);
        if (prevStatus === 'running') {
          this.notify(String(data.error || this.t('files.job_failed', null, 'La tarea de archivos falló.')), 'danger');
        }
      } else {
        this.stopJobPolling();
        this.renderJobWidget(null);
      }
      return data;
    } catch (_) {
      return null;
    }
  },

  updateBulkToolbar() {
    const btn = document.getElementById('btn-files-bulk-compress');
    const countEl = document.getElementById('files-selected-count');
    const count = this.selectedPaths.size;
    if (countEl) countEl.textContent = String(count);
    if (btn) {
      btn.disabled = count === 0;
      btn.style.display = count > 0 ? 'inline-flex' : 'none';
    }
  },

  async loadDirectory(path = '', skipJobCheck = false) {
    this.handleInstanceChangeIfNeeded();
    this.currentPath = path;
    this.selectedPaths.clear();
    this.updateBulkToolbar();

    const tbody = document.getElementById('files-table-body');
    if (!tbody) return;

    tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; padding:20px; color:var(--text-dim);">Cargando archivos...</td></tr>';
    this.updateBreadcrumbs(path);
    this.hideContextMenu();

    try {
      const res = await fetch(`/api/files/list?path=${encodeURIComponent(path)}`, {
        headers: this.buildHeaders()
      });
      if (!res.ok) {
        let errMsg = "No se pudo cargar el directorio";
        try {
          const errJson = await res.json();
          if (errJson.detail) errMsg = errJson.detail;
        } catch (_) {}
        throw new Error(errMsg);
      }
      const data = await res.json();
      this.renderFileList(data.items || []);
    } catch (e) {
      tbody.innerHTML = '';
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.setAttribute('colspan', '4');
      td.style.cssText = 'text-align:center; padding:20px; color:var(--status-danger);';
      td.textContent = e && e.message ? e.message : 'Error al cargar directorio';
      tr.appendChild(td);
      tbody.appendChild(tr);
    }

    if (!skipJobCheck) {
      this.checkAndReconnectJob();
    }
  },

  updateBreadcrumbs(path) {
    const container = document.getElementById('file-breadcrumbs');
    if (!container) return;

    container.innerHTML = '';
    const rootCrumb = document.createElement('span');
    rootCrumb.className = 'crumb-item';
    rootCrumb.textContent = '/ark-server';
    rootCrumb.addEventListener('click', () => this.loadDirectory(''));
    container.appendChild(rootCrumb);

    if (!path) return;

    const parts = path.split('/').filter(p => p.length > 0);
    let accum = '';
    parts.forEach(p => {
      accum += (accum ? '/' : '') + p;
      const thisPath = accum;

      const sep = document.createElement('span');
      sep.className = 'crumb-sep';
      sep.textContent = ' / ';
      container.appendChild(sep);

      const item = document.createElement('span');
      item.className = 'crumb-item';
      item.textContent = p;
      item.addEventListener('click', () => this.loadDirectory(thisPath));
      container.appendChild(item);
    });
  },

  buildFolderZipUrl(folderPath) {
    return `/api/files/download?path=${encodeURIComponent(folderPath || '')}`;
  },

  renderFileList(items) {
    const tbody = document.getElementById('files-table-body');
    if (!tbody) return;

    if (!Array.isArray(items) || items.length === 0) {
      tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; padding:24px; color:var(--text-dim);">La carpeta está vacía. Haz clic derecho para crear archivos.</td></tr>';
      return;
    }

    tbody.innerHTML = '';

    // If inside a subfolder, add '..' parent directory row
    if (this.currentPath) {
      const parentRow = document.createElement('tr');
      parentRow.className = 'file-row';
      parentRow.setAttribute('data-name', '..');
      parentRow.innerHTML = `
        <td colspan="4">
          <div class="file-name-cell">
            <span class="file-icon" style="display:inline-flex; align-items:center;">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#f59e0b" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
            </span>
            <span>.. (Subir un nivel)</span>
          </div>
        </td>
      `;
      const parentCell = parentRow.querySelector('.file-name-cell');
      if (parentCell) {
        parentCell.addEventListener('click', () => {
          const parts = this.currentPath.split('/');
          parts.pop();
          this.loadDirectory(parts.join('/'));
        });
      }
      parentRow.addEventListener('contextmenu', (e) => {
        this.showContextMenu(e, null);
      });
      tbody.appendChild(parentRow);
    }

    items.forEach(item => {
      const row = document.createElement('tr');
      row.className = 'file-row';
      row.setAttribute('data-name', item.name || '');

      const iconSvg = item.is_dir
        ? `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#f59e0b" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>`
        : this.getFileIcon(item.extension);
      const formattedSize = item.is_dir ? '-' : this.formatBytes(item.size);
      const formattedDate = item.modified ? new Date(item.modified * 1000).toLocaleString() : '-';
      const itemRelativePath = (this.currentPath ? this.currentPath + '/' : '') + item.name;
      const safeName = this.escapeHtml(item.name);
      const safeZipUrl = this.escapeHtml(this.buildFolderZipUrl(itemRelativePath));

      row.innerHTML = `
        <td>
          <div class="file-name-cell">
            <input type="checkbox" class="file-select-checkbox" aria-label="Seleccionar ${safeName}">
            <span class="file-icon" style="display:inline-flex; align-items:center;">${iconSvg}</span>
            <span class="file-item-name">${safeName}</span>
          </div>
        </td>
        <td style="color:var(--text-muted);">${formattedSize}</td>
        <td style="color:var(--text-dim); font-size:0.8rem;">${this.escapeHtml(formattedDate)}</td>
        <td>
          <div class="file-actions">
            ${!item.is_dir && this.isEditable(item.extension) ?
              `<button type="button" class="action-icon-btn btn-edit" title="Editar archivo"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg></button>` : ''}
            ${!item.is_dir && item.extension === 'zip' ?
              `<button type="button" class="action-icon-btn btn-unzip" title="Extraer ZIP"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg></button>` : ''}
            ${item.is_dir ?
              `<a class="action-icon-btn btn-dl-zip" href="${safeZipUrl}" title="Descargar carpeta (.zip)" aria-label="Descargar carpeta como ZIP"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></a>` :
              `<button type="button" class="action-icon-btn btn-dl" title="Descargar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></button>`}
            <button type="button" class="action-icon-btn danger btn-del" title="Eliminar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg></button>
          </div>
        </td>
      `;

      // Selection checkbox
      const checkbox = row.querySelector('.file-select-checkbox');
      if (checkbox) {
        checkbox.addEventListener('click', (e) => e.stopPropagation());
        checkbox.addEventListener('change', () => {
          if (checkbox.checked) {
            this.selectedPaths.add(itemRelativePath);
          } else {
            this.selectedPaths.delete(itemRelativePath);
          }
          this.updateBulkToolbar();
        });
      }

      // Event listener for name cell click
      const nameSpan = row.querySelector('.file-item-name');
      if (nameSpan) {
        nameSpan.addEventListener('click', () => {
          if (item.is_dir) {
            this.loadDirectory(itemRelativePath);
          } else if (this.isEditable(item.extension)) {
            this.openEditor(itemRelativePath);
          }
        });
      }

      // Actions
      const editBtn = row.querySelector('.btn-edit');
      if (editBtn) editBtn.addEventListener('click', () => this.openEditor(itemRelativePath));

      const unzipBtn = row.querySelector('.btn-unzip');
      if (unzipBtn) unzipBtn.addEventListener('click', () => this.unzipFile(itemRelativePath));

      const dlZipLink = row.querySelector('.btn-dl-zip');
      if (dlZipLink) {
        dlZipLink.addEventListener('click', (e) => {
          e.preventDefault();
          this.downloadFile(itemRelativePath);
        });
      }

      const dlBtn = row.querySelector('.btn-dl');
      if (dlBtn) dlBtn.addEventListener('click', () => this.downloadFile(itemRelativePath));

      const delBtn = row.querySelector('.btn-del');
      if (delBtn) delBtn.addEventListener('click', () => this.deleteItem(itemRelativePath, item.name));

      // Right-click context menu event
      row.addEventListener('contextmenu', (e) => {
        this.showContextMenu(e, item, itemRelativePath, row);
      });

      tbody.appendChild(row);
    });
  },

  createContextMenuItem({ label, iconSvg, danger = false, onClick }) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = danger ? 'context-menu-item danger' : 'context-menu-item';
    if (iconSvg) {
      const iconWrap = document.createElement('span');
      iconWrap.style.display = 'inline-flex';
      iconWrap.style.alignItems = 'center';
      iconWrap.innerHTML = iconSvg;
      btn.appendChild(iconWrap);
    }
    const textSpan = document.createElement('span');
    textSpan.textContent = label;
    btn.appendChild(textSpan);
    btn.addEventListener('click', () => {
      if (typeof onClick === 'function') onClick();
    });
    return btn;
  },

  showContextMenu(e, item = null, itemRelativePath = '', targetRow = null) {
    if (e && typeof e.preventDefault === 'function') e.preventDefault();
    if (e && typeof e.stopPropagation === 'function') e.stopPropagation();

    // Clear existing highlight
    document.querySelectorAll('.file-row.context-selected').forEach(r => r.classList.remove('context-selected'));
    if (targetRow) {
      targetRow.classList.add('context-selected');
    }

    const menu = document.getElementById('file-context-menu');
    if (!menu) return;

    menu.innerHTML = '';

    const icons = {
      newFile: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><line x1="9" y1="15" x2="15" y2="15"/></svg>`,
      newFolder: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/><line x1="12" y1="11" x2="12" y2="17"/><line x1="9" y1="14" x2="15" y2="14"/></svg>`,
      upload: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>`,
      refresh: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>`,
      folder: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#f59e0b" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>`,
      edit: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>`,
      zip: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#eab308" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>`,
      duplicate: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
      link: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>`,
      download: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>`,
      del: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>`
    };

    const addDivider = () => {
      const div = document.createElement('div');
      div.className = 'context-menu-divider';
      menu.appendChild(div);
    };

    if (!item) {
      menu.appendChild(this.createContextMenuItem({ label: 'Nuevo Archivo', iconSvg: icons.newFile, onClick: () => this.openCreateFileModal() }));
      menu.appendChild(this.createContextMenuItem({ label: 'Nueva Carpeta', iconSvg: icons.newFolder, onClick: () => this.createNewFolder() }));
      menu.appendChild(this.createContextMenuItem({
        label: 'Subir Archivo',
        iconSvg: icons.upload,
        onClick: () => {
          const input = document.getElementById('file-upload-input');
          if (input && typeof input.click === 'function') input.click();
          this.hideContextMenu();
        }
      }));
      addDivider();
      menu.appendChild(this.createContextMenuItem({ label: 'Refrescar', iconSvg: icons.refresh, onClick: () => this.loadDirectory(this.currentPath) }));
    } else if (item.is_dir) {
      menu.appendChild(this.createContextMenuItem({ label: 'Abrir Carpeta', iconSvg: icons.folder, onClick: () => this.loadDirectory(itemRelativePath) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Descargar carpeta (.zip)', iconSvg: icons.download, onClick: () => this.downloadFile(itemRelativePath) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Renombrar', iconSvg: icons.edit, onClick: () => this.openRenameModal(itemRelativePath, item.name) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Comprimir a .ZIP', iconSvg: icons.zip, onClick: () => this.compressItem(itemRelativePath, item.name) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Duplicar', iconSvg: icons.duplicate, onClick: () => this.duplicateItem(itemRelativePath, item.name) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Copiar ruta', iconSvg: icons.link, onClick: () => this.copyPath(itemRelativePath) }));
      addDivider();
      menu.appendChild(this.createContextMenuItem({ label: 'Eliminar Carpeta', iconSvg: icons.del, danger: true, onClick: () => this.deleteItem(itemRelativePath, item.name) }));
    } else {
      if (this.isEditable(item.extension)) {
        menu.appendChild(this.createContextMenuItem({ label: 'Editar Archivo', iconSvg: icons.edit, onClick: () => this.openEditor(itemRelativePath) }));
      }
      if (item.extension === 'zip') {
        menu.appendChild(this.createContextMenuItem({ label: 'Extraer aquí', iconSvg: icons.zip, onClick: () => this.unzipFile(itemRelativePath) }));
      }
      menu.appendChild(this.createContextMenuItem({ label: 'Descargar', iconSvg: icons.download, onClick: () => this.downloadFile(itemRelativePath) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Renombrar', iconSvg: icons.edit, onClick: () => this.openRenameModal(itemRelativePath, item.name) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Comprimir a .ZIP', iconSvg: icons.zip, onClick: () => this.compressItem(itemRelativePath, item.name) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Duplicar', iconSvg: icons.duplicate, onClick: () => this.duplicateItem(itemRelativePath, item.name) }));
      menu.appendChild(this.createContextMenuItem({ label: 'Copiar ruta', iconSvg: icons.link, onClick: () => this.copyPath(itemRelativePath) }));
      addDivider();
      menu.appendChild(this.createContextMenuItem({ label: 'Eliminar', iconSvg: icons.del, danger: true, onClick: () => this.deleteItem(itemRelativePath, item.name) }));
    }

    // Position context menu safely within viewport
    menu.style.display = 'flex';
    menu.classList.add('open');

    const rect = menu.getBoundingClientRect ? menu.getBoundingClientRect() : { width: 180, height: 220 };
    let x = e && Number.isFinite(e.clientX) ? e.clientX : 20;
    let y = e && Number.isFinite(e.clientY) ? e.clientY : 20;

    if (typeof window !== 'undefined') {
      if (x + rect.width > window.innerWidth) x = window.innerWidth - rect.width - 12;
      if (y + rect.height > window.innerHeight) y = window.innerHeight - rect.height - 12;
    }

    menu.style.left = `${Math.max(10, x)}px`;
    menu.style.top = `${Math.max(10, y)}px`;
  },

  hideContextMenu() {
    const menu = document.getElementById('file-context-menu');
    if (menu) {
      menu.classList.remove('open');
      menu.style.display = 'none';
    }
    document.querySelectorAll('.file-row.context-selected').forEach(r => r.classList.remove('context-selected'));
  },

  downloadFile(filePath) {
    this.hideContextMenu();
    const url = this.buildFolderZipUrl(filePath);
    if (typeof window !== 'undefined' && typeof window.open === 'function') {
      window.open(url);
    }
  },

  async copyPath(filePath) {
    this.hideContextMenu();
    const fullRel = `/ark-server/${filePath}`;
    try {
      await navigator.clipboard.writeText(fullRel);
      this.notify(`Ruta copiada: ${fullRel}`, 'success');
    } catch (e) {
      await this.promptDialog({
        title: 'Ruta del elemento',
        message: 'Copia la siguiente ruta:',
        defaultValue: fullRel,
        confirmText: 'Aceptar'
      });
    }
  },

  openRenameModal(filePath, currentName) {
    this.hideContextMenu();
    this.activeRenamePath = filePath;
    const modal = document.getElementById('modal-file-rename');
    const input = document.getElementById('input-file-rename');
    if (input) input.value = currentName;
    if (modal) modal.classList.add('open');
    if (input) setTimeout(() => {
      input.focus();
      const dotIdx = String(currentName || '').lastIndexOf('.');
      if (dotIdx > 0 && typeof input.setSelectionRange === 'function') {
        input.setSelectionRange(0, dotIdx);
      } else if (typeof input.select === 'function') {
        input.select();
      }
    }, 60);
  },

  closeRenameModal() {
    const modal = document.getElementById('modal-file-rename');
    if (modal) modal.classList.remove('open');
    this.activeRenamePath = '';
  },

  async submitRename() {
    const input = document.getElementById('input-file-rename');
    const newName = input ? input.value.trim() : '';
    if (!newName || !this.activeRenamePath) return;

    try {
      const res = await fetch('/api/files/rename', {
        method: 'POST',
        headers: this.buildHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ path: this.activeRenamePath, new_name: newName })
      });
      const data = await res.json();
      if (res.ok) {
        this.closeRenameModal();
        this.notify(`Renombrado a "${data.name}"`, 'success');
        this.loadDirectory(this.currentPath, true);
      } else {
        this.notify(data.detail || "Error al renombrar", 'danger');
      }
    } catch (e) {
      this.notify(e.message, 'danger');
    }
  },

  openCreateFileModal() {
    this.hideContextMenu();
    const modal = document.getElementById('modal-file-create');
    const input = document.getElementById('input-file-create-name');
    if (input) input.value = '';
    if (modal) modal.classList.add('open');
    if (input) setTimeout(() => input.focus(), 60);
  },

  closeCreateFileModal() {
    const modal = document.getElementById('modal-file-create');
    if (modal) modal.classList.remove('open');
  },

  async submitCreateFile() {
    const input = document.getElementById('input-file-create-name');
    const fileName = input ? input.value.trim() : '';
    if (!fileName) return;

    const newPath = (this.currentPath ? this.currentPath + '/' : '') + fileName;
    try {
      const res = await fetch('/api/files/create', {
        method: 'POST',
        headers: this.buildHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ path: newPath })
      });
      const data = await res.json();
      if (res.ok) {
        this.closeCreateFileModal();
        this.notify(`Archivo "${fileName}" creado`, 'success');
        await this.loadDirectory(this.currentPath, true);
        const ext = fileName.split('.').pop().toLowerCase();
        if (this.isEditable(ext)) {
          this.openEditor(newPath);
        }
      } else {
        this.notify(data.detail || "Error al crear archivo", 'danger');
      }
    } catch (e) {
      this.notify(e.message, 'danger');
    }
  },

  async duplicateItem(filePath, name) {
    this.hideContextMenu();
    this.notify(`Duplicando "${name}"...`, 'info');
    try {
      const res = await fetch('/api/files/duplicate', {
        method: 'POST',
        headers: this.buildHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ path: filePath })
      });
      const data = await res.json();
      if (res.ok) {
        this.notify(`Copia creada: "${data.new_name}"`, 'success');
        this.loadDirectory(this.currentPath, true);
      } else {
        this.notify(data.detail || "Error al duplicar", 'danger');
      }
    } catch (e) {
      this.notify(e.message, 'danger');
    }
  },

  async startBackgroundJob(endpoint, payload, actionLabel) {
    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: this.buildHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify(Object.assign({}, payload, { background: true }))
      });
      let data = {};
      try { data = await res.json(); } catch (_) {}

      if (res.status === 409) {
        this.notify(
          data.detail || this.t('files.job_conflict', null, 'Ya hay una tarea de archivos en ejecución para esta instancia.'),
          'warning'
        );
        await this.checkAndReconnectJob();
        return { ok: false, conflict: true, data };
      }

      if (!res.ok) {
        this.notify(data.detail || `Error al iniciar ${actionLabel}`, 'danger');
        return { ok: false, conflict: false, data };
      }

      this.lastJobStatus = 'running';
      this.renderJobWidget({
        job_id: data.job_id || '',
        is_running: true,
        status: 'running',
        action: data.action || '',
        target: data.target || payload.path || payload.archive_name || '',
        stage: this.t('files.job_starting', null, 'Iniciando...'),
        percent: 0,
        eta_seconds: null
      });
      this.startJobPolling();
      this.notify(`${actionLabel} en segundo plano.`, 'info');
      return { ok: true, data };
    } catch (e) {
      this.notify(e && e.message ? e.message : `Error al iniciar ${actionLabel}`, 'danger');
      return { ok: false, error: e };
    }
  },

  async compressItem(filePath, name) {
    this.hideContextMenu();
    return await this.startBackgroundJob(
      '/api/files/compress',
      { path: filePath },
      `Compresión de "${name}"`
    );
  },

  async bulkCompressSelected() {
    this.hideContextMenu();
    const paths = Array.from(this.selectedPaths);
    if (paths.length === 0) {
      this.notify('Selecciona al menos un archivo o carpeta para comprimir.', 'warning');
      return;
    }

    const defaultName = `archivo_multiple_${new Date().toISOString().slice(0, 10)}.zip`;
    const archiveNameInput = await this.promptDialog({
      title: 'Compresión Múltiple (.zip)',
      message: `Nombre del archivo ZIP para ${paths.length} elemento(s):`,
      defaultValue: defaultName,
      confirmText: 'Comprimir'
    });
    if (archiveNameInput === null) return;
    const archiveName = String(archiveNameInput).trim() || defaultName;

    const result = await this.startBackgroundJob(
      '/api/files/bulk-compress',
      {
        paths,
        target_dir: this.currentPath,
        archive_name: archiveName
      },
      `Compresión múltiple (${paths.length})`
    );
    if (result.ok) {
      this.selectedPaths.clear();
      this.updateBulkToolbar();
      document.querySelectorAll('.file-select-checkbox').forEach(cb => { cb.checked = false; });
    }
    return result;
  },

  getFileIcon(ext) {
    switch ((ext || '').toLowerCase()) {
      case 'ini':
      case 'cfg':
      case 'conf':
      case 'properties':
      case 'json':
      case 'yml':
      case 'yaml':
        return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>`;
      case 'zip':
      case 'tar':
      case 'gz':
        return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#eab308" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>`;
      case 'txt':
      case 'log':
        return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>`;
      case 'sh':
      case 'bat':
      case 'cmd':
        return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#10b981" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>`;
      case 'png':
      case 'jpg':
      case 'jpeg':
      case 'webp':
      case 'ico':
        return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#a855f7" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>`;
      case 'ark':
      case 'arkprofile':
      case 'arktribe':
      case 'bak':
        return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#ec4899" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg>`;
      default:
        return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>`;
    }
  },

  isEditable(ext) {
    const BINARY_EXTENSIONS = new Set([
      'ark', 'arkprofile', 'arktribe', 'bak',
      'zip', 'gz', 'tar', 'rar', '7z', 'bz2', 'xz',
      'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp', 'ico',
      'mp3', 'wav', 'ogg', 'mp4', 'mkv',
      'exe', 'dll', 'so', 'bin', 'elf',
      'db', 'sqlite', 'sqlite3',
      'pdf'
    ]);
    return !BINARY_EXTENSIONS.has((ext || '').toLowerCase());
  },

  formatBytes(bytes) {
    const num = Number(bytes) || 0;
    if (num <= 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.min(sizes.length - 1, Math.floor(Math.log(num) / Math.log(k)));
    return parseFloat((num / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
  },

  async openEditor(filePath) {
    this.hideContextMenu();
    this.activeEditingPath = filePath;
    const modal = document.getElementById('file-editor-modal');
    const title = document.getElementById('editor-file-title');
    const textarea = document.getElementById('editor-textarea');
    const saveBtn = document.getElementById('btn-editor-save');

    if (title) title.textContent = filePath;
    if (textarea) { textarea.value = 'Cargando archivo...'; textarea.disabled = false; }
    if (saveBtn) saveBtn.disabled = false;
    if (modal) modal.classList.add('open');

    try {
      const res = await fetch(`/api/files/content?path=${encodeURIComponent(filePath)}`, {
        headers: this.buildHeaders()
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Error al cargar archivo");
      if (textarea) {
        textarea.value = data.content;
        textarea.focus();
      }
    } catch (e) {
      if (textarea) {
        textarea.value = `No se puede abrir el archivo:\n${e.message}\n\nSi el archivo es binario o muy pesado, descárgalo para editarlo localmente.`;
        textarea.disabled = true;
      }
      if (saveBtn) saveBtn.disabled = true;
      this.notify(e.message, 'danger');
    }
  },

  async saveCurrentFile() {
    if (!this.activeEditingPath) return;
    const textarea = document.getElementById('editor-textarea');
    if (!textarea) return;
    const content = textarea.value;

    try {
      const res = await fetch('/api/files/save', {
        method: 'POST',
        headers: this.buildHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ path: this.activeEditingPath, content })
      });
      if (res.ok) {
        this.notify("Archivo guardado (Ctrl+S)", 'success');
      } else {
        const data = await res.json();
        this.notify(data.detail || "Error al guardar archivo", 'danger');
      }
    } catch (e) {
      this.notify(e.message, 'danger');
    }
  },

  closeEditor() {
    const modal = document.getElementById('file-editor-modal');
    if (modal) modal.classList.remove('open');
    this.activeEditingPath = '';
  },

  async deleteItem(filePath, name) {
    this.hideContextMenu();
    const ok = await this.confirmDialog({
      title: 'Eliminar Elemento',
      message: `¿Confirmas la eliminación permanente de "${name}"?`,
      confirmText: 'Eliminar',
      danger: true
    });
    if (!ok) return;

    try {
      const res = await fetch(`/api/files/delete?path=${encodeURIComponent(filePath)}`, {
        method: 'DELETE',
        headers: this.buildHeaders()
      });
      if (res.ok) {
        this.notify(`"${name}" eliminado`, 'success');
        this.loadDirectory(this.currentPath, true);
      } else {
        this.notify("Error al eliminar", 'danger');
      }
    } catch (e) {
      this.notify(e.message, 'danger');
    }
  },

  async unzipFile(filePath) {
    this.hideContextMenu();
    return await this.startBackgroundJob(
      '/api/files/unzip',
      { path: filePath, target_dir: this.currentPath },
      'Extracción ZIP'
    );
  },

  async createNewFolder() {
    this.hideContextMenu();
    const folderName = await this.promptDialog({
      title: 'Nueva Carpeta',
      message: 'Ingresa el nombre de la nueva carpeta:',
      placeholder: 'ej: SavedArksBackup, Configs',
      confirmText: 'Crear Carpeta'
    });
    if (!folderName || !folderName.trim()) return;

    const newPath = (this.currentPath ? this.currentPath + '/' : '') + folderName.trim();
    try {
      const res = await fetch('/api/files/folder', {
        method: 'POST',
        headers: this.buildHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ path: newPath })
      });
      if (res.ok) {
        this.notify("Carpeta creada", 'success');
        this.loadDirectory(this.currentPath, true);
      } else {
        const err = await res.json();
        this.notify(err.detail || "Error al crear carpeta", 'danger');
      }
    } catch (e) {
      this.notify(e.message, 'danger');
    }
  },

  async cancelUpload() {
    const state = this.uploadState;
    if (!state || !state.active) return;

    state.cancelled = true;
    state.status = 'cancelled';
    state.active = false;
    this.renderUploadWidget(state);

    if (this.uploadAbortController && typeof this.uploadAbortController.abort === 'function') {
      try { this.uploadAbortController.abort(); } catch (_) {}
    }

    try {
      await fetch(
        `/api/files/upload/chunk?path=${encodeURIComponent(state.path || '')}&upload_id=${encodeURIComponent(state.uploadId)}`,
        {
          method: 'DELETE',
          headers: this.buildHeaders()
        }
      );
    } catch (_) {}

    this.notify(this.t('files.upload_cancelled', null, 'Subida cancelada.'), 'warning');
  },

  async uploadChunkWithRetry({ targetPath, uploadId, filename, chunkIndex, totalChunks, totalSize, chunkOffset, chunkBlob, state }) {
    let attempt = 0;
    while (true) {
      if (state.cancelled) {
        const cancelErr = new Error('Upload cancelled');
        cancelErr.cancelled = true;
        throw cancelErr;
      }

      const formData = new FormData();
      formData.append('path', targetPath);
      formData.append('upload_id', uploadId);
      formData.append('filename', filename);
      formData.append('chunk_index', String(chunkIndex));
      formData.append('total_chunks', String(totalChunks));
      formData.append('total_size', String(totalSize));
      formData.append('chunk_offset', String(chunkOffset));
      formData.append('file', chunkBlob, filename);

      const fetchOpts = {
        method: 'POST',
        headers: this.buildHeaders(),
        body: formData
      };
      if (this.uploadAbortController) {
        fetchOpts.signal = this.uploadAbortController.signal;
      }

      try {
        const res = await fetch('/api/files/upload/chunk', fetchOpts);
        if (res.ok) {
          return await res.json();
        }

        let detail = `HTTP ${res.status}`;
        try {
          const errJson = await res.json();
          if (errJson && errJson.detail) detail = String(errJson.detail);
        } catch (_) {}

        // Do NOT retry 4xx client errors (400, 403, 404, 409, 413, etc.)
        if (res.status >= 400 && res.status < 500) {
          const clientErr = new Error(detail);
          clientErr.status = res.status;
          clientErr.noRetry = true;
          throw clientErr;
        }

        // Server 5xx error -> eligible for retry
        const serverErr = new Error(detail);
        serverErr.status = res.status;
        throw serverErr;
      } catch (err) {
        if (state.cancelled || err.cancelled || err.name === 'AbortError') {
          const cancelErr = new Error('Upload cancelled');
          cancelErr.cancelled = true;
          throw cancelErr;
        }
        if (err.noRetry) {
          throw err;
        }
        if (attempt >= this.MAX_CHUNK_RETRIES) {
          throw err;
        }
        attempt += 1;
        state.retries = attempt;
        state.status = 'retrying';
        this.renderUploadWidget(state);
        await this.sleep(this.RETRY_BASE_DELAY_MS * attempt);
      }
    }
  },

  async uploadFile(file) {
    this.hideContextMenu();
    if (!file) return null;

    const targetPath = this.currentPath || '';
    const totalSize = Number(file.size) || 0;
    const totalChunks = Math.max(1, Math.ceil(totalSize / this.CHUNK_SIZE));
    const uploadId = this.generateUploadId();
    const startTime = Date.now();

    if (typeof AbortController !== 'undefined') {
      this.uploadAbortController = new AbortController();
    } else {
      this.uploadAbortController = null;
    }

    const state = {
      active: true,
      cancelled: false,
      uploadId,
      filename: file.name || 'upload.bin',
      path: targetPath,
      chunkIndex: 0,
      totalChunks,
      bytesSent: 0,
      totalSize,
      percent: 0,
      speedBps: 0,
      etaSeconds: null,
      status: 'uploading',
      retries: 0,
      error: ''
    };
    this.uploadState = state;
    this.renderUploadWidget(state);
    this.notify(`Subiendo ${state.filename}...`, 'info');

    try {
      let lastResult = null;
      for (let chunkIndex = 0; chunkIndex < totalChunks; chunkIndex += 1) {
        if (state.cancelled) {
          return { status: 'cancelled', upload_id: uploadId };
        }

        const chunkOffset = chunkIndex * this.CHUNK_SIZE;
        const endOffset = Math.min(totalSize, chunkOffset + this.CHUNK_SIZE);
        const chunkBlob = typeof file.slice === 'function' ? file.slice(chunkOffset, endOffset) : file;

        state.chunkIndex = chunkIndex;
        state.status = 'uploading';
        this.renderUploadWidget(state);

        lastResult = await this.uploadChunkWithRetry({
          targetPath,
          uploadId,
          filename: state.filename,
          chunkIndex,
          totalChunks,
          totalSize,
          chunkOffset,
          chunkBlob,
          state
        });

        const bytesReceived = Number(
          (lastResult && lastResult.bytes_received !== undefined)
            ? lastResult.bytes_received
            : (lastResult && lastResult.completed && lastResult.size !== undefined ? lastResult.size : endOffset)
        );
        state.bytesSent = Math.min(totalSize, Math.max(state.bytesSent, bytesReceived));

        const elapsedSec = Math.max((Date.now() - startTime) / 1000, 0.001);
        state.speedBps = state.bytesSent / elapsedSec;
        state.percent = totalSize > 0 ? Math.min(100, (state.bytesSent / totalSize) * 100) : 100;
        state.etaSeconds = state.speedBps > 0 ? Math.max(0, (totalSize - state.bytesSent) / state.speedBps) : null;
        this.renderUploadWidget(state);
      }

      state.active = false;
      state.status = 'completed';
      state.percent = 100;
      state.etaSeconds = 0;
      this.renderUploadWidget(state);

      this.notify(`Subido: ${state.filename}`, 'success');
      await this.loadDirectory(this.currentPath, true);
      return lastResult;
    } catch (e) {
      if (state.cancelled || (e && e.cancelled)) {
        return { status: 'cancelled', upload_id: uploadId };
      }
      state.active = false;
      state.status = 'error';
      state.error = e && e.message ? e.message : 'Error al subir archivo';
      this.renderUploadWidget(state);
      this.notify(state.error, 'danger');
      return { status: 'error', error: state.error };
    } finally {
      this.uploadAbortController = null;
      const input = document.getElementById('file-upload-input');
      if (input) input.value = '';
    }
  },

  filter(query) {
    const q = (query || "").toLowerCase().trim();
    const rows = document.querySelectorAll("#files-table-body .file-row");
    rows.forEach(row => {
      const name = row.getAttribute("data-name") || "";
      if (!q || name.toLowerCase().includes(q)) {
        row.style.display = "";
      } else {
        row.style.display = "none";
      }
    });
  },

  openDirectConfig(filename) {
    const knownPaths = {
      'GameUserSettings.ini': 'ShooterGame/Saved/Config/CleanConfig/GameUserSettings.ini',
      'Game.ini': 'ShooterGame/Saved/Config/CleanConfig/Game.ini',
      'arkmanager.cfg': '/etc/arkmanager/arkmanager.cfg',
      'ShooterGame.log': 'ShooterGame/Saved/Logs/ShooterGame.log'
    };
    const target = knownPaths[filename] || filename;
    this.openEditor(target);
  },

  escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }
};

window.Files = Files;

// Inicializar solo si la pestaña de archivos ya está visible (app.js llama Files.init() al abrirla)
if (typeof document !== 'undefined') {
  const initIfFilesActive = () => {
    const pane = document.getElementById('tab-files');
    if (pane && pane.classList && pane.classList.contains('active')) {
      Files.init();
    }
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initIfFilesActive);
  } else {
    initIfFilesActive();
  }
}
