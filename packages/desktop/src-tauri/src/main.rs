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
mod i18n;
mod pairing;
mod sidecar;
mod tray;
mod window;

use std::sync::Arc;

use sidecar::{SidecarHandle, SidecarInner};
use tauri::Manager;

fn main() {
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
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            // A second launch brings the running app's window to the front.
            window::show_main(app);
        }))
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
            tray::setup_tray(app)?;
            let ffmpeg = Arc::new(
                ffmpeg::FfmpegManager::from_app(&app.handle().clone())
                    .map_err(std::io::Error::other)?,
            );
            app.manage(ffmpeg::FfmpegHandle(ffmpeg.clone()));

            // Show the main window (config keeps it hidden until the frontend is
            // ready so there is no white flash).
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.show();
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
            sidecar::spawn(
                &app.handle().clone(),
                engine.clone(),
                ffmpeg.effective_paths(),
            );
            pairing::setup(app, engine.clone(), pairing_links.clone())?;
            ffmpeg::start_provisioning(app.handle().clone(), ffmpeg);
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
            commands::set_tray_locale,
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
            tauri::RunEvent::Reopen { .. } => window::show_main(app),
            _ => {
                let _ = app;
            }
        });
}
