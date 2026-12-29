# Windows 桌面工作台

[Wiki 首页](../README.md) · [本机与云端](../architecture.md#本机与云端怎样协作) · [模型配置](deployment.md#上游模型配置)

鸽酱用 Tauri 2 创建 Windows 窗口，在 WebView2 中运行同一套 React 工作台。关闭窗口后，正在执行的本机任务可以继续。桌面版使用本机 Harness、SQLite 和原有的托管工作区，云端离线也能打开。

## 第一次运行

在 Windows 上准备 Python 3.11+、uv、Node.js 22.12+、npm、Rust Stable MSVC、Visual Studio 的「使用 C++ 的桌面开发」工作负载、Windows SDK 和 WebView2 Runtime。安装 Rust 后重新打开终端。在仓库根目录执行下面的命令。

```powershell
python deploy.py harness init --mode local
# 在 harness.local.toml 中填入模型配置。已有本机配置的用户可以跳过初始化。
python deploy.py desktop doctor
python deploy.py desktop start
```

`doctor` 检查工具链、本机配置和端口。首次运行时，项目 Python 和 Tauri 前端依赖可能显示缺失，`start` 会按锁文件准备这些依赖并编译程序。如果只想运行本机工作台，留空 `runtime.cloud_url`，无需启动 WSL、Docker 或 PostgreSQL。

`start` 使用本机后端托管的 `frontend/dist`，保留 `runtime.web = true`。编译完成后也可直接双击 `frontend\src-tauri\target\release\moegal-desktop.exe`。这个程序依赖当前仓库、`.venv` 和构建好的网页资源。更新源代码后再次执行 `start`。

**如果已经有本机服务在运行**，启动页会先检查原生文件操作是否可用。配对通过后可选「连接现有服务」，退出桌面时原服务仍会运行。如果提示文件配对失败，继续连接会缺少「在资源管理器中打开」和「复制项目路径」。确认原服务没有未完成的操作后，在原终端停止它，再点启动页的「重试」，由桌面启动新版服务。若用 IDE 调试，先核对工作区配置并在 IDE 中重启后端。

其他程序占用了配置端口时，请更换 `server.port` 或释放端口。换端口不能解除 SQLite 的独占调度锁，同一数据库只能交给一个 Harness。

## 工作台右键菜单

在托盘的「本机服务状态」确认原生文件操作已启用后，右键本机项目可打开资源管理器，右键文件和任务产物可定位、另存为或复制图片。[Windows 原生文件操作](native-files.md)

右键点击目标即可操作，不必先切换聊天。右键另一行可直接换菜单。方向键选择，Enter 执行，Esc 关闭当前菜单。工作台空白处不弹出网页菜单，输入框和重命名框保留系统的文本编辑菜单。普通浏览器仍使用浏览器菜单。

| 右键位置 | 常用操作 |
| --- | --- |
| 侧栏对话 | 重命名、复制对话名称、删除对话。 |
| 项目 | 在此项目中新建对话、查看项目文件、复制项目名称、移除项目。在当前项目内查看文件会保留当前聊天。 |
| 提问、回答 | 复制消息、将提问放入输入框。回答可复制正文或 Markdown，也可查看对话轨迹。 |
| 聊天中选中的文字、代码块 | 复制或[引用到输入框](../frontend/chat.md#桌面端引用和复制)。选区优先于整段回答或代码。 |
| 已发送的图片和附件 | [查看原图、预览、下载或复制文件名](../frontend/uploads.md#在聊天里预览文件)。 |
| 文件、文件夹或目录留白 | 按权限显示[文件操作](../frontend/projects.md#在文件面板整理素材)。在可写目录留白处可以新建文件夹、添加文件或刷新。 |

例如，右键另一个项目选择「查看项目文件」，再右键文件复制相对路径。核对文件面板标注的执行环境和路径，按 Esc 应只收起菜单。删除文件、删除对话和移除项目仍需确认。

[菜单组件](../../frontend/src/components/ui/context-menu.tsx)使用 Base UI 定位和处理键盘操作。[菜单样式](../../frontend/src/components/ui/context-menu.css)与工作台共用主题色。项目和对话入口见[侧栏](../../frontend/src/chat/chat-shell.tsx)和[历史记录行](../../frontend/src/chat/history-row.tsx)。在已安装依赖的仓库根目录运行 `npm --prefix frontend run test:e2e -- desktop-`，可检查[侧栏](../../frontend/tests/desktop-sidebar.spec.ts)、[聊天](../../frontend/tests/desktop-chat.spec.ts)、[附件](../../frontend/tests/desktop-attachments.spec.ts)和[文件](../../frontend/tests/desktop-files.spec.ts)。

## 关窗和退出

| 操作 | 结果 |
| --- | --- |
| 最小化 | 窗口留在任务栏。 |
| 点击 × 或按 Alt + F4 | 隐藏到系统托盘，保留页面、草稿和运行中的任务。 |
| 单击托盘图标或再次启动 | 恢复已有窗口。切换配置或运行模式前，先从托盘退出。 |
| 右击托盘，选择「本机服务状态」 | 查看当前地址和后端由谁管理。 |
| 选择「退出鸽酱」 | 检查自有后端的后台任务、回复、压缩和上传等写入。空闲时正常关闭。 |
| 有未完成操作时选择「隐藏到托盘」 | 留在后台继续工作。选择「停止并退出」会中断本机操作。 |

云端已接收的任务由云端服务继续处理。断开桌面程序不会停止云端调度。需要备份本机数据时，请确认**本机后端已经退出**，关闭窗口或退出外部连接模式都会保留后端。[备份范围](../backend/storage.md#数据放在哪里)

## 开发与调试

| 场景 | 命令 |
| --- | --- |
| 桌面开发，自动启动本机后端和 Vite | `python deploy.py desktop dev` |
| IDE 已经启动本机后端 | `python deploy.py desktop dev --external-backend` |
| 复用已有且托管网页的本机后端 | `python deploy.py desktop start --external-backend` |
| 使用独立测试配置 | `python deploy.py desktop dev --config D:\MoegalTests\local.toml` |

开发模式由桌面端启动自己的 Vite，使用 `http://127.0.0.1:5173`，请勿同时运行另一份 Vite。修改 React 组件会触发热更新。修改 Rust 后退出并重跑 `dev`。调试 Python 时，在 IDE 中以仓库为工作目录，选择 `.venv`，启动模块 `moegal_factory` 并传入 `--mode local --api-only`，再运行外部后端模式。调试端口要与本机 TOML 一致，`server.public_origin` 建议留空。外部服务由原终端或 IDE 负责启动、重启和停止。

普通浏览器开发仍可分别启动 `python deploy.py harness start --mode local --api-only` 和 `npm --prefix frontend run dev`。只使用浏览器时不需要 Rust。

## 启动失败时

从托盘或状态页打开日志目录 `.local/desktop/logs/`。`desktop.log` 保存起停记录，`harness.log` 记录后端启动信息，`vite.log` 记录开发服务器错误。

- 首次启动出现配置或数据库错误，核对 `harness.local.toml` 和已运行的本机进程，修复后点「重试」。
- 工作台运行期间，自有进程异常退出后，60 秒内至多自动重启两次。超出次数需要手动重试。重开后检查会话中断提示，未完成的操作可能需要手动恢复。
- 报告端口不匹配时运行 `python deploy.py desktop doctor`。外部后端须提供本机 `/auth/runtime` 和 `/openapi.json`。只提供 API 的服务请使用开发模式。

## 实现入口

- [启动脚本](../../deploy.py)准备依赖和前端资源，[自检](../../moegal_factory/desktop_doctor.py)检查本机环境。
- [桌面入口](../../frontend/src-tauri/src/main.rs)注册单实例、[托盘](../../frontend/src-tauri/src/tray.rs)和[窗口](../../frontend/src-tauri/src/window.rs)。窗口记住尺寸、位置与最大化状态。网页外链交给默认浏览器。
- [生命周期管理](../../frontend/src-tauri/src/lifecycle.rs)协调[进程创建](../../frontend/src-tauri/src/process.rs)和[本机服务检查](../../frontend/src-tauri/src/backend.rs)。桌面创建的 Python 和 Vite 各有一个 Windows 作业对象，宿主异常退出时由系统清理所属进程树。
- [桌面控制器](../../moegal_factory/desktop.py)在后端完成数据库初始化和监听后通过管道报告就绪。桌面端比对管道和 HTTP 的实例标识。退出请求走父子进程管道，网页没有 HTTP 关机接口。只有[内嵌状态页](../../frontend/src-tauri/boot/index.html)获得[桌面控制权限](../../frontend/src-tauri/capabilities/status.json)。
- [桌面页面适配](../../frontend/src/desktop/runtime.ts)处理标题与链接。[Vite 启动入口](../../frontend/desktop-vite.mjs)使用[现有代理](../../frontend/proxy.ts)，Cookie、上传、下载和 SSE 都沿用当前页面的来源。

## 如何验证

1. 启动桌面，创建本机项目并发送消息。调整窗口大小，关闭后再次启动，确认原窗口和项目仍在。通过托盘彻底退出，再打开检查位置、大小和项目历史。
2. 用外部后端模式打开桌面，退出后在原终端执行 `python deploy.py harness status --mode local`，应仍能连接服务。
3. 在仓库根目录运行以下检查。最后一项需要先构建 Release 程序、退出鸽酱并保留交互式 Windows 桌面。验证使用回环模拟模型、临时 SQLite 和真实 PowerShell 命令，测试文件仅写入临时工作区。

```powershell
cargo fmt --manifest-path frontend/src-tauri/Cargo.toml --all -- --check
cargo clippy --locked --manifest-path frontend/src-tauri/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path frontend/src-tauri/Cargo.toml
uv run --locked python -m unittest tests.test_desktop -v
uv run --locked python -m tests.desktop_smoke -v
```

[退出检查与进程协议测试](../../tests/test_desktop.py) · [Windows 托盘与真实任务测试](../../tests/desktop_smoke.py) · [全量回归](deployment.md#开发验证)
