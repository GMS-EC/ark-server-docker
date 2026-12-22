/**
 * ARK Server Manager — Registros de Auditoría (logs.js)
 * Carga, filtrado por categoría, búsqueda, auto-actualización opcional y
 * renderizado seguro (escapado HTML + textContent) con límite máximo de filas en DOM.
 */
(function (global) {
  'use strict';

  var MAX_VISIBLE_ROWS = 200;
  var AUTO_REFRESH_MS = 5000;
  var SEARCH_DEBOUNCE_MS = 220;

  var CATEGORY_COLORS = {
    'Servidor': '#58a6ff',
    'Seguridad': '#f85149',
    'Consola': '#79c0ff',
    'ARK': '#3fb950',
    'Mods': '#d29922',
    'Jugadores': '#a371f7',
    'Configuración': '#38bdf8',
    'Webhooks': '#58a6ff',
    'Tareas': '#e3b341',
    'Backups': '#3fb950',
    'Archivos': '#8b949e',
    'Clúster': '#58a6ff',
    'Instalación': '#f0883e'
  };

  var state = {
    category: 'all',
    search: '',
    autoRefreshTimer: null,
    searchTimer: null,
    loading: false,
    items: [],
    consoleItems: [],
    totalAll: 0
  };

  var U = function () { return global.ArkUtils; };
  var t = function (key, fallback) { return U().t(key, null, fallback); };
  var escapeHtml = function (value) { return U().escapeHtml(value); };

  function getLevelBadgeMeta(level) {
    var norm = String(level || 'info').toLowerCase();
    if (norm === 'error') {
      return {
        label: t('logs.status_error', 'Error'),
        color: 'var(--status-danger)',
        bg: 'rgba(212, 91, 91, 0.14)',
        border: 'rgba(212, 91, 91, 0.35)'
      };
    }
    if (norm === 'warning') {
      return {
        label: t('logs.status_warning', 'Aviso'),
        color: 'var(--status-starting)',
        bg: 'rgba(217, 155, 56, 0.14)',
        border: 'rgba(217, 155, 56, 0.35)'
      };
    }
    if (norm === 'success') {
      return {
        label: t('logs.status_success', 'Éxito'),
        color: 'var(--status-online)',
        bg: 'rgba(60, 163, 116, 0.14)',
        border: 'rgba(60, 163, 116, 0.35)'
      };
    }
    return {
      label: t('logs.status_info', 'Info'),
      color: 'var(--accent-info)',
      bg: 'rgba(110, 168, 216, 0.14)',
      border: 'rgba(110, 168, 216, 0.32)'
    };
  }

  /**
   * Genera una fila HTML escapada (útil para serialización/pruebas seguras).
   * Ningún dato dinámico se interpola sin escapeHtml().
   */
  function renderRowHtml(entry) {
    var item = entry || {};
    var timestamp = escapeHtml(item.timestamp || '—');
    var category = escapeHtml(item.category || 'Sistema');
    var message = escapeHtml(item.message || '');
    var user = escapeHtml(item.user || 'Sistema');
    var badge = getLevelBadgeMeta(item.level);

    return (
      '<tr style="border-bottom: 1px solid var(--border-color);">' +
      '<td style="padding: 10px 14px; white-space: nowrap; font-family: var(--font-mono); font-size: 0.78rem; color: var(--text-muted);">' + timestamp + '</td>' +
      '<td style="padding: 10px 14px; white-space: nowrap;"><span style="display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 0.75rem; font-weight: 600; background: var(--bg-subtle); border: 1px solid var(--border-color); color: var(--text-main);">' + category + '</span></td>' +
      '<td style="padding: 10px 14px; color: var(--text-main); word-break: break-word;">' + message + '</td>' +
      '<td style="padding: 10px 14px; white-space: nowrap; color: var(--text-muted); font-size: 0.8rem;">' + user + '</td>' +
      '<td style="padding: 10px 14px; white-space: nowrap; text-align: center;"><span style="display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 0.72rem; font-weight: 600; color: ' + badge.color + '; background: ' + badge.bg + '; border: 1px solid ' + badge.border + ';">' + escapeHtml(badge.label) + '</span></td>' +
      '</tr>'
    );
  }

  /**
   * Construye la fila DOM usando textContent en todos los datos dinámicos.
   */
  function createRowElement(entry) {
    var doc = global.document;
    var item = entry || {};
    var badge = getLevelBadgeMeta(item.level);

    var tr = doc.createElement('tr');
    tr.style.borderBottom = '1px solid var(--border-color)';

    var tdTime = doc.createElement('td');
    tdTime.style.cssText = 'padding: 10px 14px; white-space: nowrap; font-family: var(--font-mono); font-size: 0.78rem; color: var(--text-muted);';
    tdTime.textContent = String(item.timestamp || '—');

    var tdCat = doc.createElement('td');
    tdCat.style.cssText = 'padding: 10px 14px; white-space: nowrap;';
    var catSpan = doc.createElement('span');
    catSpan.style.cssText = 'display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 0.75rem; font-weight: 600; background: var(--bg-subtle); border: 1px solid var(--border-color); color: var(--text-main);';
    catSpan.textContent = String(item.category || 'Sistema');
    tdCat.appendChild(catSpan);

    var tdMsg = doc.createElement('td');
    tdMsg.style.cssText = 'padding: 10px 14px; color: var(--text-main); word-break: break-word;';
    tdMsg.textContent = String(item.message || '');

    var tdUser = doc.createElement('td');
    tdUser.style.cssText = 'padding: 10px 14px; white-space: nowrap; color: var(--text-muted); font-size: 0.8rem;';
    tdUser.textContent = String(item.user || 'Sistema');

    var tdStatus = doc.createElement('td');
    tdStatus.style.cssText = 'padding: 10px 14px; white-space: nowrap; text-align: center;';
    var statusSpan = doc.createElement('span');
    statusSpan.style.cssText = 'display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 0.72rem; font-weight: 600; color: ' + badge.color + '; background: ' + badge.bg + '; border: 1px solid ' + badge.border + ';';
    statusSpan.textContent = badge.label;
    tdStatus.appendChild(statusSpan);

    tr.appendChild(tdTime);
    tr.appendChild(tdCat);
    tr.appendChild(tdMsg);
    tr.appendChild(tdUser);
    tr.appendChild(tdStatus);
    return tr;
  }

  function updateSummary(visibleCount, totalFiltered, totalAll) {
    var summary = global.document && global.document.getElementById('logs-meta-summary');
    if (!summary) return;
    if (visibleCount < totalFiltered) {
      summary.textContent = visibleCount + ' / ' + totalFiltered + ' (' + U().t('logs.max_rows_note', { max: MAX_VISIBLE_ROWS }, 'máx ' + MAX_VISIBLE_ROWS + ' en vista') + ')';
    } else {
      summary.textContent = visibleCount + ' / ' + (totalAll || totalFiltered);
    }
  }

  function renderTable(entries, totalAll) {
    var doc = global.document;
    if (!doc) return;
    var tbody = doc.getElementById('logs-table-body');
    var emptyState = doc.getElementById('logs-empty-state');
    if (!tbody) return;

    while (tbody.firstChild) {
      tbody.removeChild(tbody.firstChild);
    }

    var list = Array.isArray(entries) ? entries : [];
    var capped = list.slice(0, MAX_VISIBLE_ROWS);
    updateSummary(capped.length, list.length, totalAll);

    if (capped.length === 0) {
      if (emptyState) emptyState.style.display = 'block';
      return;
    }

    if (emptyState) emptyState.style.display = 'none';
    var frag = doc.createDocumentFragment();
    for (var i = 0; i < capped.length; i++) {
      frag.appendChild(createRowElement(capped[i]));
    }
    tbody.appendChild(frag);
  }

  function renderError(message) {
    var doc = global.document;
    if (!doc) return;
    var tbody = doc.getElementById('logs-table-body');
    var emptyState = doc.getElementById('logs-empty-state');
    if (emptyState) emptyState.style.display = 'none';
    if (!tbody) return;

    while (tbody.firstChild) {
      tbody.removeChild(tbody.firstChild);
    }
    var tr = doc.createElement('tr');
    var td = doc.createElement('td');
    td.colSpan = 5;
    td.style.cssText = 'padding: 24px; text-align: center; color: var(--status-danger);';
    td.textContent = String(message || 'No se pudieron cargar los registros.');
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  function updateActiveChip(category) {
    var doc = global.document;
    if (!doc) return;
    var chips = doc.querySelectorAll('#logs-category-chips .logs-chip');
    for (var i = 0; i < chips.length; i++) {
      var chip = chips[i];
      var isActive = chip.getAttribute('data-category') === category;
      if (isActive) {
        chip.classList.add('active');
        chip.style.borderColor = 'var(--accent-primary)';
        chip.style.background = 'rgba(60, 163, 116, 0.16)';
        chip.style.color = 'var(--text-main)';
      } else {
        chip.classList.remove('active');
        chip.style.borderColor = '';
        chip.style.background = '';
        chip.style.color = '';
      }
    }
  }

  function loadLogs() {
    if (state.loading || typeof global.fetch !== 'function') {
      return Promise.resolve();
    }
    state.loading = true;

    var params = new URLSearchParams();
    params.set('limit', String(MAX_VISIBLE_ROWS));
    if (state.category && state.category !== 'all') {
      params.set('category', state.category);
    }
    if (state.search) {
      params.set('search', state.search);
    }

    return global.fetch('/api/activity?' + params.toString(), { credentials: 'same-origin' })
      .then(function (res) {
        if (!res.ok) {
          throw new Error('HTTP ' + res.status);
        }
        return res.json();
      })
      .then(function (data) {
        state.items = Array.isArray(data && data.activities) ? data.activities : [];
        state.totalAll = typeof (data && data.total_all) === 'number' ? data.total_all : state.items.length;
        renderTable(state.items, state.totalAll);
      })
      .catch(function (err) {
        renderError(t('logs.load_error', 'Error cargando registros: ') + (err && err.message ? err.message : ''));
      })
      .then(function () {
        state.loading = false;
      });
  }

  function renderActivityLogs(logs) {
    var doc = global.document;
    var tbody = doc && doc.getElementById ? doc.getElementById('activity-log-body') : null;
    if (!tbody) return;
    if (!logs || logs.length === 0) {
      tbody.innerHTML = '<tr><td colspan="4" style="text-align: center; color: var(--text-dim); padding: 16px;">' + escapeHtml(t('logs.console_empty', 'No hay actividades registradas en los últimos 7 días.')) + '</td></tr>';
      return;
    }
    tbody.innerHTML = logs.map(function (item) {
      var color = CATEGORY_COLORS[item && item.category] || '#8b949e';
      return (
        '<tr style="border-bottom: 1px solid var(--border-color);">' +
          '<td style="padding: 8px 14px; font-family: var(--font-mono); font-size: 0.78rem; color: var(--text-dim); white-space: nowrap;">' + escapeHtml(item && item.timestamp) + '</td>' +
          '<td style="padding: 8px 14px; white-space: nowrap;">' +
            '<span style="font-size: 0.72rem; font-weight: 600; padding: 2px 7px; border-radius: 4px; background: rgba(255,255,255,0.06); color: ' + color + '; border: 1px solid ' + color + '44;">' +
              escapeHtml(item && item.category) +
            '</span>' +
          '</td>' +
          '<td style="padding: 8px 14px; color: var(--text-color); font-weight: 500; font-size: 0.8rem; white-space: nowrap;">' + escapeHtml((item && item.user) || 'Sistema') + '</td>' +
          '<td style="padding: 8px 14px; color: var(--text-muted); font-size: 0.82rem; word-break: break-word;">' + escapeHtml(item && item.message) + '</td>' +
        '</tr>'
      );
    }).join('');
  }

  function filterActivityLogs(query) {
    if (!query || !String(query).trim()) {
      renderActivityLogs(state.consoleItems);
      return;
    }
    var q = String(query).toLowerCase().trim();
    var filtered = state.consoleItems.filter(function (item) {
      return (item.message && String(item.message).toLowerCase().includes(q)) ||
             (item.category && String(item.category).toLowerCase().includes(q)) ||
             (item.user && String(item.user).toLowerCase().includes(q)) ||
             (item.timestamp && String(item.timestamp).toLowerCase().includes(q));
    });
    renderActivityLogs(filtered);
  }

  function loadActivityLogs() {
    var doc = global.document;
    var tbody = doc && doc.getElementById ? doc.getElementById('activity-log-body') : null;
    if (!tbody || typeof global.fetch !== 'function') return Promise.resolve();
    return global.fetch('/api/activity')
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function (data) {
        state.consoleItems = Array.isArray(data && data.activities) ? data.activities : [];
        var countBadge = doc.getElementById ? doc.getElementById('audit-count-badge') : null;
        if (countBadge) countBadge.textContent = U().t('logs.console_count', { count: state.consoleItems.length }, state.consoleItems.length + ' registros');
        renderActivityLogs(state.consoleItems);
      })
      .catch(function () {
        tbody.innerHTML = '<tr><td colspan="4" style="text-align: center; color: var(--text-dim); padding: 14px;">' + escapeHtml(t('logs.console_error', 'Error cargando historial de auditoría.')) + '</td></tr>';
      });
  }

  function clearLogs() {
    if (typeof global.fetch !== 'function') return Promise.resolve();
    var confirmMsg = t('logs.clear_confirm', '¿Seguro que deseas limpiar todos los registros de auditoría?');
    return U().askConfirm(confirmMsg).then(function (confirmed) {
      if (!confirmed) return;
      return global.fetch('/api/activity', {
        method: 'DELETE',
        credentials: 'same-origin'
      })
        .then(function (res) {
          if (!res.ok) {
            throw new Error('HTTP ' + res.status);
          }
          return res.json();
        })
        .then(function () {
          U().notify(t('logs.cleared', 'Registros de auditoría limpiados'), 'success');
          return loadLogs();
        })
        .catch(function (err) {
          U().notify(t('logs.clear_error', 'No se pudieron limpiar los registros: ') + (err && err.message ? err.message : ''), 'error');
        });
    });
  }

  function setAutoRefresh(enabled) {
    if (state.autoRefreshTimer) {
      global.clearInterval(state.autoRefreshTimer);
      state.autoRefreshTimer = null;
    }
    if (enabled) {
      state.autoRefreshTimer = global.setInterval(function () {
        loadLogs();
      }, AUTO_REFRESH_MS);
    }
  }

  function setCategory(category) {
    state.category = category || 'all';
    updateActiveChip(state.category);
    loadLogs();
  }

  function init() {
    var doc = global.document;
    if (!doc) return;
    var panel = doc.getElementById('logs-audit-panel');
    if (!panel || panel.getAttribute('data-logs-bound') === '1') return;
    panel.setAttribute('data-logs-bound', '1');

    var chipsContainer = doc.getElementById('logs-category-chips');
    if (chipsContainer) {
      chipsContainer.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('.logs-chip') : null;
        if (!btn) return;
        setCategory(btn.getAttribute('data-category') || 'all');
      });
    }

    var searchInput = doc.getElementById('logs-search-input');
    if (searchInput) {
      searchInput.addEventListener('input', function () {
        var val = (searchInput.value || '').trim();
        if (state.searchTimer) {
          global.clearTimeout(state.searchTimer);
        }
        state.searchTimer = global.setTimeout(function () {
          state.search = val;
          loadLogs();
        }, SEARCH_DEBOUNCE_MS);
      });
    }

    var refreshBtn = doc.getElementById('btn-logs-refresh');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', function () {
        loadLogs();
      });
    }

    var clearBtn = doc.getElementById('btn-logs-clear');
    if (clearBtn) {
      clearBtn.addEventListener('click', function () {
        clearLogs();
      });
    }

    var autoToggle = doc.getElementById('logs-auto-refresh-toggle');
    if (autoToggle) {
      autoToggle.addEventListener('change', function () {
        setAutoRefresh(Boolean(autoToggle.checked));
      });
    }

    var logsTab = doc.getElementById ? doc.getElementById('tab-logs') : null;
    if (logsTab && logsTab.classList && logsTab.classList.contains('active')) {
      loadLogs();
    }
  }

  if (typeof global.addEventListener === 'function') {
    global.addEventListener('ark:language_changed', function () {
      if (state.items.length > 0 || state.totalAll > 0) {
        renderTable(state.items, state.totalAll);
      }
      var doc = global.document;
      var countBadge = doc && doc.getElementById ? doc.getElementById('audit-count-badge') : null;
      if (countBadge) {
        countBadge.textContent = U().t('logs.console_count', { count: state.consoleItems.length }, state.consoleItems.length + ' registros');
      }
      if (state.consoleItems.length > 0) {
        renderActivityLogs(state.consoleItems);
      }
    });
  }

  global.ArkLogs = {
    MAX_VISIBLE_ROWS: MAX_VISIBLE_ROWS,
    escapeHtml: escapeHtml,
    renderRowHtml: renderRowHtml,
    createRowElement: createRowElement,
    renderTable: renderTable,
    loadLogs: loadLogs,
    loadActivityLogs: loadActivityLogs,
    renderActivityLogs: renderActivityLogs,
    filterActivityLogs: filterActivityLogs,
    clearLogs: clearLogs,
    setCategory: setCategory,
    setAutoRefresh: setAutoRefresh,
    init: init
  };

  if (global.document && global.document.readyState === 'loading') {
    global.document.addEventListener('DOMContentLoaded', init);
  } else if (global.document) {
    init();
  }
})(typeof window !== 'undefined' ? window : globalThis);
