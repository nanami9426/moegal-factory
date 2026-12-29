//! 工作台只能提交文件引用和固定动作，不能传入本机绝对路径、URL 或任意程序。
mod bridge;
mod paths;
#[cfg(test)]
mod tests;
mod transfer;

use bridge::Bridge;
use paths::{Association, HeldPath};
use serde::{Deserialize, Serialize};
use std::{
    collections::HashSet,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
};
use tauri::{
    ipc::{CapabilityBuilder, Channel},
    AppHandle, Manager, WebviewWindow,
};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use transfer::Download;
use uuid::Uuid;

#[derive(Deserialize, Serialize, Clone, Copy, PartialEq, Debug)]
#[serde(rename_all = "lowercase")]
enum Source {
    Local,
    Cloud,
}

impl Source {
    fn prefix(self) -> &'static str {
        match self {
            Self::Local => "local",
            Self::Cloud => "cloud",
        }
    }
}

#[derive(Deserialize, Serialize, Clone, Copy, PartialEq, Debug)]
#[serde(rename_all = "lowercase")]
enum Collection {
    Workspaces,
    Sessions,
}

impl Collection {
    fn prefix(self) -> &'static str {
        match self {
            Self::Workspaces => "workspaces",
            Self::Sessions => "sessions",
        }
    }
}

#[derive(Deserialize, Serialize, PartialEq, Debug)]
#[serde(rename_all = "lowercase")]
enum Kind {
    File,
    Directory,
    Upload,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Reference {
    collection: Collection,
    id: Uuid,
    kind: Kind,
    #[serde(default)]
    path: String,
    version: Option<String>,
    upload_id: Option<Uuid>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Target {
    source: Source,
    owner: Uuid,
    file: Reference,
}

#[derive(Deserialize, PartialEq, Clone, Copy)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    Open,
    Reveal,
    CopyPath,
    CopyImage,
    Save,
    SaveOpen,
}

impl Target {
    fn validate(&self, action: Action) -> Result<(), String> {
        let file = &self.file;
        if file.path.len() > 32767
            || file
                .version
                .as_ref()
                .is_some_and(|v| v.is_empty() || v.len() > 128)
        {
            return Err("文件引用无效。".into());
        }
        if !file.path.is_empty() {
            for part in file.path.split('/') {
                paths::component(part)?;
            }
        }
        let valid = match file.kind {
            Kind::Upload => {
                file.upload_id.is_some() && file.path.is_empty() && file.version.is_none()
            }
            Kind::Directory => {
                file.upload_id.is_none()
                    && self.source == Source::Local
                    && matches!(action, Action::Open | Action::CopyPath | Action::Reveal)
            }
            Kind::File => {
                file.upload_id.is_none() && !file.path.is_empty() && file.version.is_some()
            }
        };
        if !valid {
            return Err("目标类型、版本或归属不符合要求。".into());
        }
        if self.source == Source::Cloud
            && !matches!(action, Action::Save | Action::SaveOpen | Action::CopyImage)
        {
            return Err("云端文件请先另存到本机。".into());
        }
        if action == Action::Open
            && (file.kind == Kind::Upload
                || (file.kind == Kind::File && paths::protected(&file.path)))
        {
            return Err("请先另存副本，避免直接改写原件或记忆。".into());
        }
        Ok(())
    }
}

#[derive(Serialize, Clone)]
pub struct Progress {
    written: u64,
    total: u64,
}

#[derive(Serialize)]
pub struct ResultInfo {
    message: String,
    saved: Option<Uuid>,
}

impl ResultInfo {
    fn done(message: &str) -> Self {
        Self {
            message: message.into(),
            saved: None,
        }
    }
}

struct Saved {
    id: Uuid,
    path: PathBuf,
    identity: paths::Identity,
}

#[derive(Default)]
pub struct FileState {
    active: Mutex<Option<Arc<Bridge>>>,
    granted: Mutex<HashSet<String>>,
    saving: Mutex<Option<(Uuid, Arc<AtomicBool>)>>,
    recent: Mutex<Option<Saved>>,
}

impl FileState {
    pub fn busy(&self) -> bool {
        self.saving.lock().unwrap().is_some()
    }

    pub fn clear(&self) {
        self.active.lock().unwrap().take();
        self.recent.lock().unwrap().take();
        if let Some((_, flag)) = self.saving.lock().unwrap().as_ref() {
            flag.store(true, Ordering::Release);
        }
    }

    fn check(&self, window: &WebviewWindow) -> Result<Arc<Bridge>, String> {
        let bridge = self
            .active
            .lock()
            .unwrap()
            .clone()
            .ok_or("桌面文件服务未连接，请重启本机服务和桌面程序。")?;
        let url = window.url().map_err(|_| "无法确认窗口来源。")?;
        if window.label() != "main" || url.origin().ascii_serialization() != bridge.page {
            return Err("当前窗口不能使用桌面文件操作。".into());
        }
        Ok(bridge)
    }
}

fn checked_bridge(page: &str, origin: &str, expected_root: &Path) -> Result<Bridge, &'static str> {
    let bridge =
        Bridge::connect(page, origin).ok_or("现有服务未通过文件配对，可能仍在运行旧版本。")?;
    let same_root = bridge.root == expected_root
        || paths::canonical(expected_root)
            .is_ok_and(|root| paths::canonical(&bridge.root).ok().as_ref() == Some(&root));
    if !same_root {
        return Err("现有服务和桌面配置的工作区目录不一致。");
    }
    Ok(bridge)
}

/// 连接之前就解释降级影响。这里只检查，不授予权限，连接时仍要重新配对。
pub fn attachment_help(page: &str, origin: &str, root: Option<&Path>) -> String {
    match root.ok_or("无法读取本机工作区配置。").and_then(|r| checked_bridge(page, origin, r)) {
        Ok(_) => "连接后可使用原生文件操作，退出鸽酱时保留原服务和后台任务。".into(),
        Err(reason) => format!("{reason}继续连接将缺少「在资源管理器中打开」和「复制项目路径」。\n请先在原终端停止旧服务，再点「重试」。"),
    }
}

/// 通过当前回环服务配对后，按实际端口授权，不把插件的通用路径接口暴露给网页。
pub fn bind(app: &AppHandle, page: &str, origin: &str, expected_root: &Path) -> bool {
    let state = app.state::<FileState>();
    state.clear();
    let Ok(bridge) = checked_bridge(page, origin, expected_root) else {
        return false;
    };
    let mut granted = state.granted.lock().unwrap();
    if !granted.contains(page) {
        let capability = CapabilityBuilder::new(format!("file-bridge-{}", granted.len()))
            .local(false)
            .window("main")
            .remote(format!("{page}/*"))
            .permission("allow-native-file")
            .permission("allow-cancel-native-save")
            .permission("allow-reveal-saved");
        if app.add_capability(capability).is_err() {
            return false;
        }
        granted.insert(page.to_owned());
    }
    *state.active.lock().unwrap() = Some(Arc::new(bridge));
    true
}

fn confirm_open(window: &WebviewWindow, path: &Path) -> Result<bool, String> {
    match paths::association(path) {
        Association::Ordinary => Ok(true),
        Association::Blocked => Err("此类型不能直接打开，请在资源管理器中查看。".into()),
        Association::Confirm => {
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            Ok(window.dialog().message(format!(
                "将使用 Windows 默认程序打开「{name}」。工程或文档可能包含脚本、宏或外部资源，请确认文件来源可信。"))
                .title("确认打开文件").parent(window)
                .kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::OkCancelCustom("打开".into(), "取消".into()))
                .blocking_show())
        }
    }
}

fn open(path: &Path) -> Result<(), String> {
    tauri_plugin_opener::open_path(path, None::<&str>)
        .map_err(|_| "无法打开，请检查 Windows 是否已为此文件类型关联程序。".into())
}

fn reveal(path: &Path) -> Result<(), String> {
    tauri_plugin_opener::reveal_item_in_dir(path)
        .map_err(|_| "无法在资源管理器中显示该文件。".into())
}

fn local_action(
    window: &WebviewWindow,
    access: &bridge::Access<'_>,
    target: &Target,
    action: Action,
) -> Result<ResultInfo, String> {
    let path = access.resolve(target)?;
    let directory = target.file.kind == Kind::Directory;
    if action == Action::Open && !directory && !confirm_open(window, &path)? {
        return Ok(ResultInfo::done(""));
    }
    let _held = HeldPath::acquire(&path, directory)?;
    let actual = paths::canonical(&path)?;
    // 取得防替换句柄后再核对一次账号、版本及已删除标记，用户可能在确认期间修改过文件。
    if paths::canonical(&access.resolve(target)?)? != actual {
        return Err("目标已更改，请刷新。".into());
    }
    match action {
        Action::CopyPath => {
            arboard::Clipboard::new()
                .and_then(|mut c| c.set_text(actual.to_string_lossy().into_owned()))
                .map_err(|_| "写入剪贴板失败。")?;
            Ok(ResultInfo::done("已复制绝对路径"))
        }
        Action::Reveal => {
            reveal(&actual)?;
            Ok(ResultInfo::done(""))
        }
        Action::Open => {
            if !directory && paths::association(&actual) != paths::association(&path) {
                return Err("实际文件类型已更改。".into());
            }
            open(&actual)?;
            Ok(ResultInfo::done(""))
        }
        _ => Err("无效本机操作。".into()),
    }
}

fn export(
    window: &WebviewWindow,
    bridge: &Bridge,
    target: &Target,
    download: Download,
    open_after: bool,
    cancelled: &AtomicBool,
    progress: Channel<Progress>,
) -> Result<ResultInfo, String> {
    let name = &download.name;
    if open_after && paths::association(Path::new(name)) == Association::Blocked {
        return Err("此类型仅支持另存为。".into());
    }
    let dialog = window
        .dialog()
        .file()
        .set_parent(window)
        .set_title("另存为")
        .set_file_name(name);
    let Some(chosen) = dialog.blocking_save_file() else {
        return Ok(ResultInfo::done(""));
    };
    let path = chosen.into_path().map_err(|_| "无法使用所选位置。")?;
    let destination = transfer::Destination::select(&path)?;
    if open_after
        && !path
            .extension()
            .unwrap_or_default()
            .eq_ignore_ascii_case(Path::new(name).extension().unwrap_or_default())
    {
        return Err("保存并打开时请保持原扩展名。".into());
    }
    let access = bridge.authorize(window, target)?;
    let source = if target.source == Source::Local {
        Some(paths::canonical(&access.resolve(target)?)?)
    } else {
        None
    };
    let _directory = paths::destination(&path, &bridge.root, source.as_deref())?;
    if cancelled.load(Ordering::Acquire) {
        return Err(transfer::CANCELLED.into());
    }
    let data = download.read(&access, target)?;
    destination.write(
        target.source,
        download.size,
        data,
        cancelled,
        |info| {
            let _ = progress.send(info);
        },
        || {
            let current = bridge.authorize(window, target)?;
            if Download::describe(&current, target)? != download {
                return Err("保存期间源文件已变化，请刷新后重试。".into());
            }
            Ok(())
        },
    )?;
    let held = HeldPath::acquire(&path, false)?;
    let saved = Saved {
        id: Uuid::new_v4(),
        path: path.clone(),
        identity: held.identity()?,
    };
    let id = saved.id;
    *window.state::<FileState>().recent.lock().unwrap() = Some(saved);
    let message = if open_after && confirm_open(window, &path)? {
        match open(&path) {
            Ok(_) => "已保存并打开",
            Err(_) => "已保存，未能打开。请检查默认程序。",
        }
    } else {
        "已保存"
    };
    Ok(ResultInfo {
        message: message.into(),
        saved: Some(id),
    })
}

fn execute(
    window: WebviewWindow,
    target: Target,
    action: Action,
    id: Uuid,
    progress: Channel<Progress>,
) -> Result<ResultInfo, String> {
    let state = window.state::<FileState>();
    let bridge = state.check(&window)?;
    target.validate(action)?;
    let access = bridge.authorize(&window, &target)?;
    if matches!(action, Action::Open | Action::Reveal | Action::CopyPath) {
        return local_action(&window, &access, &target, action);
    }
    let file = Download::describe(&access, &target)?;
    if action == Action::CopyImage {
        transfer::copy_image(&file, file.read(&access, &target)?)?;
        return Ok(ResultInfo::done("已复制图片"));
    }
    let cancelled = Arc::new(AtomicBool::new(false));
    {
        let mut saving = state.saving.lock().unwrap();
        if saving.is_some() {
            return Err("请等待当前保存完成或先取消保存。".into());
        }
        *saving = Some((id, cancelled.clone()));
    }
    let result = export(
        &window,
        &bridge,
        &target,
        file,
        action == Action::SaveOpen,
        &cancelled,
        progress,
    );
    state.saving.lock().unwrap().take();
    result
}

#[tauri::command]
pub async fn native_file(
    window: WebviewWindow,
    target: Target,
    action: Action,
    id: Uuid,
    progress: Channel<Progress>,
) -> Result<ResultInfo, String> {
    // WebView2 的 Cookie 和原生对话框都不能阻塞主事件循环。
    tauri::async_runtime::spawn_blocking(move || execute(window, target, action, id, progress))
        .await
        .map_err(|_| "桌面文件操作意外中断。".to_owned())?
}

#[tauri::command]
pub async fn cancel_native_save(window: WebviewWindow, id: Uuid) -> Result<(), String> {
    let state = window.state::<FileState>();
    state.check(&window)?;
    if let Some((key, flag)) = state.saving.lock().unwrap().as_ref() {
        if *key == id {
            flag.store(true, Ordering::Release);
        }
    }
    Ok(())
}

#[tauri::command]
pub async fn reveal_saved(window: WebviewWindow, id: Uuid) -> Result<(), String> {
    let state = window.state::<FileState>();
    state.check(&window)?;
    let recent = state.recent.lock().unwrap();
    let file = recent
        .as_ref()
        .filter(|s| s.id == id)
        .ok_or("保存记录已过期。")?;
    let held = HeldPath::acquire(&file.path, false)?;
    if held.identity()? != file.identity {
        return Err("已保存文件发生变化。".into());
    }
    reveal(&file.path)
}
