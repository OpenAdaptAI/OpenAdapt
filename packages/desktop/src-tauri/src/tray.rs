// Minimal in-window system tray for OpenAdapt Desktop.
//
// NOTE ON SCOPE: the always-on, cross-platform status tray (recording/sync/break
// badge, quick actions, cloud count poll) is a SEPARATE application — the
// `openadapt-tray` repo (pystray, owned by workstream W3). It talks to this
// desktop app over a localhost loopback socket (spec §3d).
//
// This module therefore keeps only a lightweight Tauri tray so the desktop app
// itself is reachable from the menu bar (show window / quit). The rich status
// model lives in the standalone tray, not here.
//
// The recording indicator remains a compliance requirement wherever a tray is
// shown: the tooltip reflects whether recording is active.
//
// Shadow mode (off by default) has its own indicator here, because a person
// must be able to see at a glance that it is on: a menu line that reads
// "Shadow mode: on", "paused", "off", or "checking" until the engine answers,
// the tooltip, and on macOS a short title next to the icon. The window sets
// it through `set_shadow_tray_status` from the engine's shadow state. The
// status line is not clickable: turning shadow mode on needs the notice in
// the window, and "Shadow mode settings" opens that window. "Pause shadow
// mode" (or "Resume shadow mode") asks the window to pause or resume, so a
// person can pause it from the menu bar before viewing sensitive material.

use std::sync::Mutex;

use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    App, AppHandle, Manager, Wry,
};

use crate::i18n;

const TRAY_ID: &str = "openadapt-desktop-tray";

struct TrayStateInner {
    show: MenuItem<Wry>,
    shadow_status: MenuItem<Wry>,
    shadow_pause: MenuItem<Wry>,
    shadow_settings: MenuItem<Wry>,
    quit: MenuItem<Wry>,
    active: Option<bool>,
    paused: bool,
    locale: &'static str,
}

/// All five tray menu item handles, the current shadow-mode state, and the
/// active locale, kept so both shadow updates and locale switches can update
/// the native tray in place without restarting.
pub struct TrayState(Mutex<Option<TrayStateInner>>);

/// Static menu labels `(show, shadow_settings, quit)` for `locale`.
pub fn static_menu_labels_for_locale(locale: &str) -> (&'static str, &'static str, &'static str) {
    (
        i18n::t(locale, "tray.open_openadapt"),
        i18n::t(locale, "tray.shadow.settings"),
        i18n::t(locale, "tray.quit"),
    )
}

/// Menu text, tooltip, and macOS title for one shadow-mode state in `locale`.
/// `active` is `None` until the engine has reported a state.
pub fn shadow_labels_for_locale(
    locale: &str,
    active: Option<bool>,
    paused: bool,
) -> (&'static str, &'static str, Option<&'static str>) {
    match (active, paused) {
        (None, _) => (
            i18n::t(locale, "tray.shadow.checking"),
            i18n::t(locale, "tray.tooltip.default"),
            None,
        ),
        (Some(true), true) => (
            i18n::t(locale, "tray.shadow.paused"),
            i18n::t(locale, "tray.tooltip.shadow_paused"),
            Some(i18n::t(locale, "tray.title.shadow_paused")),
        ),
        (Some(true), false) => (
            i18n::t(locale, "tray.shadow.on"),
            i18n::t(locale, "tray.tooltip.shadow_on"),
            Some(i18n::t(locale, "tray.title.shadow_on")),
        ),
        (Some(false), _) => (
            i18n::t(locale, "tray.shadow.off"),
            i18n::t(locale, "tray.tooltip.default"),
            None,
        ),
    }
}

/// Menu text, tooltip, and macOS title for one shadow-mode state (English
/// default; kept for backward compatibility). `active` is `None` until the
/// engine has reported a state.
pub fn shadow_labels(
    active: Option<bool>,
    paused: bool,
) -> (&'static str, &'static str, Option<&'static str>) {
    shadow_labels_for_locale(i18n::LOCALE_EN, active, paused)
}

/// Text of the pause item and whether it can be clicked, in `locale`.
pub fn shadow_pause_label_for_locale(
    locale: &str,
    active: Option<bool>,
    paused: bool,
) -> (&'static str, bool) {
    match (active, paused) {
        (Some(true), true) => (i18n::t(locale, "tray.shadow.resume"), true),
        (Some(true), false) => (i18n::t(locale, "tray.shadow.pause"), true),
        _ => (i18n::t(locale, "tray.shadow.pause"), false),
    }
}

/// Text of the pause item, and whether it can be clicked (English default;
/// kept for backward compatibility).
pub fn shadow_pause_label(active: Option<bool>, paused: bool) -> (&'static str, bool) {
    shadow_pause_label_for_locale(i18n::LOCALE_EN, active, paused)
}

/// Build the minimal tray icon + context menu.
pub fn setup_tray(app: &App) -> Result<(), Box<dyn std::error::Error>> {
    let locale = i18n::LOCALE_EN;
    let (show_label, settings_label, quit_label) = static_menu_labels_for_locale(locale);
    let show = MenuItem::with_id(app, "show", show_label, true, None::<&str>)?;
    let (label, tooltip, _) = shadow_labels_for_locale(locale, None, false);
    let shadow = MenuItem::with_id(app, "shadow-status", label, false, None::<&str>)?;
    let (pause_label, pause_enabled) = shadow_pause_label_for_locale(locale, None, false);
    let shadow_pause = MenuItem::with_id(
        app,
        "shadow-pause",
        pause_label,
        pause_enabled,
        None::<&str>,
    )?;
    let shadow_settings =
        MenuItem::with_id(app, "shadow-settings", settings_label, true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", quit_label, true, None::<&str>)?;
    let menu = Menu::with_items(
        app,
        &[&show, &shadow, &shadow_pause, &shadow_settings, &quit],
    )?;
    app.manage(TrayState(Mutex::new(Some(TrayStateInner {
        show,
        shadow_status: shadow,
        shadow_pause,
        shadow_settings,
        quit,
        active: None,
        paused: false,
        locale,
    }))));

    TrayIconBuilder::with_id(TRAY_ID)
        .tooltip(tooltip)
        .icon(
            app.default_window_icon()
                .cloned()
                .ok_or("missing default window icon")?,
        )
        .menu(&menu)
        .show_menu_on_left_click(true)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => show_main(app),
            "shadow-pause" => {
                use tauri::Emitter;
                let _ = app.emit("tray://toggle-shadow-pause", ());
            }
            "shadow-settings" => {
                show_main(app);
                use tauri::Emitter;
                let _ = app.emit("tray://open-shadow-settings", ());
            }
            "quit" => {
                app.exit(0);
            }
            _ => {}
        })
        .build(app)?;

    Ok(())
}

fn show_main(app: &AppHandle) {
    crate::window::show_main(app);
}

fn apply_tray_chrome(app: &AppHandle, tooltip: &str, title: Option<&str>) -> Result<(), String> {
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        tray.set_tooltip(Some(tooltip)).map_err(|e| e.to_string())?;
        #[cfg(target_os = "macos")]
        tray.set_title(title).map_err(|e| e.to_string())?;
        #[cfg(not(target_os = "macos"))]
        let _ = title;
    }
    Ok(())
}

/// Reflect shadow mode's on/off state in the tray. Called by the window
/// whenever the engine reports a shadow state.
#[tauri::command]
pub fn set_shadow_tray_status(
    app: AppHandle,
    active: Option<bool>,
    paused: Option<bool>,
) -> Result<(), String> {
    let paused = paused.unwrap_or(false);
    let mut locale = i18n::LOCALE_EN;

    if let Some(state) = app.try_state::<TrayState>() {
        let mut guard = state.0.lock().map_err(|e| e.to_string())?;
        if let Some(inner) = guard.as_mut() {
            inner.active = active;
            inner.paused = paused;
            locale = inner.locale;
            let (label, _, _) = shadow_labels_for_locale(locale, active, paused);
            let (pause_label, pause_enabled) =
                shadow_pause_label_for_locale(locale, active, paused);
            inner
                .shadow_status
                .set_text(label)
                .map_err(|e| e.to_string())?;
            inner
                .shadow_pause
                .set_text(pause_label)
                .map_err(|e| e.to_string())?;
            inner
                .shadow_pause
                .set_enabled(pause_enabled)
                .map_err(|e| e.to_string())?;
        }
    }

    let (_, tooltip, title) = shadow_labels_for_locale(locale, active, paused);
    apply_tray_chrome(&app, tooltip, title)
}

/// Live-update all five tray menu items, tooltip, and macOS status-bar title
/// to `locale` without restarting the application.
pub fn set_tray_locale(app: &AppHandle, locale: &str) -> Result<(), String> {
    let normalized = i18n::normalize_locale(locale);
    let mut active = None;
    let mut paused = false;

    if let Some(state) = app.try_state::<TrayState>() {
        let mut guard = state.0.lock().map_err(|e| e.to_string())?;
        if let Some(inner) = guard.as_mut() {
            inner.locale = normalized;
            active = inner.active;
            paused = inner.paused;

            let (show_label, settings_label, quit_label) =
                static_menu_labels_for_locale(normalized);
            let (shadow_label, _, _) = shadow_labels_for_locale(normalized, active, paused);
            let (pause_label, pause_enabled) =
                shadow_pause_label_for_locale(normalized, active, paused);

            inner.show.set_text(show_label).map_err(|e| e.to_string())?;
            inner
                .shadow_status
                .set_text(shadow_label)
                .map_err(|e| e.to_string())?;
            inner
                .shadow_pause
                .set_text(pause_label)
                .map_err(|e| e.to_string())?;
            inner
                .shadow_pause
                .set_enabled(pause_enabled)
                .map_err(|e| e.to_string())?;
            inner
                .shadow_settings
                .set_text(settings_label)
                .map_err(|e| e.to_string())?;
            inner.quit.set_text(quit_label).map_err(|e| e.to_string())?;
        }
    }

    let (_, tooltip, title) = shadow_labels_for_locale(normalized, active, paused);
    apply_tray_chrome(app, tooltip, title)
}

#[cfg(test)]
mod tests {
    use super::{
        shadow_labels, shadow_labels_for_locale, shadow_pause_label, shadow_pause_label_for_locale,
        static_menu_labels_for_locale,
    };

    #[test]
    fn shadow_indicator_says_on_paused_off_or_checking() {
        let (on, on_tip, on_title) = shadow_labels(Some(true), false);
        assert!(on.ends_with("on") && on_tip.contains("shadow mode is on"));
        assert_eq!(on_title, Some("Shadow"));
        let (paused, paused_tip, _) = shadow_labels(Some(true), true);
        assert!(paused.ends_with("paused") && paused_tip.contains("paused"));
        let (off, _, off_title) = shadow_labels(Some(false), false);
        assert!(off.ends_with("off"));
        assert_eq!(off_title, None);
        let (unknown, _, _) = shadow_labels(None, false);
        assert!(unknown.contains("checking"));
    }

    #[test]
    fn pause_item_is_clickable_only_while_on() {
        assert_eq!(
            shadow_pause_label(Some(true), false),
            ("Pause shadow mode", true)
        );
        assert_eq!(
            shadow_pause_label(Some(true), true),
            ("Resume shadow mode", true)
        );
        assert!(!shadow_pause_label(Some(false), false).1);
        assert!(!shadow_pause_label(None, false).1);
    }

    #[test]
    fn zh_cn_tray_labels_tooltips_and_titles_match_locale() {
        assert_eq!(
            static_menu_labels_for_locale("zh-CN"),
            ("打开 OpenAdapt", "影子模式设置…", "退出")
        );
        assert_eq!(
            shadow_labels_for_locale("zh-CN", None, false),
            ("影子模式：检查中…", "OpenAdapt Desktop", None)
        );
        assert_eq!(
            shadow_labels_for_locale("zh-CN", Some(true), false),
            (
                "影子模式：已开启",
                "OpenAdapt Desktop：影子模式已开启",
                Some("影子"),
            )
        );
        assert_eq!(
            shadow_labels_for_locale("zh-CN", Some(true), true),
            (
                "影子模式：已暂停",
                "OpenAdapt Desktop：影子模式已暂停",
                Some("影子已暂停"),
            )
        );
        assert_eq!(
            shadow_labels_for_locale("zh-CN", Some(false), false),
            ("影子模式：已关闭", "OpenAdapt Desktop", None)
        );
        assert_eq!(
            shadow_pause_label_for_locale("zh", Some(true), false),
            ("暂停影子模式", true)
        );
        assert_eq!(
            shadow_pause_label_for_locale("zh-CN", Some(true), true),
            ("恢复影子模式", true)
        );
        assert_eq!(
            shadow_pause_label_for_locale("zh-CN", Some(false), false),
            ("暂停影子模式", false)
        );
    }

    #[test]
    fn unknown_locale_falls_back_to_english_tray_labels() {
        assert_eq!(
            static_menu_labels_for_locale("fr-FR"),
            ("Open OpenAdapt", "Shadow mode settings…", "Quit")
        );
        assert_eq!(
            shadow_labels_for_locale("fr-FR", Some(true), false),
            shadow_labels(Some(true), false)
        );
        assert_eq!(
            shadow_pause_label_for_locale("fr-FR", Some(true), true),
            shadow_pause_label(Some(true), true)
        );
    }
}
