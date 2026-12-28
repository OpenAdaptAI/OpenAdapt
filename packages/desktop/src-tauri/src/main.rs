// OpenAdapt Desktop - Tauri entry point
//
// This is the main entry point for the Tauri application shell.
// It initializes the (minimal) system tray, registers IPC commands, spawns the
// Python sidecar for the recording/compile/replay engine, and exposes the
// generic `engine_invoke` bridge the frontend uses to drive the loop
// (record -> compile -> replay -> teach) and auth (login/paste) over the
// sidecar's JSON-lines protocol.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod commands;
mod ffmpeg;
mod pairing;
mod sidecar;
mod tray;
mod window;

use std::sync::Arc;

use sidecar::{SidecarHandle, SidecarInner};
use tauri::Manager;

/// Runtime mode for the Tauri desktop shell.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WorkstationMode {
    /// Default authoring studio: shows the main window and provisions FFmpeg.
    AuthoringStudio,
    /// Enterprise workstation-runner: tray-only, no main authoring window,
    /// no automatic FFmpeg/recording dependency provisioning.
    WorkstationRunner,
}

impl WorkstationMode {
    pub fn is_runner(self) -> bool {
        matches!(self, Self::WorkstationRunner)
    }
}

fn parse_workstation_mode<I, S>(args: I, env_val: Option<&str>) -> WorkstationMode
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut iter = args.into_iter();
    while let Some(arg) = iter.next() {
        let s = arg.as_ref();
        if let Some(val) = s.strip_prefix("--mode=") {
            if val.trim().eq_ignore_ascii_case("workstation-runner") {
                return WorkstationMode::WorkstationRunner;
            }
        } else if s == "--mode" {
            if let Some(next) = iter.next() {
                if next
                    .as_ref()
                    .trim()
                    .eq_ignore_ascii_case("workstation-runner")
                {
                    return WorkstationMode::WorkstationRunner;
                }
            }
        }
    }
    if env_val.is_some_and(|v| v.trim().eq_ignore_ascii_case("workstation-runner")) {
        return WorkstationMode::WorkstationRunner;
    }
    WorkstationMode::AuthoringStudio
}

fn detect_workstation_mode() -> WorkstationMode {
    let env_val = std::env::var("OPENADAPT_WORKSTATION_MODE").ok();
    parse_workstation_mode(std::env::args(), env_val.as_deref())
}

fn main() {
    let workstation_mode = detect_workstation_mode();
    if workstation_mode.is_runner() {
        // The engine inherits this. Started with `--mode`, it would otherwise
        // not know it is a runner that may contact only pinned addresses.
        std::env::set_var("OPENADAPT_WORKSTATION_MODE", "workstation-runner");
    }
    let engine = Arc::new(SidecarInner::default());
    let engine_for_exit = engine.clone();
    let pairing_links = Arc::new(pairing::PairingLinkState::default());

    let context = tauri::generate_context!();

    // The updater plugin's config (`plugins.updater`: pubkey + endpoints) is a
    // required struct: when the key is absent, Tauri hands the plugin JSON
    // `null` and config deserialization fails, aborting every launch with
    // `PluginInitialization("updater", ... invalid type: null ...)` (#26).
    // Our release guard test deliberately forbids an updater feed until a
    // signing-key lifecycle exists
    // (tests/test_native_release.py::test_updater_feed_is_disabled_until_signing_key_lifecycle_exists),
    // so register the plugin only when a valid config is present. The day the
    // config lands, the updater turns on with no Rust change; until then
    // `updater_available` returns false and Settings offers the releases page
    // instead of an update check that can only fail.
    let updater_configured = context
        .config()
        .plugins
        .0
        .get("updater")
        .is_some_and(|config| !config.is_null());

    let mut builder = tauri::Builder::default()
        // Must be first: on Windows/Linux it forwards a second process's
        // statically configured deep link into the deep-link plugin event.
        .plugin(tauri_plugin_single_instance::init(
            move |app, _argv, _cwd| {
                // A second launch brings the running app's window to the front
                // in authoring-studio mode (runner mode stays tray-only).
                if !workstation_mode.is_runner() {
                    window::show_main(app);
                }
            },
        ))
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_notification::init());
    if updater_configured {
        builder = builder.plugin(tauri_plugin_updater::Builder::new().build());
    }
    builder
        // Closing the main window hides it; see window.rs.
        .on_window_event(window::on_window_event)
        .manage(SidecarHandle(engine.clone()))
        .manage(commands::UpdaterAvailable(updater_configured))
        .setup(move |app| {
            tray::setup_tray_for_mode(app, workstation_mode.is_runner())?;
            let ffmpeg = Arc::new(
                ffmpeg::FfmpegManager::from_app(&app.handle().clone())
                    .map_err(std::io::Error::other)?,
            );
            app.manage(ffmpeg::FfmpegHandle(ffmpeg.clone()));

            // Show the main window only in authoring-studio mode (config keeps
            // it hidden until the frontend is ready so there is no white flash).
            // Workstation-runner mode runs tray-only without the authoring UI.
            if !workstation_mode.is_runner() {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.show();
                }
            }
            // Anchor at the bottom-left of the monitor containing Desktop.
            // Exact presentation-frame renderers can switch to bottom-right
            // when a retained target or protected region conflicts. The user
            // can still drag the native capsule, and show/hide transitions
            // never reposition or focus it.
            commands::place_control_overlay(app.handle());

            // Spawn the frozen Python engine sidecar. Guarded: if the binary is
            // absent (frontend-only dev) the app still runs; the UI shows an
            // "engine offline" state.
            let runtime_paths = if workstation_mode.is_runner() {
                None
            } else {
                ffmpeg.effective_paths()
            };
            sidecar::spawn(&app.handle().clone(), engine.clone(), runtime_paths);
            pairing::setup(app, engine.clone(), pairing_links.clone())?;
            if !workstation_mode.is_runner() {
                ffmpeg::start_provisioning(app.handle().clone(), ffmpeg);
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            // generic bridge + native helpers
            commands::engine_invoke,
            commands::sidecar_status,
            commands::updater_available,
            commands::open_external,
            commands::set_control_overlay_visible,
            commands::set_control_overlay_interactive,
            commands::ensure_control_overlay_capture_excluded,
            commands::set_control_overlay_layout,
            tray::set_shadow_tray_status,
            ffmpeg::ffmpeg_status,
            ffmpeg::retry_ffmpeg_provisioning,
            // typed convenience commands (forward to the sidecar)
            commands::start_recording,
            commands::stop_recording,
            commands::pause_recording,
            commands::get_status,
            commands::get_captures,
            commands::get_storage_usage,
            commands::set_config,
            commands::upload_capture,
            commands::delete_capture,
            commands::scrub_capture,
            commands::approve_review,
            commands::dismiss_review,
            commands::get_pending_reviews,
        ])
        .build(context)
        .expect("error while building openadapt-desktop")
        .run(move |app, event| match event {
            tauri::RunEvent::Exit => sidecar::shutdown(&engine_for_exit),
            // A click on the Dock icon while the app is running.
            #[cfg(target_os = "macos")]
            tauri::RunEvent::Reopen { .. } => {
                if !workstation_mode.is_runner() {
                    window::show_main(app);
                }
            }
            _ => {
                let _ = app;
            }
        });
}

#[cfg(test)]
mod tests {
    use super::{parse_workstation_mode, WorkstationMode};

    #[test]
    fn defaults_to_authoring_studio_mode() {
        assert_eq!(
            parse_workstation_mode(["openadapt-desktop"], None),
            WorkstationMode::AuthoringStudio
        );
        assert_eq!(
            parse_workstation_mode(["openadapt-desktop"], Some("authoring-studio")),
            WorkstationMode::AuthoringStudio
        );
    }

    #[test]
    fn detects_workstation_runner_from_env_or_cli() {
        assert_eq!(
            parse_workstation_mode(["openadapt-desktop"], Some("workstation-runner")),
            WorkstationMode::WorkstationRunner
        );
        assert_eq!(
            parse_workstation_mode(["openadapt-desktop", "--mode", "workstation-runner"], None),
            WorkstationMode::WorkstationRunner
        );
        assert_eq!(
            parse_workstation_mode(["openadapt-desktop", "--mode=workstation-runner"], None),
            WorkstationMode::WorkstationRunner
        );
    }
}
