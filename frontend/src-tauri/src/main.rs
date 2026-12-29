#![windows_subsystem = "windows"]

mod backend;
mod commands;
mod files;
mod lifecycle;
mod process;
mod tray;
mod window;

use commands::{request, Action, Desktop, Screen};
use std::sync::{mpsc, Mutex};
use tauri::{Manager, WindowEvent};

fn main() {
    let (tx, rx) = mpsc::channel();
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            request(app, Action::Show);
        }))
        .plugin(
            tauri_plugin_window_state::Builder::new()
                .with_state_flags(window::STATE)
                .with_filter(|label| label == "main")
                .build(),
        )
        .plugin(tauri_plugin_dialog::init())
        .manage(files::FileState::default())
        .manage(Desktop {
            tx,
            screen: Mutex::new(Screen::starting()),
        })
        .invoke_handler(tauri::generate_handler![
            commands::desktop_state,
            commands::desktop_action,
            files::native_file,
            files::cancel_native_save,
            files::reveal_saved
        ])
        .setup(move |app| {
            tray::install(app.handle())?;
            window::boot(app.handle())?;
            let handle = app.handle().clone();
            std::thread::spawn(move || lifecycle::run(handle, rx));
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let action = if window.label() == "main" {
                    Action::Hide
                } else {
                    Action::Cancel
                };
                request(window.app_handle(), action);
            }
        })
        .run(tauri::generate_context!())
        .expect("鸽酱桌面启动失败");
}
