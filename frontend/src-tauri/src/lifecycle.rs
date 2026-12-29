//! 所有起停和确认动作串行执行。UI 线程仅发消息，等待 Python 和 HTTP 不阻塞窗口。

use crate::{
    backend::{Endpoint, Options, Probe},
    commands::{Action, Screen},
    process::{Event, Managed},
    window,
};
use std::{
    sync::mpsc::{Receiver, RecvTimeoutError},
    time::{Duration, Instant},
};
use tauri::{AppHandle, Manager};
use tauri_plugin_window_state::AppHandleExt;

const TICK: Duration = Duration::from_millis(150);
const START_TIMEOUT: Duration = Duration::from_secs(45);
const STOP_TIMEOUT: Duration = Duration::from_secs(12);
const RETRY_WINDOW: Duration = Duration::from_secs(60);

#[derive(PartialEq, Clone, Copy)]
enum Phase {
    Starting,
    Running,
    Failed,
    Confirm,
    Stopping,
}

#[derive(Default)]
struct Restarts(Vec<Instant>);

impl Restarts {
    fn permit(&mut self, now: Instant) -> bool {
        self.0
            .retain(|&time| now.duration_since(time) < RETRY_WINDOW);
        if self.0.len() >= 2 {
            return false;
        }
        self.0.push(now);
        true
    }
}

struct Supervisor {
    app: AppHandle,
    options: Options,
    phase: Phase,
    endpoint: Option<Endpoint>,
    probe: Probe,
    instance: Option<String>,
    python: Option<Managed>,
    vite: Option<Managed>,
    vite_ready: bool,
    attach: bool,
    hidden: bool,
    before_confirm: Option<(Phase, Screen)>,
    deadline: Instant,
    restarts: Restarts,
    missed: u8,
}

pub fn run(app: AppHandle, messages: Receiver<Action>) {
    let mut host = Supervisor {
        app,
        options: Options::from_args(),
        phase: Phase::Starting,
        endpoint: None,
        probe: Probe::new(),
        instance: None,
        python: None,
        vite: None,
        vite_ready: false,
        attach: false,
        hidden: false,
        before_confirm: None,
        deadline: Instant::now(),
        restarts: Restarts::default(),
        missed: 0,
    };
    host.start();
    loop {
        match messages.recv_timeout(TICK) {
            Ok(action) => host.action(action),
            Err(RecvTimeoutError::Disconnected) => return,
            Err(RecvTimeoutError::Timeout) => (),
        }
        if host.phase == Phase::Stopping {
            host.finish();
            return;
        }
        host.tick();
    }
}

impl Supervisor {
    fn screen(&self, screen: Screen) {
        window::update(&self.app, screen);
    }

    fn show(&mut self) {
        self.hidden = false;
        if self.phase == Phase::Running {
            window::hide(&self.app, "status");
            window::show(&self.app, "main");
        } else {
            window::show(&self.app, "status");
        }
    }

    fn start(&mut self) {
        self.phase = Phase::Starting;
        self.attach = false;
        self.missed = 0;
        self.deadline = Instant::now() + START_TIMEOUT;
        if let Err(message) = self.launch() {
            self.fail(&message);
        }
    }

    fn launch(&mut self) -> Result<(), String> {
        if self.options.dev && self.vite.is_none() && Endpoint::vite_occupied() {
            return Err("开发端口 5173 已被占用。请检查其他 Vite 实例，释放端口后重试。".into());
        }
        // 界面或 Vite 失败时先保留健康的调度器，避免“重试”中断已经在做的任务。
        if self.python.is_none() {
            let endpoint = self.options.endpoint()?;
            let origin = endpoint.origin();
            if self
                .endpoint
                .as_ref()
                .is_some_and(|old| old.0 != endpoint.0)
            {
                self.stop_vite();
            }
            self.endpoint = Some(endpoint.clone());
            if self.options.external {
                if !self.probe.external(&origin) {
                    return Err(format!(
                        "未能在 {origin} 验证本机 Harness。请先启动调试后端，再重试。"
                    ));
                }
            } else if endpoint.occupied() {
                self.attach = self.probe.external(&origin);
                let help = if self.attach {
                    crate::files::attachment_help(
                        &endpoint.page(self.options.dev),
                        &origin,
                        self.options.workspace_root().as_deref(),
                    )
                } else {
                    "端口被其他程序占用。请检查 server.port 或关闭占用程序。".to_owned()
                };
                return Err(format!("{origin}\n{help}"));
            } else {
                self.options.log("启动本机 Harness");
                self.python = Some(self.options.python()?);
            }
        }
        self.screen(Screen::new(
            "starting",
            "正在连接工作台",
            if self.options.dev {
                "正在等待本机服务和 Vite 就绪…"
            } else {
                "正在等待本机服务完成初始化…"
            },
        ));
        Ok(())
    }

    fn fail(&mut self, message: &str) {
        self.app.state::<crate::files::FileState>().clear();
        self.phase = Phase::Failed;
        self.options.log(message);
        let title = if self.attach {
            "本机服务已在运行"
        } else {
            "暂时无法打开工作台"
        };
        let mut screen = Screen::new("failed", title, message);
        screen.attach = self.attach;
        self.screen(screen);
        if !self.hidden {
            window::show(&self.app, "status");
        }
    }

    fn tick(&mut self) {
        if matches!(self.phase, Phase::Failed | Phase::Confirm) {
            return;
        }
        if let Some(python) = self.python.as_mut() {
            if self.instance.is_none() {
                match python.receive(Duration::ZERO) {
                    Some(Event::Ready { instance }) => self.instance = Some(instance),
                    Some(Event::MissingWeb) => {
                        self.python = None;
                        return self.fail(
                            "未找到前端资源，请运行 python deploy.py desktop start 重新构建。",
                        );
                    }
                    Some(Event::PortBusy) => {
                        self.python = None;
                        return self.fail("本机端口已被占用，请检查 server.port。");
                    }
                    _ => (),
                }
            }
            if python.exited() {
                self.python = None;
                if self.instance.take().is_none() {
                    return self.fail("后端启动失败。请检查本机配置、SQLite 是否正由其他进程调度，以及 harness.log。");
                }
                return self.recover("本机服务意外退出");
            }
        }
        // 先确认自有 Python 已经监听，避免在配置失败或端口冲突时遗留 Vite。
        if self.phase == Phase::Starting
            && self.options.dev
            && self.vite.is_none()
            && (self.options.external || self.instance.is_some())
        {
            match self.options.vite(self.endpoint.as_ref().unwrap()) {
                Ok(vite) => {
                    self.vite = Some(vite);
                    self.vite_ready = false;
                }
                Err(message) => return self.fail(&message),
            }
        }
        if let Some(vite) = self.vite.as_mut() {
            if !self.vite_ready {
                self.vite_ready = matches!(vite.receive(Duration::ZERO), Some(Event::Ready { .. }));
            }
            if vite.exited() {
                self.vite = None;
                if !self.vite_ready {
                    return self.fail("Vite 启动失败。请检查 5173 端口及 vite.log。");
                }
                self.vite_ready = false;
                return self.recover("Vite 意外退出");
            }
        }
        if self.phase == Phase::Starting {
            if Instant::now() >= self.deadline {
                return self.fail("等待工作台超时，请检查服务状态和日志后重试。");
            }
            if (self.options.external || self.instance.is_some())
                && (!self.options.dev || self.vite_ready)
            {
                self.connect();
            }
        } else if Instant::now() >= self.deadline {
            self.deadline = Instant::now() + Duration::from_secs(5);
            let page = self.endpoint.as_ref().unwrap().page(self.options.dev);
            if self.probe.ready(&page, self.instance.as_deref()) {
                self.missed = 0;
            } else {
                self.missed += 1;
                if self.missed >= 3 {
                    self.fail(
                        "无法确认原本机服务的状态。请检查服务后重试，现有进程不会被强制关闭。",
                    );
                }
            }
        }
    }

    fn recover(&mut self, message: &str) {
        self.app.state::<crate::files::FileState>().clear();
        self.options.log(message);
        if self.python.is_none() && !self.options.external {
            self.stop_vite();
        }
        if !self.restarts.permit(Instant::now()) {
            return self.fail("本机进程多次意外退出，已停止自动重启。请检查日志后重试。");
        }
        if !self.hidden {
            window::show(&self.app, "status");
        }
        self.start();
    }

    fn connect(&mut self) {
        let endpoint = self.endpoint.as_ref().unwrap();
        let page = endpoint.page(self.options.dev);
        if !self.probe.ready(&page, self.instance.as_deref()) {
            return self.fail("网页所在端口未返回预期的本机服务标识，已阻止加载。");
        }
        if !self.probe.has_page(&page) {
            return self.fail(
                "未找到鸽酱页面。如果后端只提供 API，请使用 desktop dev --external-backend。",
            );
        }
        let paired = self
            .options
            .workspace_root()
            .is_some_and(|root| crate::files::bind(&self.app, &page, &endpoint.origin(), &root));
        if !paired {
            self.options
                .log("本机文件通道未配对，保留工作台预览和下载。");
        }
        if let Err(error) = window::workbench(&self.app, &page, paired) {
            return self.fail(&format!("创建工作台窗口失败，{error}"));
        }
        self.phase = Phase::Running;
        self.deadline = Instant::now() + Duration::from_secs(5);
        let mode = if self.options.external {
            "外部服务，退出桌面后继续运行。"
        } else {
            "由鸽酱管理，退出桌面时一并停止。"
        };
        let files = if paired {
            "原生文件操作已启用"
        } else {
            "原生文件操作未启用，请核对本机配置和服务版本。"
        };
        let detail = format!("本机 Harness  ·  {}\n{mode}\n{files}", endpoint.origin());
        self.options.log(&detail);
        self.screen(Screen::new("running", "本机服务已连接", &detail));
        window::hide(&self.app, "status");
        if !self.hidden {
            self.show();
        }
    }

    fn action(&mut self, action: Action) {
        match action {
            Action::Quit if self.phase != Phase::Confirm => self.try_exit(),
            Action::Confirm if self.phase == Phase::Confirm => self.phase = Phase::Stopping,
            Action::Show | Action::Quit => self.show(),
            Action::Cancel => {
                self.restore();
                if self.phase == Phase::Running {
                    window::hide(&self.app, "status");
                } else {
                    self.hide();
                }
            }
            Action::Hide => {
                self.restore();
                self.hide();
            }
            Action::Status => {
                self.hidden = false;
                window::show(&self.app, "status");
            }
            Action::Logs => {
                let _ = std::fs::create_dir_all(self.options.logs());
                let _ = tauri_plugin_opener::open_path(self.options.logs(), None::<&str>);
            }
            Action::Retry | Action::Attach if self.phase == Phase::Failed => {
                if action == Action::Attach {
                    if !self.attach {
                        return;
                    }
                    self.options.external = true;
                }
                if self.python.as_mut().is_some_and(Managed::exited) {
                    self.python = None;
                    self.instance = None;
                }
                if self.vite.as_mut().is_some_and(Managed::exited) {
                    self.vite = None;
                    self.vite_ready = false;
                }
                self.restarts = Restarts::default();
                self.hidden = false;
                self.start();
            }
            _ => (),
        }
    }

    fn hide(&mut self) {
        self.hidden = true;
        window::hide(&self.app, "main");
        window::hide(&self.app, "status");
    }

    fn restore(&mut self) {
        if let Some((phase, screen)) = self.before_confirm.take() {
            self.phase = phase;
            self.screen(screen);
        }
    }

    fn try_exit(&mut self) {
        if self.app.state::<crate::files::FileState>().busy() {
            return self.confirm_exit("文件正在保存，退出将取消保存并中断本机任务。".into());
        }
        let Some(child) = self.python.as_mut() else {
            self.phase = Phase::Stopping;
            return;
        };
        let result = if child.exited() {
            Some(Event::Stopping)
        } else if self.instance.is_some() && child.send("try_exit").is_ok() {
            child.receive(Duration::from_secs(4))
        } else {
            None
        };
        let detail = match result {
            Some(Event::Stopping) => {
                self.phase = Phase::Stopping;
                return;
            }
            Some(Event::Busy {
                jobs,
                replies,
                writes,
            }) => {
                format!("后台任务 {jobs} 项，回复或压缩 {replies} 项，上传等写入 {writes} 项。\n退出会中断正在本机执行的操作。云端任务继续运行。")
            }
            _ => "暂时无法确认工作量。强制退出可能中断本机回复、上传和后台任务。".to_owned(),
        };
        self.confirm_exit(detail);
    }

    fn confirm_exit(&mut self, detail: String) {
        let screen = self
            .app
            .state::<crate::commands::Desktop>()
            .screen
            .lock()
            .unwrap()
            .clone();
        self.before_confirm = Some((self.phase, screen));
        self.phase = Phase::Confirm;
        self.screen(Screen::new("confirm", "确认退出鸽酱？", &detail));
        window::show(&self.app, "status");
    }

    fn stop_vite(&mut self) {
        if let Some(vite) = self.vite.take() {
            vite.stop(Duration::from_secs(2));
        }
        self.vite_ready = false;
    }

    fn finish(&mut self) {
        {
            let files = self.app.state::<crate::files::FileState>();
            files.clear();
            // 先让分块写入任务删除未提交的临时文件，再关闭窗口和进程。
            let deadline = Instant::now() + Duration::from_secs(3);
            while files.busy() && Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(50));
            }
        }
        self.options.log("正在退出桌面");
        self.screen(Screen::new("stopping", "正在退出鸽酱", "正在释放本机资源…"));
        let _ = self.app.save_window_state(window::STATE);
        // 先关闭 WebView 的 SSE 长连接，留出时间让 Uvicorn 执行 lifespan 清理。
        if let Some(main) = self.app.get_webview_window("main") {
            let _ = main.destroy();
        }
        self.stop_vite();
        if let Some(python) = self.python.take() {
            python.stop(STOP_TIMEOUT);
        }
        self.options.log("桌面已退出");
        self.app.exit(0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bounded_restarts() {
        let now = Instant::now();
        let mut limit = Restarts::default();
        assert!(limit.permit(now));
        assert!(limit.permit(now + Duration::from_secs(1)));
        assert!(!limit.permit(now + Duration::from_secs(59)));
        assert!(limit.permit(now + Duration::from_secs(60)));
    }
}
