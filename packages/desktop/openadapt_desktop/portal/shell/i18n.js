// Lightweight zero-dependency i18n adapter for the OpenAdapt Portal shell.
//
// Syncs with Desktop's active locale via GET /api/locale and loads the
// flat dotted-key catalog from GET /locales/<locale>/portal.json.
// Every fetch opts out of caches (`cache: "no-store"`), never touches
// persistent storage, and updates the DOM via textContent / attributes only.

(function () {
  "use strict";

  const PLACEHOLDER_RE = /\{([A-Za-z0-9_]+)\}/g;

  let currentLocale = normalizeLocale(
    (typeof navigator !== "undefined" && navigator.language) || "en",
  );
  let catalog = Object.create(null);
  let loadedLocale = null;

  function normalizeLocale(raw) {
    if (!raw || typeof raw !== "string") return "en";
    const cleaned = raw.trim().replace(/_/g, "-").toLowerCase();
    if (cleaned === "zh" || cleaned.startsWith("zh-")) return "zh-CN";
    return "en";
  }

  function interpolate(template, params) {
    if (!params || typeof template !== "string" || template.indexOf("{") === -1) {
      return template;
    }
    return template.replace(PLACEHOLDER_RE, function (full, name) {
      if (Object.prototype.hasOwnProperty.call(params, name) && params[name] !== undefined) {
        return String(params[name]);
      }
      return full;
    });
  }

  function t(key, params, fallback) {
    const raw = Object.prototype.hasOwnProperty.call(catalog, key)
      ? catalog[key]
      : fallback !== undefined
        ? fallback
        : key;
    return interpolate(String(raw), params);
  }

  function tp(key, count, params, fallback) {
    const allParams = Object.assign({ count: count }, params || {});
    const candidates = [];
    if (count === 0) candidates.push(key + ".zero");
    if (count === 1) candidates.push(key + ".one");
    candidates.push(key + ".other");
    candidates.push(key);
    for (let i = 0; i < candidates.length; i += 1) {
      const candidate = candidates[i];
      if (Object.prototype.hasOwnProperty.call(catalog, candidate)) {
        return interpolate(String(catalog[candidate]), allParams);
      }
    }
    return interpolate(String(fallback !== undefined ? fallback : key), allParams);
  }

  function resolveMessage(res, fallbackKey, fallbackText) {
    if (res && typeof res === "object") {
      if (typeof res.message_key === "string" && res.message_key) {
        const translated = t(res.message_key, res.message_params || null, null);
        if (translated && translated !== res.message_key) return translated;
      }
      if (typeof res.message === "string" && res.message) return res.message;
      if (typeof res.error === "string" && res.error) return res.error;
    }
    if (fallbackKey) return t(fallbackKey, null, fallbackText);
    return fallbackText || "";
  }

  function apply(root) {
    const scope = root || document;
    if (!scope || !scope.querySelectorAll) return;

    const nodes = scope.querySelectorAll("[data-i18n]");
    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i];
      const key = node.getAttribute("data-i18n");
      if (!key) continue;
      if (!node.dataset.i18nFallback) {
        node.dataset.i18nFallback = node.textContent || "";
      }
      const text = t(key, null, node.dataset.i18nFallback);
      if (node.tagName === "TITLE") {
        document.title = text;
      } else {
        node.textContent = text;
      }
    }

    const attrMappings = [
      ["data-i18n-aria-label", "aria-label"],
      ["data-i18n-placeholder", "placeholder"],
      ["data-i18n-title", "title"],
      ["data-i18n-alt", "alt"],
    ];
    for (let m = 0; m < attrMappings.length; m += 1) {
      const dataAttr = attrMappings[m][0];
      const targetAttr = attrMappings[m][1];
      const els = scope.querySelectorAll("[" + dataAttr + "]");
      for (let i = 0; i < els.length; i += 1) {
        const el = els[i];
        const key = el.getAttribute(dataAttr);
        if (!key) continue;
        const fallback = el.getAttribute(targetAttr) || "";
        el.setAttribute(targetAttr, t(key, null, fallback));
      }
    }
  }

  async function fetchJson(url) {
    const response = await fetch(url, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      credentials: "omit",
      redirect: "error",
    });
    if (!response.ok) return null;
    return response.json();
  }

  async function refresh() {
    let nextLocale = currentLocale;
    try {
      const info = await fetchJson("/api/locale");
      if (info && typeof info.resolved === "string") {
        nextLocale = normalizeLocale(info.resolved);
      } else if (info && typeof info.locale === "string") {
        nextLocale = normalizeLocale(info.locale);
      }
    } catch (_err) {
      // Offline or unreachable: keep detected fallback locale.
    }

    currentLocale = nextLocale;
    if (typeof document !== "undefined" && document.documentElement) {
      document.documentElement.lang = currentLocale;
    }

    if (loadedLocale !== currentLocale) {
      try {
        const data = await fetchJson("/locales/" + currentLocale + "/portal.json");
        if (data && typeof data === "object") {
          catalog = Object.assign(Object.create(null), data);
          loadedLocale = currentLocale;
        }
      } catch (_err) {
        // Offline: keep existing catalog or fallback literals.
      }
    }

    apply(document);
    if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
      try {
        window.dispatchEvent(
          new CustomEvent("oa:locale-ready", { detail: { locale: currentLocale } }),
        );
      } catch (_err) {
        // Ignore in minimal environments.
      }
    }
    return currentLocale;
  }

  const ready = refresh();

  const api = {
    ready: ready,
    locale: function () {
      return currentLocale;
    },
    t: t,
    tp: tp,
    resolveMessage: resolveMessage,
    apply: apply,
    refresh: refresh,
  };

  window.oaI18n = api;
  window.oaT = t;
  window.oaTp = tp;
})();
