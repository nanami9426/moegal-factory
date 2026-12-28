//! 只有随程序打包的 status 页面可读写生命周期。工作台继续只用 HTTP 和 SSE。

use serde::{Deserialize, Serialize};
use std::sync::{mpsc::Sender, Mutex};
use tauri::{AppHandle, Manager, State, WebviewWindow};

#[derive(Clone, Debug, Serialize)]
pub struct Screen {
    pub phase: &'static str,
    pub title: String,
    pub detail: String,
    pub attach: bool,
}

impl Screen {
    pub fn new(phase: &'static str, title: &str, detail: &str) -> Self {
        Self {
            phase,
            title: title.into(),
            detail: detail.into(),
            attach: false,
        }
    }

    pub fn starting() -> Self {
        Self::new("starting", "正在启动鸽酱", "正在检查本机配置和工作区…")
    }
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    Show,
    Hide,
    Status,
    Logs,
    Quit,
    Retry,
    Attach,
    Confirm,
    Cancel,
}

pub struct Desktop {
    pub tx: Sender<Action>,
    pub screen: Mutex<Screen>,
}

pub fn request(app: &AppHandle, action: Action) {
    if let Some(desktop) = app.try_state::<Desktop>() {
        let _ = desktop.tx.send(action);
    }
}

#[tauri::command]
pub fn desktop_state(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
) -> Result<Screen, &'static str> {
    if window.label() != "status" {
        return Err("仅限内嵌状态窗口");
    }
    Ok(desktop.screen.lock().unwrap().clone())
}

#[tauri::command]
pub fn desktop_action(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
    action: Action,
) -> Result<(), &'static str> {
    if window.label() != "status" {
        return Err("仅限内嵌状态窗口");
    }
    desktop.tx.send(action).map_err(|_| "桌面服务已关闭")
}
