// React i18n context for OpenAdapt Desktop.
//
// Initializes from the Python backend `get_locale` IPC (falling back to
// navigator.language -> "en" in jsdom tests). On `setLocale()`, updates React
// state immediately for instant hot-switch, updates document.documentElement.lang,
// persists via Python `set_locale` IPC, and updates the Tauri native tray via
// `invoke("set_tray_locale", { locale })` when running in Tauri.
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { invoke } from "@tauri-apps/api/core";
import { engineTry, inTauri } from "../lib/engine";
import {
  DEFAULT_LOCALE,
  DEFAULT_NAMESPACE,
  detectSystemLocale,
  normalizeLocale,
  normalizePreference,
  resolveLocale,
  setActiveLocale,
  t as coreT,
  tp as coreTp,
  type I18nParams,
  type Locale,
  type LocalePreference,
} from "./core";

export interface BackendLocaleResponse {
  ok?: boolean;
  locale?: string;
  configured?: string;
  preference?: string;
  resolved?: string;
}

export interface I18nContextValue {
  locale: Locale;
  preference: LocalePreference;
  systemLocale: Locale;
  setLocale: (next: LocalePreference) => Promise<void>;
  t: (key: string, params?: I18nParams) => string;
  tp: (key: string, count: number, params?: I18nParams) => string;
}

const defaultContextValue: I18nContextValue = {
  locale: DEFAULT_LOCALE,
  preference: "auto",
  systemLocale: DEFAULT_LOCALE,
  setLocale: async () => {},
  t: (key, params) => coreT(key, params, { locale: DEFAULT_LOCALE, ns: DEFAULT_NAMESPACE }),
  tp: (key, count, params) =>
    coreTp(key, count, params, { locale: DEFAULT_LOCALE, ns: DEFAULT_NAMESPACE }),
};

const I18nContext = createContext<I18nContextValue>(defaultContextValue);

function parseBackendLocale(
  response: BackendLocaleResponse | null | undefined,
): { preference: LocalePreference; locale: Locale } | null {
  if (!response || typeof response !== "object") return null;
  const rawPref = response.configured ?? response.preference ?? response.locale;
  const rawResolved = response.resolved ?? response.locale;
  if (!rawPref && !rawResolved) return null;

  const preference = normalizePreference(rawPref ?? "auto");
  const locale =
    rawResolved && rawResolved !== "auto"
      ? normalizeLocale(rawResolved)
      : resolveLocale(preference);
  return { preference, locale };
}

export function I18nProvider({
  children,
  initialLocale,
  initialPreference = "auto",
  syncBackend = true,
}: {
  children: ReactNode;
  initialLocale?: Locale;
  initialPreference?: LocalePreference;
  syncBackend?: boolean;
}) {
  const systemLocale = useMemo(() => detectSystemLocale(), []);
  const [preference, setPreference] = useState<LocalePreference>(() =>
    normalizePreference(initialPreference),
  );
  const [locale, setLocaleState] = useState<Locale>(() =>
    initialLocale
      ? normalizeLocale(initialLocale)
      : resolveLocale(normalizePreference(initialPreference), systemLocale),
  );

  // Keep module-level activeLocale in sync synchronously during render so pure
  // helpers in src/lib/ (tasks.ts, outcomes.ts, etc.) pick up the active locale.
  setActiveLocale(locale);

  // Sync <html lang="..."> whenever the active locale changes, and reset
  // activeLocale to "en" on unmount so isolated tests stay deterministic.
  useEffect(() => {
    setActiveLocale(locale);
    if (typeof document !== "undefined" && document.documentElement) {
      document.documentElement.lang = locale;
    }
  }, [locale]);

  useEffect(() => {
    return () => {
      setActiveLocale(DEFAULT_LOCALE);
    };
  }, []);

  // Hydrate persisted locale from the Python backend on mount.
  useEffect(() => {
    if (!syncBackend || initialLocale) return;
    let active = true;
    void engineTry<BackendLocaleResponse | null>("get_locale", {}, null).then(
      (response) => {
        if (!active) return;
        const parsed = parseBackendLocale(response);
        if (!parsed) return;
        setPreference(parsed.preference);
        setLocaleState(parsed.locale);
        if (inTauri()) {
          void invoke("set_tray_locale", { locale: parsed.locale }).catch(() => {});
        }
      },
    );
    return () => {
      active = false;
    };
  }, [syncBackend, initialLocale]);

  const setLocale = useCallback(
    async (next: LocalePreference) => {
      const nextPref = normalizePreference(next);
      const nextResolved = resolveLocale(nextPref, systemLocale);

      // Update React state and <html lang> immediately for instant hot-switch.
      setPreference(nextPref);
      setLocaleState(nextResolved);
      if (typeof document !== "undefined" && document.documentElement) {
        document.documentElement.lang = nextResolved;
      }

      // Persist in Python backend and sync native Tauri tray in parallel.
      const tasks: Promise<unknown>[] = [
        engineTry("set_locale", { locale: nextPref }, null),
      ];
      if (inTauri()) {
        tasks.push(
          invoke("set_tray_locale", { locale: nextResolved }).catch(() => {}),
        );
      }
      await Promise.all(tasks);
    },
    [systemLocale],
  );

  const t = useCallback(
    (key: string, params?: I18nParams) =>
      coreT(key, params, { locale, ns: DEFAULT_NAMESPACE }),
    [locale],
  );

  const tp = useCallback(
    (key: string, count: number, params?: I18nParams) =>
      coreTp(key, count, params, { locale, ns: DEFAULT_NAMESPACE }),
    [locale],
  );

  const value = useMemo<I18nContextValue>(
    () => ({
      locale,
      preference,
      systemLocale,
      setLocale,
      t,
      tp,
    }),
    [locale, preference, systemLocale, setLocale, t, tp],
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

/** Access current locale, stored preference, and hot-switch setter. */
export function useLocale(): Pick<
  I18nContextValue,
  "locale" | "preference" | "systemLocale" | "setLocale"
> {
  const ctx = useContext(I18nContext);
  return {
    locale: ctx.locale,
    preference: ctx.preference,
    systemLocale: ctx.systemLocale,
    setLocale: ctx.setLocale,
  };
}

/**
 * Translation hook with optional key prefix (namespace).
 * Example: `const { t } = useT("settings"); t("title")` -> looks up `"settings.title"`.
 */
export function useT(prefix?: string): {
  t: (key: string, params?: I18nParams) => string;
  tp: (key: string, count: number, params?: I18nParams) => string;
  locale: Locale;
} {
  const ctx = useContext(I18nContext);
  const t = useCallback(
    (key: string, params?: I18nParams) =>
      ctx.t(prefix ? `${prefix}.${key}` : key, params),
    [ctx, prefix],
  );
  const tp = useCallback(
    (key: string, count: number, params?: I18nParams) =>
      ctx.tp(prefix ? `${prefix}.${key}` : key, count, params),
    [ctx, prefix],
  );
  return { t, tp, locale: ctx.locale };
}
