// Shadow mode: the engine's local, off-by-default watcher that notices a task
// done many times and offers to turn it into a draft. These types mirror
// openadapt_desktop/shadow_mode.py. OpenAdapt never sends shadow mode data off
// this computer.

/** Whether Discovery observes now and, if not, the one thing it waits for. */
export interface DiscoveryBackground {
  level: string;
  observing: boolean;
  waiting_for: "org_policy" | "discovery_off" | "shadow_mode_off" | "paused" | null;
}

export interface ShadowStatus {
  /** False until the engine has answered, so the UI never guesses "off". */
  known: boolean;
  available: boolean;
  active: boolean;
  paused: boolean;
  /** The app-data folder that holds the buffer. */
  location: string | null;
  acknowledged_at: number | null;
  buffer_hours: number;
  work_domains: string[];
  keys_in_keychain: boolean;
  epoch_ends_at: number | null;
  watches: "recordings" | "background" | null;
  /** The worker runs, for Shadow mode, Discovery or both. */
  background_active: boolean;
  /** The person asked Shadow mode itself to observe in the background. */
  background_enabled: boolean;
  /** True while Discovery is one of the things the worker runs for. */
  discovery_observing: boolean;
  background_target_window: string | null;
  background_pause_on_call: boolean;
  background_excluded_apps: string[];
  background_paused_for_call: boolean;
  background_events_observed: number;
  pending: ShadowPrompt[];
}

export interface ShadowPromptAction {
  id: "review_draft" | "ignore";
  label: string;
}

/** Generic text only: never an app, a page, a field, or a value. */
export interface ShadowPrompt {
  motif_id: string;
  count: number;
  title: string;
  body: string;
  actions: ShadowPromptAction[];
}

export interface ShadowNotice {
  version: string;
  sha256: string;
  title: string;
  intro: string;
  sections: { heading: string; items: string[] }[];
  acknowledge_label: string;
  decline_label: string;
  purge_and_disable_label: string;
  text: string;
}

export interface ShadowDecision {
  motif_id: string;
  action: string;
  draft_path?: string;
  episodes?: number;
  next?: string;
}

export const SHADOW_OFF: ShadowStatus = {
  known: true,
  available: false,
  active: false,
  paused: false,
  location: null,
  acknowledged_at: null,
  buffer_hours: 24,
  work_domains: [],
  keys_in_keychain: false,
  epoch_ends_at: null,
  watches: null,
  background_active: false,
  background_enabled: false,
  discovery_observing: false,
  background_target_window: null,
  background_pause_on_call: true,
  background_excluded_apps: [
    "1Password",
    "Bitwarden",
    "KeePass",
    "KeePassXC",
    "Keychain Access",
    "Windows Security",
  ],
  background_paused_for_call: false,
  background_events_observed: 0,
  pending: [],
};

/** Before the engine answers. Shown as "checking", never as off. */
export const SHADOW_UNKNOWN: ShadowStatus = { ...SHADOW_OFF, known: false };

/** Read a status payload defensively. No payload means not known yet. */
export function readShadowStatus(raw: unknown): ShadowStatus {
  if (!raw || typeof raw !== "object") return SHADOW_UNKNOWN;
  const r = raw as Partial<ShadowStatus>;
  const active = r.available === true && r.active === true;
  return {
    known: true,
    available: r.available === true,
    active,
    paused: active && r.paused === true,
    location: typeof r.location === "string" ? r.location : null,
    acknowledged_at: typeof r.acknowledged_at === "number" ? r.acknowledged_at : null,
    buffer_hours: typeof r.buffer_hours === "number" ? r.buffer_hours : 24,
    work_domains: Array.isArray(r.work_domains) ? r.work_domains.map(String) : [],
    keys_in_keychain: r.keys_in_keychain === true,
    epoch_ends_at: typeof r.epoch_ends_at === "number" ? r.epoch_ends_at : null,
    watches:
      r.watches === "background"
        ? "background"
        : r.watches === "recordings"
          ? "recordings"
          : null,
    background_active: active && r.background_active === true,
    // An older engine reports only whether the worker runs.
    background_enabled: active && (r.background_enabled ?? r.background_active) === true,
    discovery_observing:
      active &&
      (raw as { discovery?: Partial<DiscoveryBackground> }).discovery?.observing === true,
    background_target_window:
      typeof r.background_target_window === "string"
        ? r.background_target_window
        : null,
    background_pause_on_call: r.background_pause_on_call !== false,
    background_excluded_apps: Array.isArray(r.background_excluded_apps)
      ? r.background_excluded_apps.map(String)
      : SHADOW_OFF.background_excluded_apps,
    background_paused_for_call: active && r.background_paused_for_call === true,
    background_events_observed:
      typeof r.background_events_observed === "number"
        ? r.background_events_observed
        : 0,
    pending: Array.isArray(r.pending) ? r.pending.filter(isPrompt) : [],
  };
}

export function isPrompt(raw: unknown): raw is ShadowPrompt {
  if (!raw || typeof raw !== "object") return false;
  const p = raw as Partial<ShadowPrompt>;
  return (
    typeof p.motif_id === "string" &&
    typeof p.count === "number" &&
    typeof p.title === "string" &&
    typeof p.body === "string" &&
    Array.isArray(p.actions)
  );
}

/** Split what a person typed into domain names: commas, spaces, or lines. */
export function parseDomains(text: string): string[] {
  const seen = new Set<string>();
  for (const part of text.split(/[\s,]+/)) {
    const d = part.trim().toLowerCase().replace(/^https?:\/\//, "").replace(/\/.*$/, "");
    if (d) seen.add(d);
  }
  return [...seen];
}

/** A local date and time for an epoch-seconds value. */
export function formatWhen(epochSeconds: number | null): string {
  if (epochSeconds == null) return "not recorded";
  return new Date(epochSeconds * 1000).toLocaleString();
}
