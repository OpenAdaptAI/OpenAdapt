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

const TRAY_ID: &str = "openadapt-desktop-tray";
const TOOLTIP: &str = "OpenAdapt Desktop";
const RUNNER_TOOLTIP: &str = "OpenAdapt Workstation Runner";

/// Menu specification for `workstation-runner` mode: `(id, label, enabled)`.
/// Deliberately contains zero authoring or recording items (no Start Recording).
pub const RUNNER_MENU_SPEC: &[(&str, &str, bool)] = &[
    ("runner-status", "Status: Workstation Runner", false),
    ("runner-pause", "Pause", true),
    ("runner-resume", "Resume", true),
    ("runner-stop", "Stop", true),
    ("runner-diagnostics", "Diagnostics", true),
    ("quit", "Quit", true),
];

/// The tray's shadow-mode status line and pause item, kept so they can change.
pub struct ShadowTrayItem(pub Mutex<Option<(MenuItem<Wry>, MenuItem<Wry>)>>);

/// Menu text, tooltip, and macOS title for one shadow-mode state. `active`
/// is None until the engine has reported a state.
pub fn shadow_labels(
    active: Option<bool>,
    paused: bool,
) -> (&'static str, &'static str, Option<&'static str>) {
    match (active, paused) {
        (None, _) => ("Shadow mode: checking…", TOOLTIP, None),
        (Some(true), true) => (
            "Shadow mode: paused",
            "OpenAdapt Desktop: shadow mode is paused",
            Some("Shadow paused"),
        ),
        (Some(true), false) => (
            "Shadow mode: on",
            "OpenAdapt Desktop: shadow mode is on",
            Some("Shadow"),
        ),
        (Some(false), _) => ("Shadow mode: off", TOOLTIP, None),
    }
}

/// Text of the pause item, and whether it can be clicked.
pub fn shadow_pause_label(active: Option<bool>, paused: bool) -> (&'static str, bool) {
    match (active, paused) {
        (Some(true), true) => ("Resume shadow mode", true),
        (Some(true), false) => ("Pause shadow mode", true),
        _ => ("Pause shadow mode", false),
    }
}

/// Build the minimal tray icon + context menu for the default authoring studio.
#[allow(dead_code)]
pub fn setup_tray(app: &App) -> Result<(), Box<dyn std::error::Error>> {
    setup_tray_for_mode(app, false)
}

/// Build the tray icon + context menu for either authoring-studio or
/// enterprise workstation-runner mode.
pub fn setup_tray_for_mode(app: &App, runner_mode: bool) -> Result<(), Box<dyn std::error::Error>> {
    if runner_mode {
        return setup_runner_tray(app);
    }
    let show = MenuItem::with_id(app, "show", "Open OpenAdapt", true, None::<&str>)?;
    let (label, _, _) = shadow_labels(None, false);
    let shadow = MenuItem::with_id(app, "shadow-status", label, false, None::<&str>)?;
    let (pause_label, pause_enabled) = shadow_pause_label(None, false);
    let shadow_pause = MenuItem::with_id(
        app,
        "shadow-pause",
        pause_label,
        pause_enabled,
        None::<&str>,
    )?;
    let shadow_settings = MenuItem::with_id(
        app,
        "shadow-settings",
        "Shadow mode settings…",
        true,
        None::<&str>,
    )?;
    let quit = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
    let menu = Menu::with_items(
        app,
        &[&show, &shadow, &shadow_pause, &shadow_settings, &quit],
    )?;
    app.manage(ShadowTrayItem(Mutex::new(Some((shadow, shadow_pause)))));

    TrayIconBuilder::with_id(TRAY_ID)
        .tooltip(TOOLTIP)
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

fn setup_runner_tray(app: &App) -> Result<(), Box<dyn std::error::Error>> {
    let mut items: Vec<MenuItem<Wry>> = Vec::with_capacity(RUNNER_MENU_SPEC.len());
    for &(id, label, enabled) in RUNNER_MENU_SPEC {
        items.push(MenuItem::with_id(app, id, label, enabled, None::<&str>)?);
    }
    let item_refs: Vec<&dyn tauri::menu::IsMenuItem<Wry>> = items
        .iter()
        .map(|item| item as &dyn tauri::menu::IsMenuItem<Wry>)
        .collect();
    let menu = Menu::with_items(app, &item_refs)?;

    TrayIconBuilder::with_id(TRAY_ID)
        .tooltip(RUNNER_TOOLTIP)
        .icon(
            app.default_window_icon()
                .cloned()
                .ok_or("missing default window icon")?,
        )
        .menu(&menu)
        .show_menu_on_left_click(true)
        .on_menu_event(|app, event| {
            use tauri::Emitter;
            match event.id.as_ref() {
                "runner-pause" => {
                    let _ = app.emit("tray://runner-pause", ());
                    dispatch_runner_command(app, "runner_pause");
                }
                "runner-resume" => {
                    let _ = app.emit("tray://runner-resume", ());
                    dispatch_runner_command(app, "runner_resume");
                }
                "runner-stop" => {
                    let _ = app.emit("tray://runner-stop", ());
                    dispatch_runner_command(app, "runner_disable");
                }
                "runner-diagnostics" => {
                    let _ = app.emit("tray://runner-diagnostics", ());
                }
                "quit" => {
                    app.exit(0);
                }
                _ => {}
            }
        })
        .build(app)?;

    Ok(())
}

fn dispatch_runner_command(app: &AppHandle, cmd: &'static str) {
    if let Some(sidecar) = app.try_state::<crate::sidecar::SidecarHandle>() {
        let engine = sidecar.0.clone();
        tauri::async_runtime::spawn(async move {
            let _ = engine.send_command(cmd, serde_json::json!({})).await;
        });
    }
}

fn show_main(app: &AppHandle) {
    crate::window::show_main(app);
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
    let (label, tooltip, title) = shadow_labels(active, paused);
    let (pause_label, pause_enabled) = shadow_pause_label(active, paused);
    if let Some(state) = app.try_state::<ShadowTrayItem>() {
        if let Some((item, pause)) = state.0.lock().map_err(|e| e.to_string())?.as_ref() {
            item.set_text(label).map_err(|e| e.to_string())?;
            pause.set_text(pause_label).map_err(|e| e.to_string())?;
            pause
                .set_enabled(pause_enabled)
                .map_err(|e| e.to_string())?;
        }
    }
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        tray.set_tooltip(Some(tooltip)).map_err(|e| e.to_string())?;
        #[cfg(target_os = "macos")]
        tray.set_title(title).map_err(|e| e.to_string())?;
        #[cfg(not(target_os = "macos"))]
        let _ = title;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{shadow_labels, shadow_pause_label, RUNNER_MENU_SPEC};

    #[test]
    fn runner_tray_menu_has_runner_controls_and_zero_recording_items() {
        let labels: Vec<&str> = RUNNER_MENU_SPEC
            .iter()
            .map(|(_, label, _)| *label)
            .collect();
        assert_eq!(
            labels,
            vec![
                "Status: Workstation Runner",
                "Pause",
                "Resume",
                "Stop",
                "Diagnostics",
                "Quit",
            ]
        );
        assert!(!RUNNER_MENU_SPEC[0].2, "status line must not be clickable");
        for &(_, label, _) in RUNNER_MENU_SPEC {
            let lower = label.to_ascii_lowercase();
            assert!(
                !lower.contains("record"),
                "unexpected recording item: {label}"
            );
            assert!(!lower.contains("shadow"), "unexpected shadow item: {label}");
        }
    }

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
}
