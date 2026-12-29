//! 状态页来自程序内资源，工作台仅加载刚验证的回环站点，两者不共享 IPC 权限。

use crate::commands::{Desktop, Screen};
use tauri::{
    webview::NewWindowResponse, AppHandle, Manager, Url, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder,
};
use tauri_plugin_window_state::StateFlags;

pub const STATE: StateFlags = StateFlags::SIZE
    .union(StateFlags::POSITION)
    .union(StateFlags::MAXIMIZED);

pub fn boot(app: &AppHandle) -> tauri::Result<()> {
    WebviewWindowBuilder::new(app, "status", WebviewUrl::default())
        .title("鸽酱 · 本机服务")
        .inner_size(536.0, 328.0)
        .resizable(false)
        .maximizable(false)
        .center()
        .on_navigation(|url| url.host_str() == Some("tauri.localhost") || url.scheme() == "tauri")
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()?;
    Ok(())
}

pub fn update(app: &AppHandle, screen: Screen) {
    *app.state::<Desktop>().screen.lock().unwrap() = screen;
    if let Some(status) = app.get_webview_window("status") {
        // 状态内容由内嵌页通过受限命令读取，绝不拼到要执行的 JS 里。
        let _ = status.eval("window.refreshScreen?.()");
    }
}

pub fn show(app: &AppHandle, label: &str) {
    if let Some(window) = app.get_webview_window(label) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

pub fn hide(app: &AppHandle, label: &str) {
    if let Some(window) = app.get_webview_window(label) {
        let _ = window.hide();
    }
}

fn dimensions(window: &WebviewWindow) -> tauri::Result<()> {
    if window.is_maximized()? {
        return Ok(());
    }
    let Some(monitor) = window.current_monitor()?.or(window.primary_monitor()?) else {
        return Ok(());
    };
    let area = monitor.work_area();
    let size = window.outer_size()?;
    let inner = window.inner_size()?;
    let position = window.outer_position()?;
    let offscreen = position.y < area.position.y
        || position.y + 56 > area.position.y + area.size.height as i32
        || position.x + 120 > area.position.x + area.size.width as i32
        || position.x + (size.width as i32) < area.position.x + 120;
    if size.width > area.size.width || size.height > area.size.height {
        let width = inner
            .width
            .saturating_sub(size.width.saturating_sub(area.size.width));
        let height = inner
            .height
            .saturating_sub(size.height.saturating_sub(area.size.height));
        window.set_size(tauri::PhysicalSize::new(width.max(1), height.max(1)))?;
        window.center()?;
    } else if offscreen {
        window.center()?;
    }
    Ok(())
}

fn external(url: &Url) -> bool {
    matches!(url.scheme(), "https" | "http")
        && url.has_host()
        && url.username().is_empty()
        && url.password().is_none()
}

fn open_link(url: &Url) {
    if external(url) {
        let _ = tauri_plugin_opener::open_url(url.as_str(), None::<&str>);
    }
}

/// 保留同一 WebView 的草稿和路由。只有运行配置改变来源时才重建窗口。
pub fn workbench(app: &AppHandle, origin: &str, paired: bool) -> tauri::Result<()> {
    let url = Url::parse(origin).expect("已验证的回环地址");
    if let Some(main) = app.get_webview_window("main") {
        if main.url()?.origin() == url.origin() {
            return main.reload();
        }
        main.destroy()?;
    }
    let allowed = url.origin();
    let home = allowed.clone();
    let handle = app.clone();
    let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
        .initialization_script(format!("window.__MOEGAL_NATIVE_FILES__ = {paired};"))
        .title("鸽酱")
        .visible(false)
        .inner_size(1440.0, 900.0)
        .center()
        .disable_drag_drop_handler()
        .on_navigation(move |url| {
            if url.origin() == allowed {
                return true;
            }
            open_link(url);
            false
        })
        .on_new_window(move |url, _| {
            if url.origin() == home {
                if let Some(main) = handle.get_webview_window("main") {
                    let _ = main.navigate(url);
                }
            } else {
                open_link(&url);
            }
            NewWindowResponse::Deny
        })
        .build()?;
    dimensions(&window)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn allow_only_web_links() {
        for url in [
            "file:///C:/test",
            "javascript:alert(1)",
            "ms-settings:about",
            "https://user@example.com/",
        ] {
            assert!(!external(&Url::parse(url).unwrap()));
        }
        assert!(external(&Url::parse("https://example.org").unwrap()));
    }
}
