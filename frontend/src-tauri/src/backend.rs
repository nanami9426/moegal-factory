//! 读取本机端口、验证进程身份并启动本次桌面会话自有的程序。

use crate::process::Managed;
use serde::Deserialize;
use std::{
    env, fs,
    fs::{File, OpenOptions},
    io::Write,
    net::{SocketAddr, TcpStream},
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};

pub const VITE: &str = "http://127.0.0.1:5173";

pub struct Options {
    pub root: PathBuf,
    pub config: PathBuf,
    pub dev: bool,
    pub external: bool,
}

impl Options {
    /// 可执行文件可以从资源管理器双击，运行目录不必是仓库根目录。
    pub fn from_args() -> Self {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .ancestors()
            .nth(2)
            .unwrap()
            .to_owned();
        let mut options = Self {
            config: root.join("harness.local.toml"),
            root,
            dev: false,
            external: false,
        };
        let mut args = env::args_os().skip(1);
        while let Some(arg) = args.next() {
            if arg == "--dev" {
                options.dev = true;
            } else if arg == "--external-backend" {
                options.external = true;
            } else if arg == "--config" {
                if let Some(path) = args.next() {
                    options.config = PathBuf::from(path);
                }
            }
        }
        options
    }

    pub fn logs(&self) -> PathBuf {
        self.root.join(".local/desktop/logs")
    }

    pub fn log(&self, message: &str) {
        if let Ok(mut file) = self.log_file("desktop.log") {
            let stamp = time::OffsetDateTime::now_utc()
                .format(&time::format_description::well_known::Rfc3339)
                .unwrap_or_default();
            let _ = writeln!(file, "{stamp} {message}");
        }
    }

    fn log_file(&self, name: &str) -> std::io::Result<File> {
        let directory = self.logs();
        fs::create_dir_all(&directory)?;
        let path = directory.join(name);
        if fs::metadata(&path).is_ok_and(|info| info.len() > 4 * 1024 * 1024) {
            let _ = fs::rename(&path, path.with_extension("log.1"));
        }
        OpenOptions::new().create(true).append(true).open(path)
    }

    pub fn endpoint(&self) -> Result<Endpoint, &'static str> {
        let raw = fs::read_to_string(&self.config).map_err(|_| {
            "无法读取本机配置。请先执行 python deploy.py harness init --mode local。"
        })?;
        Endpoint::parse(&raw, self.dev, self.external)
    }

    pub fn workspace_root(&self) -> Option<PathBuf> {
        let raw = fs::read_to_string(&self.config).ok()?;
        let config = toml::from_str::<toml::Table>(&raw).ok()?;
        let root = config
            .get("native")
            .and_then(|n| n.get("workspace_root"))
            .and_then(toml::Value::as_str)
            .unwrap_or(".local/windows");
        Some(self.root.join(root))
    }

    pub fn python(&self) -> Result<Managed, String> {
        let python = self.root.join(".venv/Scripts/python.exe");
        if !python.is_file() {
            return Err(
                "没有找到项目 Python 环境，请先运行 python deploy.py desktop start。".into(),
            );
        }
        let mut cmd = Command::new(python);
        cmd.current_dir(&self.root)
            .args([
                "-X",
                "utf8",
                "-m",
                "moegal_factory",
                "--mode",
                "local",
                "--desktop",
                "--config",
            ])
            .arg(&self.config)
            .env("PYDANTIC_AI_NO_BANNER", "1");
        if self.dev {
            cmd.arg("--api-only");
        }
        self.spawn(&mut cmd, "harness.log")
    }

    pub fn vite(&self, backend: &Endpoint) -> Result<Managed, String> {
        let mut cmd = Command::new("node.exe");
        cmd.current_dir(self.root.join("frontend"))
            .arg("desktop-vite.mjs")
            .env("MOEGAL_DESKTOP_BACKEND", backend.origin());
        self.spawn(&mut cmd, "vite.log")
    }

    fn spawn(&self, cmd: &mut Command, log: &str) -> Result<Managed, String> {
        self.log_file(log)
            .and_then(|file| Managed::spawn(cmd, file))
            .map_err(|e| format!("无法启动子进程，请检查开发环境和日志目录。{e}"))
    }
}

#[derive(Deserialize)]
struct Profile {
    runtime: Runtime,
    #[serde(default)]
    server: Server,
}

#[derive(Deserialize)]
struct Runtime {
    mode: String,
    web: Option<bool>,
}

#[derive(Deserialize, Default)]
struct Server {
    host: Option<String>,
    port: Option<u16>,
    public_origin: Option<String>,
}

#[derive(Deserialize)]
struct RuntimeInfo {
    mode: String,
    #[serde(rename = "cloud_configured")]
    _cloud_configured: bool,
}

#[derive(Clone, Debug)]
pub struct Endpoint(pub SocketAddr);

impl Endpoint {
    fn parse(raw: &str, dev: bool, external: bool) -> Result<Self, &'static str> {
        // 不输出 TOML 解析异常原文，错误行有可能包含上游密钥。
        let profile: Profile = toml::from_str(raw)
            .map_err(|_| "本机 TOML 配置无效，请检查 runtime 和 server 设置。")?;
        if profile.runtime.mode != "local" {
            return Err("请使用 runtime.mode 为 local 的本机配置。");
        }
        if !dev && !external && profile.runtime.web == Some(false) {
            return Err("本机未启用页面托管。请启用 runtime.web 或使用 desktop dev。");
        }
        let host = match profile.server.host.as_deref().unwrap_or("127.0.0.1") {
            "localhost" | "127.0.0.1" => "127.0.0.1",
            "::1" => "[::1]",
            _ => return Err("桌面端仅允许连接 Windows 本机回环地址。"),
        };
        let port = profile.server.port.unwrap_or(5000);
        if port == 0 || (dev && port == 5173) {
            return Err("请为 Harness 选择有效端口，开发模式的 5173 由 Vite 使用。");
        }
        let endpoint = Self(format!("{host}:{port}").parse().unwrap());
        let origin = profile.server.public_origin.unwrap_or_default();
        if !origin.is_empty() && origin != endpoint.page(dev) {
            return Err("server.public_origin 与桌面页面来源不同，建议本机配置留空。");
        }
        Ok(endpoint)
    }

    pub fn origin(&self) -> String {
        format!("http://{}", self.0)
    }

    pub fn page(&self, dev: bool) -> String {
        if dev {
            VITE.to_owned()
        } else {
            self.origin()
        }
    }

    pub fn occupied(&self) -> bool {
        TcpStream::connect_timeout(&self.0, Duration::from_millis(300)).is_ok()
    }

    pub fn vite_occupied() -> bool {
        Self(SocketAddr::from(([127, 0, 0, 1], 5173))).occupied()
    }
}

/// 探测只访问本机，不跟随重定向，不向系统 HTTP 代理发送本机请求。
pub struct Probe(ureq::Agent);

impl Probe {
    pub fn new() -> Self {
        let config = ureq::Agent::config_builder()
            .proxy(None)
            .max_redirects(0)
            .timeout_global(Some(Duration::from_secs(2)))
            .build();
        Self(config.into())
    }

    pub fn ready(&self, origin: &str, expected: Option<&str>) -> bool {
        let Ok(mut response) = self.0.get(format!("{origin}/auth/runtime")).call() else {
            return false;
        };
        if !response.status().is_success() {
            return false;
        }
        if let Some(id) = expected {
            if id.is_empty()
                || response
                    .headers()
                    .get("x-moegal-instance")
                    .and_then(|header| header.to_str().ok())
                    != Some(id)
            {
                return false;
            }
        }
        response
            .body_mut()
            .with_config()
            .limit(4096)
            .read_json::<RuntimeInfo>()
            .is_ok_and(|runtime| runtime.mode == "local")
    }

    /// 只有用户明确选择外部模式时才允许连接没有私有控制管道的服务。
    pub fn external(&self, origin: &str) -> bool {
        if !self.ready(origin, None) {
            return false;
        }
        let Ok(mut response) = self.0.get(format!("{origin}/openapi.json")).call() else {
            return false;
        };
        if !response.status().is_success() {
            return false;
        }
        response
            .body_mut()
            .with_config()
            .limit(2_000_000)
            .read_json::<serde_json::Value>()
            .is_ok_and(|doc| {
                doc["info"]["title"] == "Moegal Factory Agent"
                    && doc["paths"]["/auth/local-session"]["post"].is_object()
            })
    }

    pub fn has_page(&self, origin: &str) -> bool {
        let Ok(mut response) = self.0.get(format!("{origin}/")).call() else {
            return false;
        };
        if !response.status().is_success() {
            return false;
        }
        response
            .body_mut()
            .with_config()
            .limit(128_000)
            .read_to_string()
            .is_ok_and(|html| html.contains("id=\"root\"") && html.contains("type=\"module\""))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{io::Read, net::TcpListener, thread};

    fn response(status: &str, headers: &str, body: &str) -> String {
        let socket = TcpListener::bind("127.0.0.1:0").unwrap();
        let origin = format!("http://{}", socket.local_addr().unwrap());
        let message = format!(
            "HTTP/1.1 {status}\r\n{headers}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        thread::spawn(move || {
            let (mut stream, _) = socket.accept().unwrap();
            let mut buffer = [0; 4096];
            let _ = stream.read(&mut buffer).unwrap();
            stream.write_all(message.as_bytes()).unwrap();
        });
        origin
    }

    #[test]
    fn warn_before_attaching_to_an_older_harness() {
        let origin = response(
            "200 OK",
            "Content-Type: application/json",
            r#"{"mode":"local","cloud_configured":true}"#,
        );
        let help = crate::files::attachment_help(&origin, &origin, Some(Path::new("workspace")));
        for text in ["旧版本", "在资源管理器中打开", "复制项目路径", "重试"] {
            assert!(help.contains(text));
        }
    }

    #[test]
    fn owned_service_must_match_the_pipe() {
        let info = r#"{"mode":"local","cloud_configured":false}"#;
        let probe = Probe::new();
        let server = || response("200 OK", "X-Moegal-Instance: abc", info);
        assert!(probe.ready(&server(), Some("abc")));
        assert!(!probe.ready(&server(), Some("wrong")));
        assert!(!probe.ready(
            &response("200 OK", "Content-Type: application/json", info),
            Some("abc")
        ));
        let other = r#"{"mode":"cloud","cloud_configured":false}"#;
        assert!(!probe.ready(
            &response("200 OK", "X-Moegal-Instance: abc", other),
            Some("abc")
        ));
        let redirect = response("302 Found", "Location: http://127.0.0.1:1/", info);
        assert!(!probe.ready(&redirect, None));
    }

    #[test]
    fn only_local_loopback() {
        let local = "[runtime]\nmode='local'\n";
        assert_eq!(
            Endpoint::parse(local, false, false).unwrap().origin(),
            "http://127.0.0.1:5000"
        );
        let ipv6 = format!("{local}[server]\nhost='::1'\nport=5508");
        assert_eq!(
            Endpoint::parse(&ipv6, false, false).unwrap().origin(),
            "http://[::1]:5508"
        );
        for raw in [
            "[runtime]\nmode='cloud'",
            "[runtime]\nmode='local'\n[server]\nhost='0.0.0.0'",
            "[runtime]\nmode='local'\n[server]\nport=5173",
        ] {
            assert!(Endpoint::parse(raw, true, false).is_err());
        }
    }

    #[test]
    fn api_only_needs_vite() {
        let raw = "[runtime]\nmode='local'\nweb=false";
        assert!(Endpoint::parse(raw, false, false).is_err());
        assert_eq!(Endpoint::parse(raw, true, false).unwrap().page(true), VITE);
    }
}
