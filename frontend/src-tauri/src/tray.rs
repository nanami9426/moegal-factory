use crate::commands::{request, Action};
use tauri::{
    image::Image,
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle,
};

pub fn install(app: &AppHandle) -> tauri::Result<()> {
    let item = |id: &str, text: &str| MenuItem::with_id(app, id, text, true, None::<&str>);
    let menu = Menu::with_items(
        app,
        &[
            &item("show", "打开主窗口")?,
            &item("status", "本机服务状态")?,
            &item("logs", "打开日志目录")?,
            &PredefinedMenuItem::separator(app)?,
            &item("quit", "退出鸽酱")?,
        ],
    )?;
    TrayIconBuilder::with_id("moegal")
        .icon(Image::from_bytes(include_bytes!("../boot/mark.png"))?)
        .tooltip("鸽酱")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| {
            let action = match event.id.as_ref() {
                "show" => Action::Show,
                "status" => Action::Status,
                "logs" => Action::Logs,
                "quit" => Action::Quit,
                _ => return,
            };
            request(app, action);
        })
        .on_tray_icon_event(|tray, event| {
            if matches!(
                event,
                TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                } | TrayIconEvent::DoubleClick {
                    button: MouseButton::Left,
                    ..
                }
            ) {
                request(tray.app_handle(), Action::Show);
            }
        })
        .build(app)?;
    Ok(())
}
