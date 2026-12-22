// Motor i18n ('es' por defecto, 'en')
(function (root) {
  'use strict';

  const STORAGE_KEY = 'ark_panel_lang';
  const DEFAULT_LANG = 'es';
  const SUPPORTED_LANGS = ['es', 'en'];

  function normalizeLang(lang) {
    if (typeof lang !== 'string') return null;
    const short = lang.trim().toLowerCase().slice(0, 2);
    return SUPPORTED_LANGS.indexOf(short) !== -1 ? short : null;
  }

  function safeStorageGet(key) {
    try {
      if (root && root.localStorage && typeof root.localStorage.getItem === 'function') {
        return root.localStorage.getItem(key);
      }
    } catch (_) {
      // Ignore storage access errors (private mode / sandbox)
    }
    return null;
  }

  function safeStorageSet(key, value) {
    try {
      if (root && root.localStorage && typeof root.localStorage.setItem === 'function') {
        root.localStorage.setItem(key, value);
      }
    } catch (_) {
      // Ignore storage write errors
    }
  }

  function interpolate(template, vars) {
    if (typeof template !== 'string' || !vars || typeof vars !== 'object') {
      return template;
    }
    return template.replace(/\{([a-zA-Z0-9_]+)\}/g, function (match, token) {
      if (Object.prototype.hasOwnProperty.call(vars, token) && vars[token] !== undefined && vars[token] !== null) {
        return String(vars[token]);
      }
      return match;
    });
  }

  const I18n = {
    STORAGE_KEY: STORAGE_KEY,
    DEFAULT_LANG: DEFAULT_LANG,
    SUPPORTED_LANGS: SUPPORTED_LANGS.slice(),
    currentLang: DEFAULT_LANG,
    initialized: false,
    extensions: [],
    translations: {
      es: {},
      en: {}
    },

    init: function () {
      const saved = normalizeLang(safeStorageGet(STORAGE_KEY));
      const browserLang = (root && root.navigator && root.navigator.language)
        ? normalizeLang(root.navigator.language)
        : null;
      this.currentLang = saved || browserLang || DEFAULT_LANG;
      this.initialized = true;
      this.apply(typeof document !== 'undefined' ? document : null, false);
      return this.currentLang;
    },

    getLang: function () {
      return this.currentLang;
    },

    setLang: function (lang, persist) {
      const normalized = normalizeLang(lang) || DEFAULT_LANG;
      this.currentLang = normalized;
      if (persist !== false) {
        safeStorageSet(STORAGE_KEY, normalized);
      }
      this.apply(typeof document !== 'undefined' ? document : null, true);
      return this.currentLang;
    },

    toggleLang: function () {
      return this.setLang(this.currentLang === 'es' ? 'en' : 'es');
    },

    registerExtension: function (dict, maybeEnDict) {
      if (!dict || typeof dict !== 'object') {
        return 0;
      }

      let esEntries = {};
      let enEntries = {};

      if (dict.es && typeof dict.es === 'object') {
        esEntries = dict.es;
      }
      if (dict.en && typeof dict.en === 'object') {
        enEntries = dict.en;
      } else if (maybeEnDict && typeof maybeEnDict === 'object') {
        esEntries = dict;
        enEntries = maybeEnDict;
      }

      const addedEs = Object.keys(esEntries);
      const addedEn = Object.keys(enEntries);

      for (let i = 0; i < addedEs.length; i++) {
        const k = addedEs[i];
        this.translations.es[k] = esEntries[k];
      }
      for (let i = 0; i < addedEn.length; i++) {
        const k = addedEn[i];
        this.translations.en[k] = enEntries[k];
      }

      this.extensions.push({
        esCount: addedEs.length,
        enCount: addedEn.length
      });

      if (this.initialized && typeof document !== 'undefined') {
        this.apply(document, false);
      }

      return Math.max(addedEs.length, addedEn.length);
    },

    extend: function (dict, maybeEnDict) {
      return this.registerExtension(dict, maybeEnDict);
    },

    hasKey: function (key, lang) {
      const target = normalizeLang(lang) || this.currentLang;
      const bucket = this.translations[target];
      return Boolean(bucket && Object.prototype.hasOwnProperty.call(bucket, key));
    },

    t: function (key, vars, fallback) {
      if (typeof key !== 'string' || !key) {
        return typeof fallback === 'string' ? fallback : '';
      }

      const activeDict = this.translations[this.currentLang] || {};
      const defaultDict = this.translations[DEFAULT_LANG] || {};

      let raw;
      if (Object.prototype.hasOwnProperty.call(activeDict, key)) {
        raw = activeDict[key];
      } else if (Object.prototype.hasOwnProperty.call(defaultDict, key)) {
        raw = defaultDict[key];
      } else if (typeof vars === 'string') {
        return vars;
      } else if (typeof fallback === 'string') {
        return fallback;
      } else {
        return key;
      }

      if (vars && typeof vars === 'object') {
        return interpolate(raw, vars);
      }
      return raw;
    },

    apply: function (targetRoot, triggerEvent) {
      const scope = targetRoot || (typeof document !== 'undefined' ? document : null);
      if (!scope || typeof scope.querySelectorAll !== 'function') {
        return;
      }

      if (typeof document !== 'undefined' && scope === document && document.documentElement) {
        document.documentElement.lang = this.currentLang;
      }

      const applyAttr = (selector, attrName, setter) => {
        const nodes = scope.querySelectorAll(selector);
        if (!nodes || !nodes.length) return;
        for (let i = 0; i < nodes.length; i++) {
          const el = nodes[i];
          if (!el || typeof el.getAttribute !== 'function') continue;
          const key = el.getAttribute(attrName);
          if (!key) continue;
          if (this.hasKey(key, this.currentLang) || this.hasKey(key, DEFAULT_LANG)) {
            setter(el, this.t(key));
          }
        }
      };

      applyAttr('[data-i18n]', 'data-i18n', function (el, value) {
        el.textContent = value;
      });
      applyAttr('[data-i18n-placeholder]', 'data-i18n-placeholder', function (el, value) {
        el.placeholder = value;
      });
      applyAttr('[data-i18n-title]', 'data-i18n-title', function (el, value) {
        el.title = value;
      });
      applyAttr('[data-i18n-aria-label]', 'data-i18n-aria-label', function (el, value) {
        if (typeof el.setAttribute === 'function') {
          el.setAttribute('aria-label', value);
        }
      });

      if (typeof document !== 'undefined' && scope === document && typeof document.getElementById === 'function') {
        const labelEl = document.getElementById('lang-current-label');
        if (labelEl && this.hasKey('lang.code', this.currentLang)) {
          labelEl.textContent = this.t('lang.code');
        }
        const btnEl = document.getElementById('btn-lang-toggle');
        if (btnEl && this.hasKey('lang.toggle_title', this.currentLang)) {
          const toggleTitle = this.t('lang.toggle_title');
          btnEl.title = toggleTitle;
          if (typeof btnEl.setAttribute === 'function') {
            btnEl.setAttribute('aria-label', toggleTitle);
          }
        }
      }

      if (triggerEvent && root && typeof root.dispatchEvent === 'function' && typeof root.CustomEvent === 'function') {
        try {
          root.dispatchEvent(new root.CustomEvent('ark:language_changed', {
            detail: { lang: this.currentLang }
          }));
        } catch (_) {
          // Ignore CustomEvent failures in minimal hosts
        }
      }
    },

    getStats: function () {
      const esKeys = Object.keys(this.translations.es);
      const enKeys = Object.keys(this.translations.en);
      return {
        lang: this.currentLang,
        esCount: esKeys.length,
        enCount: enKeys.length,
        extensionCount: this.extensions.length
      };
    }
  };

  root.I18n = I18n;
})(typeof window !== 'undefined' ? window : globalThis);
