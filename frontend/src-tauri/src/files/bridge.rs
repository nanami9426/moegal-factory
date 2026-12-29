//! 桌面与当前本机 Harness 配对。配对信息仅驻留于当前 Windows 登录会话，不写入配置或前端。
use super::{Kind, Source, Target};
use hmac::{Hmac, KeyInit, Mac};
use percent_encoding::percent_decode_str;
use serde::Deserialize;
use sha2::Sha256;
use std::{
    os::windows::io::{FromRawHandle, OwnedHandle},
    path::PathBuf,
    time::Duration,
};
use tauri::{Url, WebviewWindow};
use uuid::Uuid;
use windows_sys::Win32::System::Memory::{
    MapViewOfFile, OpenFileMappingW, UnmapViewOfFile, FILE_MAP_READ,
};

const NOT_PAIRED: &str = "本机服务未配对，请重启本机服务和桌面程序。";
const OFFLINE: &str = "无法连接文件服务，请检查本机和云端连接。";
pub type Response = ureq::http::Response<ureq::Body>;

#[derive(Deserialize)]
struct Pairing {
    port: u16,
    root: PathBuf,
    key: String,
    cloud_cookie: Option<String>,
}

fn mapping(id: &str) -> Option<Pairing> {
    if id.len() != 32 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let name: Vec<u16> = format!("Local\\Moegal.Files.{id}\0")
        .encode_utf16()
        .collect();
    // SAFETY: 匿名映射由 Harness 持有，固定大小、只读、不可继承。只在映射有效时复制，
    // 不在 Rust 中保留对可被另一个进程修改的内存的引用。
    let mut data = vec![0u8; 65536];
    unsafe {
        let raw = OpenFileMappingW(FILE_MAP_READ, 0, name.as_ptr());
        if raw.is_null() {
            return None;
        }
        let _handle = OwnedHandle::from_raw_handle(raw);
        let view = MapViewOfFile(raw, FILE_MAP_READ, 0, 0, data.len());
        if view.Value.is_null() {
            return None;
        }
        std::ptr::copy_nonoverlapping(view.Value.cast::<u8>(), data.as_mut_ptr(), data.len());
        UnmapViewOfFile(view);
    }
    serde_json::from_slice(&data[..data.iter().position(|&v| v == 0)?]).ok()
}

fn challenge(client: &ureq::Agent, origin: &str) -> Option<(String, Pairing)> {
    let nonce = Uuid::new_v4().simple().to_string();
    let response = client
        .get(format!("{origin}/auth/runtime"))
        .header("x-moegal-challenge", &nonce)
        .call()
        .ok()?;
    if !response.status().is_success() {
        return None;
    }
    let id = response.headers().get("x-moegal-bridge")?.to_str().ok()?;
    let proof = response.headers().get("x-moegal-proof")?.to_str().ok()?;
    let pair = mapping(id)?;
    if !pair.root.is_absolute() || Url::parse(origin).ok()?.port_or_known_default()? != pair.port {
        return None;
    }
    let mut mac = Hmac::<Sha256>::new_from_slice(pair.key.as_bytes()).ok()?;
    mac.update(nonce.as_bytes());
    if proof.len() != 64 || !proof.is_ascii() {
        return None;
    }
    let mut signature = [0u8; 32];
    for (i, value) in signature.iter_mut().enumerate() {
        *value = u8::from_str_radix(&proof[i * 2..i * 2 + 2], 16).ok()?;
    }
    mac.verify_slice(&signature).ok()?;
    Some((id.to_owned(), pair))
}

pub struct Bridge {
    pub page: String,
    pub root: PathBuf,
    origin: String,
    id: String,
    client: ureq::Agent,
}

impl Bridge {
    pub fn connect(page: &str, origin: &str) -> Option<Self> {
        let client: ureq::Agent = ureq::Agent::config_builder()
            .proxy(None)
            .max_redirects(0)
            .http_status_as_error(false)
            .timeout_connect(Some(Duration::from_secs(3)))
            .timeout_recv_response(Some(Duration::from_secs(12)))
            .timeout_recv_body(Some(Duration::from_secs(3600)))
            .build()
            .into();
        let (id, pair) = challenge(&client, origin)?;
        Some(Self {
            page: page.into(),
            root: pair.root,
            origin: origin.into(),
            id,
            client,
        })
    }

    /// 在发送任何 Cookie 前复核配对，且只取该来源对应的 Cookie，不允许网页提供地址或令牌。
    pub fn authorize(&self, window: &WebviewWindow, target: &Target) -> Result<Access<'_>, String> {
        let (id, pair) = challenge(&self.client, &self.origin).ok_or(NOT_PAIRED)?;
        if self.id != id || pair.root != self.root {
            return Err(NOT_PAIRED.into());
        }
        let mut names = vec!["moegal_local_login"];
        if target.source == Source::Cloud {
            names.push(pair.cloud_cookie.as_deref().ok_or("未配置云端。")?);
        }
        // WebView2 按浏览器所见来源选择 Cookie，开发模式下页面端口与 Harness 不同。
        let url = Url::parse(&format!("{}/api/{}/", self.page, target.source.prefix()))
            .map_err(|_| NOT_PAIRED)?;
        let cookies = window
            .cookies_for_url(url)
            .map_err(|_| "无法读取当前登录状态。")?;
        let mut selected = Vec::new();
        for name in names {
            let cookie = cookies
                .iter()
                .find(|c| c.name() == name && c.http_only() == Some(true))
                .ok_or("登录已失效，请重新登录后再试。")?;
            selected.push(format!("{name}={}", cookie.value()));
        }
        Ok(Access {
            bridge: self,
            key: pair.key,
            cookie: selected.join("; "),
        })
    }
}

pub struct Access<'a> {
    bridge: &'a Bridge,
    cookie: String,
    key: String,
}

fn checked(response: Response) -> Result<Response, String> {
    match response.status().as_u16() {
        200 => Ok(response),
        401 => Err("账号已改变或登录已失效。".into()),
        403 => Err("没有权限访问这个文件或目录。".into()),
        404 | 410 => Err("文件或目录不存在，可能尚未创建、已移动或删除。".into()),
        409 | 412 => Err("文件已变化，请在文件面板刷新后重试。".into()),
        422 => Err("无效的文件引用，请刷新文件面板。".into()),
        _ => Err(OFFLINE.into()),
    }
}

impl Access<'_> {
    pub fn resolve(&self, target: &Target) -> Result<PathBuf, String> {
        if target.source != Source::Local {
            return Err("云端文件没有 Windows 路径。".into());
        }
        #[derive(Deserialize)]
        struct Relative {
            path: String,
        }
        let response = self
            .bridge
            .client
            .post(format!("{}/auth/desktop-file", self.bridge.origin))
            .header("Cookie", &self.cookie)
            .header("X-Moegal-Desktop", &self.key)
            .header("X-Moegal-User", target.owner.to_string())
            .send_json(&target.file)
            .map_err(|_| OFFLINE)?;
        let item: Relative = checked(response)?
            .body_mut()
            .with_config()
            .limit(256 * 1024)
            .read_json()
            .map_err(|_| "无法核对本机文件。")?;
        super::paths::workspace(&self.bridge.root, target, &item.path)
    }

    pub fn download(&self, target: &Target, head: bool) -> Result<Response, String> {
        let url = target.download_url(&self.bridge.origin)?;
        let client = &self.bridge.client;
        let req = if head {
            client.head(url.as_str())
        } else {
            client.get(url.as_str())
        };
        let response = checked(
            req.header("Cookie", &self.cookie)
                .header("X-Moegal-User", target.owner.to_string())
                .header("Accept-Encoding", "identity")
                .call()
                .map_err(|_| OFFLINE)?,
        )?;
        if let Some(expected) = &target.file.version {
            if etag(&response)? != *expected {
                return Err("文件已被替换，请刷新文件面板。".into());
            }
        }
        Ok(response)
    }
}

pub fn etag(response: &Response) -> Result<String, String> {
    response
        .headers()
        .get("etag")
        .and_then(|v| v.to_str().ok())
        .map(|v| v.trim_matches('"').to_owned())
        .filter(|v| !v.is_empty())
        .ok_or_else(|| "缺少文件版本，无法安全保存。".to_owned())
}

/// 所有文件名由已鉴权的下载响应提供，绝不使用网页传入的绝对路径。
pub fn filename(response: &Response) -> Result<String, String> {
    let name = response
        .headers()
        .get("content-disposition")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split_once("filename*=UTF-8''"))
        .map(|(_, value)| value)
        .ok_or("缺少下载文件名。")?;
    let value = percent_decode_str(name)
        .decode_utf8()
        .map_err(|_| "下载文件名编码有误。")?;
    super::paths::component(&value)?;
    Ok(value.into_owned())
}

impl Target {
    pub fn download_url(&self, origin: &str) -> Result<Url, String> {
        let file = &self.file;
        let route = format!(
            "{origin}/api/{}/{}/{}",
            self.source.prefix(),
            file.collection.prefix(),
            file.id
        );
        let mut url = match file.kind {
            Kind::File => {
                let mut url = Url::parse(&format!("{route}/download")).map_err(|_| NOT_PAIRED)?;
                url.query_pairs_mut().append_pair("path", &file.path);
                if let Some(version) = &file.version {
                    url.query_pairs_mut().append_pair("version", version);
                }
                url
            }
            Kind::Upload => Url::parse(&format!(
                "{route}/uploads/{}",
                file.upload_id.ok_or("缺少附件 ID。")?
            ))
            .map_err(|_| NOT_PAIRED)?,
            Kind::Directory => return Err("请选择文件。".into()),
        };
        url.query_pairs_mut()
            .append_pair("as_user", &self.owner.to_string());
        Ok(url)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::files::{transfer::Download, Collection, Reference};
    use std::{
        io::{BufRead, BufReader, Read},
        path::Path,
        process::{Command, Stdio},
    };

    #[test]
    #[ignore = "依赖项目的 Windows Python 虚拟环境和回环服务"]
    fn paired_harness() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .ancestors()
            .nth(2)
            .unwrap();
        let mut child = Command::new(root.join(".venv/Scripts/python.exe"))
            .args(["-X", "utf8", "-m", "tests.native_file_fixture"])
            .env("PYDANTIC_AI_NO_BANNER", "1")
            .current_dir(root)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut line = String::new();
        BufReader::new(child.stdout.take().unwrap())
            .read_line(&mut line)
            .unwrap();
        let data: serde_json::Value = serde_json::from_str(&line).unwrap();
        let field = |name: &str| data[name].as_str().unwrap();
        let bridge = Bridge::connect(field("origin"), field("origin")).expect("验证本机进程");
        let help = |workspace: &Path| {
            crate::files::attachment_help(field("origin"), field("origin"), Some(workspace))
        };
        assert!(help(&bridge.root).contains("可使用原生文件操作"));
        assert!(help(&bridge.root.join("wrong-root")).contains("工作区目录不一致"));
        let (id, pair) = challenge(&bridge.client, &bridge.origin).unwrap();
        assert_eq!(id, bridge.id);
        let access = Access {
            bridge: &bridge,
            key: pair.key,
            cookie: field("auth").to_owned(),
        };
        let mut file = Target {
            source: Source::Local,
            owner: field("owner").parse().unwrap(),
            file: Reference {
                kind: Kind::File,
                id: field("project").parse().unwrap(),
                path: "角色 #1.png".into(),
                collection: Collection::Workspaces,
                version: Some(field("version").to_owned()),
                upload_id: None,
            },
        };
        let path = access.resolve(&file).unwrap();
        assert!(path.ends_with("角色 #1.png"));
        let verify = |file: &Target, name: &str| {
            let desc = Download::describe(&access, file).unwrap();
            assert_eq!(desc.name, name);
            let mut bytes = Vec::new();
            desc.read(&access, file)
                .unwrap()
                .read_to_end(&mut bytes)
                .unwrap();
            assert_eq!(bytes, b"abc");
        };
        verify(&file, "角色 #1.png");
        // 大文件也要经过实际 HTTP 下载接口和写盘路径，首尾标记用来检查分块边界。
        file.file.path = "大模型 #2.blend".into();
        file.file.version = Some(field("large_version").into());
        let large = Download::describe(&access, &file).unwrap();
        assert_eq!(large.size, 501 * 1024 * 1024);
        let export = tempfile::tempdir().unwrap();
        let output = export.path().join(&large.name);
        let dest = crate::files::transfer::Destination::select(&output).unwrap();
        let mut received = 0;
        dest.write(
            file.source,
            large.size,
            large.read(&access, &file).unwrap(),
            &std::sync::atomic::AtomicBool::new(false),
            |p| received = p.written,
            || {
                assert!(Download::describe(&access, &file)? == large);
                Ok(())
            },
        )
        .unwrap();
        assert_eq!(received, large.size);
        let src = access.resolve(&file).unwrap();
        let checksum = |path: PathBuf| {
            use sha2::Digest;
            let mut hash = Sha256::new();
            let mut file = std::fs::File::open(path).unwrap();
            let mut chunk = vec![0; 1024 * 1024];
            loop {
                let n = file.read(&mut chunk).unwrap();
                if n == 0 {
                    break;
                }
                Digest::update(&mut hash, &chunk[..n]);
            }
            hash.finalize()
        };
        assert_eq!(checksum(src), checksum(output));
        file.file.path = "角色 #1.png".into();
        file.file.version = Some("out-of-date".into());
        assert!(access.resolve(&file).is_err());
        assert!(Download::describe(&access, &file).is_err());
        file.file.kind = Kind::Upload;
        file.file.version = None;
        file.file.upload_id = Some(field("upload").parse().unwrap());
        file.file.path.clear();
        assert!(access
            .resolve(&file)
            .unwrap()
            .ends_with("user_upload/test.txt"));
        verify(&file, "test.txt");
        file.source = Source::Cloud;
        file.file.kind = Kind::File;
        file.file.path = "背景/scene #1.png".into();
        file.file.upload_id = None;
        file.file.version = Some("v1".into());
        assert!(Download::describe(&access, &file).is_err());
        file.owner = field("cloud").parse().unwrap();
        assert!(access.resolve(&file).is_err());
        verify(&file, "scene #1.png");
        drop(child.stdin.take());
        assert!(child.wait().unwrap().success());
        assert!(mapping(&bridge.id).is_none());
    }
}
