//! 通过固定下载路由流式保存。临时文件与目标同目录，只有内容完整且版本未变化才提交。
use super::{
    bridge::{etag, filename, Access, Response},
    paths::{self, HeldPath},
    Progress, Source, Target,
};
use std::{
    borrow::Cow,
    fs,
    io::{Cursor, Read, Write},
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};
use tempfile::NamedTempFile;

pub const CANCELLED: &str = "已取消保存。";
const INCOMPLETE: &str = "文件传输中断或大小不一致，未保存。";
const LIMIT: u64 = 32 * 1024 * 1024;

#[derive(PartialEq)]
pub struct Download {
    pub name: String,
    pub size: u64,
    version: String,
}

impl Download {
    fn metadata(response: &Response) -> Result<Self, String> {
        Ok(Self {
            name: filename(response)?,
            size: response
                .headers()
                .get("content-length")
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.parse().ok())
                .ok_or(INCOMPLETE)?,
            version: etag(response)?,
        })
    }

    pub fn describe(access: &Access<'_>, target: &Target) -> Result<Self, String> {
        Self::metadata(&access.download(target, true)?)
    }

    pub fn read(
        &self,
        access: &Access<'_>,
        target: &Target,
    ) -> Result<impl Read + Send + 'static, String> {
        let response = access.download(target, false)?;
        let actual = Self::metadata(&response)?;
        if actual != *self {
            return Err("选择保存位置期间文件已变化，请刷新重试。".into());
        }
        Ok(response.into_body().into_reader())
    }
}

fn existing(path: &Path) -> Result<Option<paths::Identity>, String> {
    match path.symlink_metadata() {
        Ok(_) => HeldPath::acquire(path, false)?.identity().map(Some),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(_) => Err("不能访问保存目标。".into()),
    }
}

/// 使用有界缓冲区。即使网络暂时不再传输字节，取消也会立即释放磁盘上的临时文件。
fn stream(
    mut reader: impl Read + Send + 'static,
    file: &mut FileSink<'_>,
    length: u64,
    cancelled: &AtomicBool,
    mut progress: impl FnMut(Progress),
) -> Result<(), String> {
    let (tx, rx) = std::sync::mpsc::sync_channel(2);
    std::thread::spawn(move || loop {
        let mut bytes = vec![0; 256 * 1024];
        match reader.read(&mut bytes) {
            Ok(0) => return,
            Ok(n) => bytes.truncate(n),
            Err(_) => {
                let _ = tx.send(Err(INCOMPLETE));
                return;
            }
        }
        if tx.send(Ok(bytes)).is_err() {
            return;
        }
    });
    let mut total = 0u64;
    let mut last = Instant::now();
    progress(Progress {
        written: 0,
        total: length,
    });
    loop {
        if cancelled.load(Ordering::Acquire) {
            return Err(CANCELLED.into());
        }
        let bytes = match rx.recv_timeout(Duration::from_millis(100)) {
            Ok(data) => data?,
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => continue,
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,
        };
        total += bytes.len() as u64;
        if total > length {
            return Err(INCOMPLETE.into());
        }
        file.write_all(&bytes)
            .map_err(|_| "写入失败，请检查磁盘空间和目录权限。")?;
        if total == length || last.elapsed() >= Duration::from_millis(100) {
            progress(Progress {
                written: total,
                total: length,
            });
            last = Instant::now();
        }
    }
    if total != length {
        return Err(INCOMPLETE.into());
    }
    Ok(())
}

type FileSink<'a> = std::io::BufWriter<&'a fs::File>;

/// 记录保存对话框返回时的文件身份。请求文件流之前就固定目标，避免在网络等待期间误覆盖。
pub struct Destination<'a> {
    path: &'a Path,
    previous: Option<paths::Identity>,
}

impl<'a> Destination<'a> {
    pub fn select(path: &'a Path) -> Result<Self, String> {
        Ok(Self {
            path,
            previous: existing(path)?,
        })
    }

    pub fn write(
        self,
        source: Source,
        length: u64,
        reader: impl Read + Send + 'static,
        cancelled: &AtomicBool,
        progress: impl FnMut(Progress),
        check_source: impl FnOnce() -> Result<(), String>,
    ) -> Result<(), String> {
        let Self { path, previous } = self;
        let parent = path.parent().ok_or("保存目录无效。")?;
        let temp = NamedTempFile::new_in(parent).map_err(|_| "无法在所选目录创建文件。")?;
        {
            let mut writer = FileSink::new(temp.as_file());
            stream(reader, &mut writer, length, cancelled, progress)?;
            writer.flush().map_err(|_| "刷新文件失败。")?;
        }
        temp.as_file().sync_all().map_err(|_| "写入磁盘失败。")?;
        if source == Source::Cloud {
            // 保留 Windows 网络来源标记，供外部软件识别下载的文件。
            let mut zone = temp.path().as_os_str().to_os_string();
            zone.push(":Zone.Identifier");
            fs::write(zone, b"[ZoneTransfer]\r\nZoneId=3\r\n")
                .map_err(|_| "此位置不支持网络来源标记，请选择本机 NTFS 目录。")?;
        }
        if cancelled.load(Ordering::Acquire) {
            return Err(CANCELLED.into());
        }
        check_source()?;
        if existing(path)? != previous {
            return Err("保存期间目标文件发生变化，未覆盖。".into());
        }
        if cancelled.load(Ordering::Acquire) {
            return Err(CANCELLED.into());
        }
        let commit = if previous.is_some() {
            temp.persist(path)
        } else {
            temp.persist_noclobber(path)
        };
        commit.map_err(|_| "保存失败，目标文件可能被其他程序占用。")?;
        Ok(())
    }
}

#[cfg(test)]
pub fn save(
    path: &Path,
    source: Source,
    length: u64,
    reader: impl Read + Send + 'static,
    cancelled: &AtomicBool,
    progress: impl FnMut(Progress),
) -> Result<(), String> {
    Destination::select(path)?.write(source, length, reader, cancelled, progress, || Ok(()))
}

pub(super) fn decode(bytes: Vec<u8>) -> Result<arboard::ImageData<'static>, String> {
    let mut reader = image::ImageReader::new(Cursor::new(bytes))
        .with_guessed_format()
        .map_err(|_| "无法读取图片。")?;
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(16384);
    limits.max_image_height = Some(16384);
    limits.max_alloc = Some(192 * 1024 * 1024);
    reader.limits(limits);
    let decoder = reader
        .into_decoder()
        .map_err(|_| "无法识别图片格式或图片过大。")?;
    let (width, height) = image::ImageDecoder::dimensions(&decoder);
    if u64::from(width) * u64::from(height) > 32 * 1024 * 1024 {
        return Err("图片像素过多，请另存为后打开。".into());
    }
    let rgba = image::DynamicImage::from_decoder(decoder)
        .map_err(|_| "图片损坏或解码超限。")?
        .into_rgba8();
    Ok(arboard::ImageData {
        width: width as usize,
        height: height as usize,
        bytes: Cow::Owned(rgba.into_raw()),
    })
}

pub fn copy_image(file: &Download, reader: impl Read) -> Result<(), String> {
    if file.size > LIMIT || !paths::image(Path::new(&file.name)) {
        return Err("仅支持复制 32 MiB 以内的 PNG、JPEG、GIF 和 WebP 图片。".into());
    }
    let mut bytes = Vec::new();
    reader
        .take(LIMIT + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| INCOMPLETE)?;
    if bytes.len() as u64 != file.size {
        return Err(INCOMPLETE.into());
    }
    let image = decode(bytes)?;
    arboard::Clipboard::new()
        .and_then(|mut clipboard| clipboard.set_image(image))
        .map_err(|_| "写入图片剪贴板失败，请稍后重试。".into())
}
