//! 本机操作只接受受检的工作区对象。即使引用来自已配对后端，仍要检查实际路径和类型。
use super::{Collection, Kind, Target};
use std::{
    fs::{self, File, OpenOptions},
    os::windows::{fs::OpenOptionsExt, io::AsRawHandle},
    path::{Component, Path, PathBuf, Prefix},
};
use windows_sys::Win32::Storage::FileSystem::{
    GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_REPARSE_POINT,
    FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_READ_ATTRIBUTES, FILE_READ_DATA,
    FILE_SHARE_READ, FILE_SHARE_WRITE,
};

const BAD_PATH: &str = "路径无效或超出授权范围。";
pub type Identity = (u32, u32, u32, u64, u64);
const GONE: &str = "文件已变化或无法访问，请刷新文件面板。";

pub fn component(name: &str) -> Result<(), String> {
    let stem = name
        .split('.')
        .next()
        .unwrap_or_default()
        .trim_end()
        .to_ascii_uppercase();
    let reserved = matches!(
        stem.as_str(),
        "CON" | "NUL" | "PRN" | "AUX" | "CONIN$" | "CONOUT$"
    ) || stem
        .strip_prefix("LPT")
        .or_else(|| stem.strip_prefix("COM"))
        .is_some_and(|n| n.chars().count() == 1 && "0123456789¹²³".contains(n));
    if name.is_empty()
        || name.ends_with(['.', ' '])
        || reserved
        || name
            .chars()
            .any(|c| c.is_control() || "\\/:<>\"|?*".contains(c))
    {
        return Err(BAD_PATH.to_owned());
    }
    Ok(())
}

pub fn workspace(root: &Path, target: &Target, relative: &str) -> Result<PathBuf, String> {
    let parts = relative.split('/').collect::<Vec<_>>();
    if parts.len() < 3 {
        return Err(BAD_PATH.into());
    }
    for name in &parts {
        component(name)?;
    }
    let project = parts[0] == "projects";
    if (!project && parts[0] != "sessions")
        || parts[1] != target.owner.to_string()
        || uuid::Uuid::parse_str(parts[2]).is_err()
        || (target.file.collection == Collection::Workspaces && !project)
        || ((target.file.collection == Collection::Workspaces || !project)
            && parts[2] != target.file.id.to_string())
    {
        return Err(BAD_PATH.into());
    }
    // 项目中的聊天按会话 ID 访问附件，实际路径由后端解析到所属项目。
    if target.file.kind == Kind::Upload {
        if parts.len() != 5 || parts[3] != "user_upload" {
            return Err(BAD_PATH.into());
        }
    } else if parts[3..].join("/") != target.file.path {
        return Err(BAD_PATH.into());
    }
    Ok(root.join(relative))
}

pub fn protected(relative: &str) -> bool {
    matches!(
        relative
            .split('/')
            .next()
            .unwrap_or_default()
            .to_ascii_lowercase()
            .as_str(),
        "memory" | "user_upload"
    )
}

#[derive(Debug, PartialEq, Eq)]
pub enum Association {
    Ordinary,
    Confirm,
    Blocked,
}

pub fn image(path: &Path) -> bool {
    matches!(
        path.extension()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_ascii_lowercase()
            .as_str(),
        "png" | "jpg" | "jpeg" | "gif" | "webp"
    )
}

/// 未知类型只有保存和定位功能。脚本、快捷方式和程序不能经文件关联执行。
pub fn association(path: &Path) -> Association {
    let ext = path
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    match ext.as_str() {
        "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp" | "avif" | "tif" | "tiff" | "wav"
        | "mp3" | "flac" | "ogg" | "aac" | "m4a" | "mp4" | "mov" | "webm" | "mkv" | "avi"
        | "txt" | "md" | "json" | "log" => Association::Ordinary,
        "blend" | "fbx" | "obj" | "glb" | "gltf" | "psd" | "psb" | "kra" | "aseprite" | "pdf"
        | "docx" | "xlsx" | "pptx" | "odt" | "ods" | "odp" | "csv" => Association::Confirm,
        _ => Association::Blocked,
    }
}

fn inspect(file: &File) -> Result<BY_HANDLE_FILE_INFORMATION, String> {
    // SAFETY: file 在查询期间有效，返回成功后才读取已初始化的结构。
    let info = unsafe {
        let mut info = std::mem::MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::uninit();
        if GetFileInformationByHandle(file.as_raw_handle(), info.as_mut_ptr()) == 0 {
            return Err(GONE.into());
        }
        info.assume_init()
    };
    if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 || info.nNumberOfLinks != 1 {
        return Err("不支持链接、目录联接或硬链接。".into());
    }
    Ok(info)
}

/// 在处理路径时持有不共享删除权限的目录和文件句柄，防止路径检查后被交换。
pub struct HeldPath {
    handles: Vec<File>,
}

impl HeldPath {
    pub fn acquire(path: &Path, directory: bool) -> Result<Self, String> {
        if !matches!(path.components().next(), Some(Component::Prefix(prefix)) if matches!(prefix.kind(), Prefix::Disk(_)))
            || !path.is_absolute()
        {
            return Err("只支持本机磁盘路径。".into());
        }
        let mut handles = Vec::new();
        let mut current = PathBuf::new();
        for part in path.components() {
            current.push(part);
            match part {
                Component::Normal(value) => component(value.to_str().ok_or(BAD_PATH)?)?,
                Component::Prefix(_) | Component::RootDir => continue,
                _ => return Err(BAD_PATH.into()),
            }
            let handle = OpenOptions::new()
                // 只申请属性时 Windows 不执行共享模式检查。对目录同一位表示 FILE_LIST_DIRECTORY。
                .access_mode(FILE_READ_ATTRIBUTES | FILE_READ_DATA)
                .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
                .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)
                .open(&current)
                .map_err(|_| GONE)?;
            inspect(&handle)?;
            handles.push(handle);
        }
        if path.is_dir() != directory || (!directory && !path.is_file()) {
            return Err(GONE.into());
        }
        Ok(Self { handles })
    }

    pub fn identity(&self) -> Result<Identity, String> {
        let info = inspect(self.handles.last().ok_or(BAD_PATH)?)?;
        let written = info.ftLastWriteTime;
        Ok((
            info.dwVolumeSerialNumber,
            info.nFileIndexHigh,
            info.nFileIndexLow,
            ((info.nFileSizeHigh as u64) << 32) | info.nFileSizeLow as u64,
            ((written.dwHighDateTime as u64) << 32) | written.dwLowDateTime as u64,
        ))
    }
}

pub fn canonical(path: &Path) -> Result<PathBuf, String> {
    dunce::canonicalize(path).map_err(|_| GONE.into())
}

/// Windows 保存框选定的目标，拒绝同一源路径和托管工作区内的保留目录。
pub fn destination(path: &Path, root: &Path, source: Option<&Path>) -> Result<HeldPath, String> {
    let name = path.file_name().and_then(|n| n.to_str()).ok_or(BAD_PATH)?;
    component(name)?;
    let parent = path.parent().ok_or(BAD_PATH)?;
    let held = HeldPath::acquire(parent, true)?;
    let parent = canonical(parent)?;
    if let Ok(root) = canonical(root) {
        if parent.starts_with(&root) {
            let permitted = source
                .and_then(|s| s.strip_prefix(&root).ok())
                .map(|s| root.join(s.components().take(3).collect::<PathBuf>()));
            let sub = permitted
                .as_ref()
                .and_then(|p| parent.strip_prefix(p).ok())
                .ok_or(BAD_PATH)?;
            let child = sub.iter().next().and_then(|v| v.to_str()).unwrap_or(name);
            if protected(child) || child.starts_with('.') {
                return Err("请将文件保存到普通目录，不能覆盖上传原件或项目记忆。".into());
            }
        }
    }
    if fs::symlink_metadata(path).is_ok() {
        let _file = HeldPath::acquire(path, false)?;
        let actual = canonical(path)?;
        if source.is_some_and(|p| p == actual) {
            return Err("不能覆盖原文件，请选择其他位置。".into());
        }
    }
    Ok(held)
}
