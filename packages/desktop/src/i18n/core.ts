// Zero-dependency TypeScript i18n kernel for OpenAdapt Desktop.
//
// Follows the cross-stack flat dotted-key JSON protocol:
// - Supported built-in locales: "en", "zh-CN"
// - Interpolation: {name} (fail-safe: missing params stay as "{name}")
// - Pluralization: tp(key, count, params) using .zero / .one / .other suffixes
// - Fallback chain: external override (<locale>) -> builtin (<locale>)
//   -> external override ("en") -> builtin ("en") -> key
import enDesktop from "./locales/en/desktop.json";
import zhCnDesktop from "./locales/zh-CN/desktop.json";

export type Locale = "en" | "zh-CN";
export type LocalePreference = "auto" | Locale;
export type I18nParams = Record<string, string | number | boolean | null | undefined>;
export type Catalog = Record<string, string>;

export const SUPPORTED_LOCALES: readonly Locale[] = ["en", "zh-CN"] as const;
export const DEFAULT_LOCALE: Locale = "en";
export const DEFAULT_NAMESPACE = "desktop";

let activeLocale: Locale = DEFAULT_LOCALE;

/** Return the currently active UI locale (defaults to "en" in unit tests). */
export function getActiveLocale(): Locale {
  return activeLocale;
}

/** Update the module-level active locale (called by I18nProvider). */
export function setActiveLocale(locale: Locale): void {
  activeLocale = normalizeLocale(locale);
}

const builtinCatalogs: Record<Locale, Record<string, Catalog>> = {
  en: {
    desktop: enDesktop as Catalog,
  },
  "zh-CN": {
    desktop: zhCnDesktop as Catalog,
  },
};

const overrideCatalogs: Record<Locale, Record<string, Catalog>> = {
  en: {},
  "zh-CN": {},
};

/** Normalize any BCP-47 / POSIX locale tag to a supported built-in locale. */
export function normalizeLocale(raw: string | null | undefined): Locale {
  if (!raw || typeof raw !== "string") return DEFAULT_LOCALE;
  const cleaned = raw.trim().replace(/_/g, "-").toLowerCase();
  if (cleaned === "zh" || cleaned.startsWith("zh-")) {
    return "zh-CN";
  }
  return "en";
}

/** Normalize a user preference string ("auto" | "en" | "zh-CN"). */
export function normalizePreference(raw: string | null | undefined): LocalePreference {
  if (!raw || typeof raw !== "string") return "auto";
  const cleaned = raw.trim().toLowerCase();
  if (!cleaned || cleaned === "auto" || cleaned === "system") return "auto";
  return normalizeLocale(cleaned);
}

/** Detect the browser / OS locale via navigator.language. Defaults to "en". */
export function detectSystemLocale(): Locale {
  if (typeof navigator === "undefined") return DEFAULT_LOCALE;
  const candidate =
    (Array.isArray(navigator.languages) && navigator.languages[0]) ||
    navigator.language ||
    "";
  return normalizeLocale(candidate);
}

/** Resolve a preference ("auto" | "en" | "zh-CN") to a concrete Locale. */
export function resolveLocale(
  preference: LocalePreference,
  systemLocale?: string | null,
): Locale {
  if (preference === "auto") {
    return systemLocale ? normalizeLocale(systemLocale) : detectSystemLocale();
  }
  return normalizeLocale(preference);
}

/** Register an additional built-in namespace catalog (e.g., "common"). */
export function registerCatalog(locale: Locale, ns: string, entries: Catalog): void {
  builtinCatalogs[locale][ns] = {
    ...(builtinCatalogs[locale][ns] ?? {}),
    ...entries,
  };
}

/** Register external override entries for a locale + namespace. */
export function registerOverrides(locale: Locale, ns: string, entries: Catalog): void {
  overrideCatalogs[locale][ns] = {
    ...(overrideCatalogs[locale][ns] ?? {}),
    ...entries,
  };
}

/** Clear all external override catalogs (primarily for tests). */
export function clearOverrides(): void {
  overrideCatalogs.en = {};
  overrideCatalogs["zh-CN"] = {};
}

/** Fail-safe {var} interpolation matching Python and Rust implementations. */
export function interpolate(template: string, params?: I18nParams): string {
  if (!params) return template;
  return template.replace(/\{([a-zA-Z0-9_]+)\}/g, (match, name: string) => {
    if (!Object.prototype.hasOwnProperty.call(params, name)) return match;
    const value = params[name];
    if (value === undefined || value === null) return match;
    return String(value);
  });
}

function lookupRaw(key: string, locale: Locale, ns: string): string | undefined {
  const fromOverride = overrideCatalogs[locale]?.[ns]?.[key];
  if (typeof fromOverride === "string") return fromOverride;

  const fromBuiltin = builtinCatalogs[locale]?.[ns]?.[key];
  if (typeof fromBuiltin === "string") return fromBuiltin;

  if (locale !== DEFAULT_LOCALE) {
    const enOverride = overrideCatalogs[DEFAULT_LOCALE]?.[ns]?.[key];
    if (typeof enOverride === "string") return enOverride;

    const enBuiltin = builtinCatalogs[DEFAULT_LOCALE]?.[ns]?.[key];
    if (typeof enBuiltin === "string") return enBuiltin;
  }

  return undefined;
}

/** Translate a flat dotted key with optional {var} interpolation. */
export function t(
  key: string,
  params?: I18nParams,
  options?: { locale?: Locale; ns?: string },
): string {
  const locale = options?.locale ? normalizeLocale(options.locale) : DEFAULT_LOCALE;
  const ns = options?.ns ?? DEFAULT_NAMESPACE;
  const template = lookupRaw(key, locale, ns);
  if (template === undefined) {
    return key;
  }
  return interpolate(template, params);
}

/** Translate a pluralized key using .zero / .one / .other suffixes. */
export function tp(
  key: string,
  count: number,
  params?: I18nParams,
  options?: { locale?: Locale; ns?: string },
): string {
  const locale = options?.locale ? normalizeLocale(options.locale) : DEFAULT_LOCALE;
  const ns = options?.ns ?? DEFAULT_NAMESPACE;
  const merged: I18nParams = { count, ...(params ?? {}) };

  const candidates: string[] = [];
  if (count === 0) {
    candidates.push(`${key}.zero`);
  }
  if (locale === "en" && count === 1) {
    candidates.push(`${key}.one`);
  }
  candidates.push(`${key}.other`, key);

  for (const candidate of candidates) {
    const template = lookupRaw(candidate, locale, ns);
    if (template !== undefined) {
      return interpolate(template, merged);
    }
  }
  return key;
}

/** Return the display name of a concrete locale in its own script. */
export function localeNativeLabel(locale: Locale): string {
  return locale === "zh-CN" ? "简体中文" : "English";
}
