mod gateway;
mod process;
mod updates;

use std::{
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, Sender},
        Mutex,
    },
    thread,
};

use serde::Serialize;
#[cfg(windows)]
use std::{
    ffi::OsString,
    os::windows::ffi::{OsStrExt, OsStringExt},
};
use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent},
    webview::NewWindowResponse,
    window::{Effect, EffectsBuilder},
    AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
    WindowEvent,
};
use tauri_plugin_window_state::StateFlags;
#[cfg(windows)]
use windows::{
    core::PCWSTR,
    Win32::{
        Foundation::HWND,
        System::Com::{
            CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, IBindCtx,
            CLSCTX_INPROC_SERVER, COINIT_APARTMENTTHREADED,
        },
        UI::Shell::{
            FileOpenDialog, IFileOpenDialog, SHOpenFolderAndSelectItems, SHParseDisplayName,
            FOS_FORCEFILESYSTEM, FOS_PATHMUSTEXIST, FOS_PICKFOLDERS, SIGDN_FILESYSPATH,
        },
    },
};

use gateway::{Gateway, ORIGIN};

const BOOTSTRAP: &str = "index.html";
const HOME: &str = "/dashboard";
const BUILD: &str = concat!(
    "v",
    env!("PRISM_BUILD_VERSION"),
    " (",
    env!("PRISM_GIT_SHA"),
    ")"
);

#[derive(Clone, Copy)]
enum Status {
    Starting,
    External,
    Managed,
    Failed(&'static str),
}

impl Status {
    fn ready(self) -> bool {
        matches!(self, Self::External | Self::Managed)
    }

    fn label(self) -> &'static str {
        match self {
            Self::Starting => "正在检查本地网关…",
            Self::External => "外部实例",
            Self::Managed => "桌面托管",
            Self::Failed(message) => message,
        }
    }
}

enum Action {
    Retry,
    Restart,
    Watchdog,
    Quit,
}

struct Desktop {
    status: Mutex<Status>,
    config: PathBuf,
    resources: PathBuf,
    route: Mutex<&'static str>,
    closing: AtomicBool,
    can_exit: AtomicBool,
    actions: Sender<Action>,
}

fn console_url(path: &str) -> Url {
    Url::parse(&format!("{ORIGIN}{path}")).expect("valid fixed Prism console route")
}

fn console_route(url: &Url) -> bool {
    url.scheme() == "http"
        && url.host_str() == Some("127.0.0.1")
        && url.port() == Some(gateway::PORT)
        && url.username().is_empty()
        && url.password().is_none()
        && matches!(
            url.path(),
            "/" | "/chat" | "/dashboard" | "/studio" | "/model-settings" | "/settings"
        )
}

fn bootstrap_url(url: &Url) -> bool {
    matches!(
        (url.scheme(), url.host_str()),
        ("tauri", Some("localhost")) | ("http", Some("tauri.localhost"))
    ) && url.port().is_none()
        && url.username().is_empty()
        && url.password().is_none()
        && matches!(url.path(), "/" | "/index.html")
}

fn bootstrap_address() -> Url {
    let url = if cfg!(windows) {
        "http://tauri.localhost/index.html"
    } else {
        "tauri://localhost/index.html"
    };
    Url::parse(url).expect("valid bundled bootstrap page")
}

fn show(window: &WebviewWindow) {
    let _ = window.unminimize();
    let _ = window.show();
    let _ = window.set_focus();
}

fn show_route(app: &AppHandle, route: Option<&'static str>) {
    let state = app.state::<Desktop>();
    if state.closing.load(Ordering::Acquire) {
        return;
    }
    if let Some(path) = route {
        *state.route.lock().unwrap() = path;
    }
    let status = *state.status.lock().unwrap();
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    if let Some(path) = route.filter(|_| status.ready()) {
        if window.url().is_ok_and(|url| console_route(&url)) {
            let script = format!(
                "history.pushState(null, '', '{}'); window.dispatchEvent(new PopStateEvent('popstate'));",
                path,
            );
            let _ = window.eval(script);
        } else {
            let _ = window.navigate(console_url(path));
        }
    }
    show(&window);
}

#[derive(Serialize)]
struct BootstrapStatus {
    status: &'static str,
    busy: bool,
    can_retry: bool,
    source: &'static str,
    root: Option<String>,
    build: &'static str,
    target: &'static str,
}

fn validate_bootstrap(window: &WebviewWindow) -> Result<(), &'static str> {
    if window.label() == "main" && window.url().is_ok_and(|url| bootstrap_url(&url)) {
        Ok(())
    } else {
        Err("此操作仅限 Prism 本地引导页。")
    }
}

#[tauri::command]
fn bootstrap_status(
    window: WebviewWindow,
    state: tauri::State<'_, Desktop>,
) -> Result<BootstrapStatus, &'static str> {
    validate_bootstrap(&window)?;
    let status = *state.status.lock().unwrap();
    let root = gateway::project_root(&state.config, &state.resources);
    Ok(BootstrapStatus {
        status: status.label(),
        busy: matches!(status, Status::Starting),
        can_retry: matches!(status, Status::Failed(_)) && !state.closing.load(Ordering::Acquire),
        source: if matches!(status, Status::External) {
            "外部实例"
        } else {
            root.source
        },
        root: if matches!(status, Status::External) {
            None
        } else {
            root.path.map(|path| path.to_string_lossy().into_owned())
        },
        build: BUILD,
        target: env!("PRISM_BUILD_TARGET"),
    })
}

#[tauri::command]
fn retry_gateway(
    window: WebviewWindow,
    state: tauri::State<'_, Desktop>,
) -> Result<(), &'static str> {
    validate_bootstrap(&window)?;
    let mut status = state.status.lock().unwrap();
    if !matches!(*status, Status::Failed(_)) || state.closing.load(Ordering::Acquire) {
        return Err("网关已在检测、已就绪或正在退出。");
    }
    state
        .actions
        .send(Action::Retry)
        .map_err(|_| "无法重新检测网关。")?;
    *status = Status::Starting;
    Ok(())
}

#[cfg(windows)]
struct ComApartment;
#[cfg(windows)]
impl ComApartment {
    fn enter() -> windows::core::Result<Self> {
        unsafe { CoInitializeEx(None, COINIT_APARTMENTTHREADED).ok()? };
        Ok(Self)
    }
}
#[cfg(windows)]
impl Drop for ComApartment {
    fn drop(&mut self) {
        unsafe { CoUninitialize() };
    }
}

#[cfg(windows)]
fn select_project(owner: isize) -> windows::core::Result<Option<PathBuf>> {
    let _com = ComApartment::enter()?;
    // The OS returns a filesystem-only folder and allocates its path.
    unsafe {
        let dialog: IFileOpenDialog =
            CoCreateInstance(&FileOpenDialog, None, CLSCTX_INPROC_SERVER)?;
        let flags =
            dialog.GetOptions()? | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST;
        dialog.SetOptions(flags)?;
        if let Err(error) = dialog.Show(Some(HWND(owner as *mut _))) {
            if error.code().0 as u32 == 0x800704C7 {
                return Ok(None);
            }
            return Err(error);
        }
        let path = dialog.GetResult()?.GetDisplayName(SIGDN_FILESYSPATH)?;
        let directory = PathBuf::from(OsString::from_wide(path.as_wide()));
        CoTaskMemFree(Some(path.0.cast()));
        Ok(Some(directory))
    }
}

#[tauri::command]
async fn pick_prism_root(window: WebviewWindow) -> Result<bool, &'static str> {
    validate_bootstrap(&window)?;
    #[cfg(windows)]
    let selected = {
        let owner = window.hwnd().map_err(|_| "无法获取目录选择器窗口。")?.0 as isize;
        tauri::async_runtime::spawn_blocking(move || select_project(owner))
            .await
            .map_err(|_| "无法打开目录选择器。")?
            .map_err(|_| "目录选择器未能完成。")?
    };
    #[cfg(target_os = "macos")]
    let selected = on_main(&window, select_project).await?;
    #[cfg(not(any(windows, target_os = "macos")))]
    let selected: Option<PathBuf> = None;
    validate_bootstrap(&window)?;
    let Some(path) = selected else {
        return Ok(false);
    };
    if !gateway::usable_root(&path) {
        return Err("请选择包含网关、项目 Python 虚拟环境和已构建前端的 Prism 目录。");
    }
    gateway::save_root(&window.state::<Desktop>().config, path)
        .map_err(|_| "无法保存桌面目录配置。")?;
    Ok(true)
}

#[cfg(windows)]
fn show_folder(path: &Path) -> windows::core::Result<()> {
    let _com = ComApartment::enter()?;
    let name = path
        .as_os_str()
        .encode_wide()
        .chain([0])
        .collect::<Vec<_>>();
    let mut item = std::ptr::null_mut();
    // Passing a shell item opens the checked directory without a command line.
    unsafe {
        SHParseDisplayName(PCWSTR(name.as_ptr()), None::<&IBindCtx>, &mut item, 0, None)?;
        let result = SHOpenFolderAndSelectItems(item, None, 0);
        CoTaskMemFree(Some(item.cast()));
        result
    }
}

#[cfg(target_os = "macos")]
extern "C" {
    fn prism_choose_directory() -> *mut libc::c_char;
    fn prism_show_directory(path: *const libc::c_char) -> libc::c_int;
}

#[cfg(target_os = "macos")]
async fn on_main<T: Send + 'static>(
    window: &WebviewWindow,
    operation: impl FnOnce() -> T + Send + 'static,
) -> Result<T, &'static str> {
    let (tx, rx) = mpsc::sync_channel(1);
    window
        .run_on_main_thread(move || {
            let _ = tx.send(operation());
        })
        .map_err(|_| "无法打开本机窗口。")?;
    tauri::async_runtime::spawn_blocking(move || rx.recv())
        .await
        .map_err(|_| "本机窗口操作中断。")?
        .map_err(|_| "本机窗口操作中断。")
}

#[cfg(target_os = "macos")]
fn select_project() -> Option<PathBuf> {
    use std::{ffi::CStr, os::unix::ffi::OsStrExt};
    let raw = unsafe { prism_choose_directory() };
    if raw.is_null() {
        return None;
    }
    let bytes = unsafe { CStr::from_ptr(raw) };
    let path = PathBuf::from(std::ffi::OsStr::from_bytes(bytes.to_bytes()));
    unsafe {
        libc::free(raw.cast());
    }
    Some(path)
}

#[cfg(target_os = "macos")]
fn show_folder(path: &Path) -> Result<(), ()> {
    use std::{ffi::CString, os::unix::ffi::OsStrExt};
    let path = CString::new(path.as_os_str().as_bytes()).map_err(|_| ())?;
    if unsafe { prism_show_directory(path.as_ptr()) } != 0 {
        Ok(())
    } else {
        Err(())
    }
}

#[cfg(not(any(windows, target_os = "macos")))]
fn show_folder(_path: &Path) -> Result<(), ()> {
    Err(())
}

#[tauri::command]
async fn open_logs_dir(window: WebviewWindow) -> Result<(), String> {
    validate_bootstrap(&window)?;
    let state = window.state::<Desktop>();
    let choice = gateway::project_root(&state.config, &state.resources);
    let data = choice
        .data_dir(&state.config)
        .ok_or("请先配置有效的 Prism 程序与数据目录。")?;
    let open = move || {
        gateway::with_logs_dir(&data, show_folder)
            .ok_or_else(|| {
                format!(
                    "日志目录尚不存在或不是安全的本机目录：{}",
                    data.join("logs").display()
                )
            })?
            .map_err(|_| "无法打开日志目录。".into())
    };
    #[cfg(target_os = "macos")]
    return on_main(&window, open).await.map_err(str::to_owned)?;
    #[cfg(not(target_os = "macos"))]
    tauri::async_runtime::spawn_blocking(open)
        .await
        .map_err(|_| "无法打开日志目录。")?
}

#[tauri::command]
async fn desktop_update_status(
    window: WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<updates::Updates>>,
) -> Result<updates::Status, &'static str> {
    validate_console(&window)?;
    let service = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || service.status())
        .await
        .map_err(|_| "更新检查不可用")?
        .map_err(|_| "无法访问更新设置")
}

#[tauri::command]
async fn desktop_check_update(
    window: WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<updates::Updates>>,
) -> Result<updates::Status, &'static str> {
    validate_console(&window)?;
    let service = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || service.check(true))
        .await
        .map_err(|_| "更新检查不可用")?
        .map_err(|_| "无法访问更新设置")
}

#[tauri::command]
async fn desktop_set_auto_update(
    window: WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<updates::Updates>>,
    enabled: bool,
) -> Result<updates::Status, &'static str> {
    validate_console(&window)?;
    let service = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || service.enable(enabled))
        .await
        .map_err(|_| "更新检查不可用")?
        .map_err(|_| "无法访问更新设置")
}

#[tauri::command]
fn desktop_open_release(window: WebviewWindow) -> Result<(), &'static str> {
    validate_console(&window)?;
    updates::open_release().map_err(|_| "无法打开发布页")
}

#[tauri::command]
fn desktop_status(
    window: WebviewWindow,
    state: tauri::State<'_, Desktop>,
) -> Result<String, &'static str> {
    validate_console(&window)?;
    Ok(format!(
        "{} · {BUILD}",
        state.status.lock().unwrap().label()
    ))
}

fn validate_console(window: &WebviewWindow) -> Result<(), &'static str> {
    if window.label() == "main" && window.url().is_ok_and(|url| console_route(&url)) {
        Ok(())
    } else {
        Err("Window control is available only in the local Prism console.")
    }
}

#[tauri::command]
fn desktop_contrast(window: WebviewWindow, high: bool) -> Result<(), &'static str> {
    validate_console(&window)?;
    let effects = if high {
        None
    } else {
        Some({
            #[cfg(windows)]
            let effects = EffectsBuilder::new()
                .effect(Effect::Mica)
                .effect(Effect::Acrylic);
            #[cfg(target_os = "macos")]
            let effects = EffectsBuilder::new()
                .effect(Effect::UnderWindowBackground)
                .effect(Effect::Sidebar);
            #[cfg(not(any(windows, target_os = "macos")))]
            let effects = EffectsBuilder::new();
            effects.build()
        })
    };
    window
        .set_effects(effects)
        .map_err(|_| "Window material is unavailable.")
}

fn request_exit(app: &AppHandle) {
    let state = app.state::<Desktop>();
    if !state.closing.swap(true, Ordering::AcqRel) && state.actions.send(Action::Quit).is_err() {
        state.can_exit.store(true, Ordering::Release);
        app.exit(0);
    }
}

struct Tray {
    _icon: TrayIcon<tauri::Wry>,
    gateway: MenuItem<tauri::Wry>,
    watchdog: MenuItem<tauri::Wry>,
    restart: MenuItem<tauri::Wry>,
}

fn tray(app: &AppHandle) -> tauri::Result<Tray> {
    let item = |id, title, enabled| MenuItem::with_id(app, id, title, enabled, None::<&str>);
    let toggle = item("toggle", "显示／隐藏主窗", true)?;
    let chat = item("chat", "AI 对话", true)?;
    let dashboard = item("dashboard", "用量看板", true)?;
    let studio = item("studio", "Colab 算力", true)?;
    let gateway = item("gateway", Status::Starting.label(), false)?;
    let build = item("build", BUILD, false)?;
    let watchdog = item("watchdog", "Colab 看门狗 · 点击查询", true)?;
    let restart = item("restart", "重启托管网关", false)?;
    let exit = item("exit", "退出 Prism", true)?;
    let line = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(
        app,
        &[
            &toggle, &chat, &dashboard, &studio, &line, &gateway, &build, &watchdog, &restart,
            &exit,
        ],
    )?;
    let tray = TrayIconBuilder::with_id("prism")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .tooltip(format!("Prism {BUILD}"))
        .on_menu_event(|app, event| match event.id().as_ref() {
            "toggle" => toggle_window(app),
            "chat" => show_route(app, Some("/chat")),
            "dashboard" => show_route(app, Some(HOME)),
            "studio" => show_route(app, Some("/studio")),
            "watchdog" => {
                let _ = app.state::<Desktop>().actions.send(Action::Watchdog);
            }
            "restart" => {
                let _ = app.state::<Desktop>().actions.send(Action::Restart);
            }
            "exit" => request_exit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if matches!(
                event,
                TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                }
            ) {
                show_route(tray.app_handle(), None);
            }
        });
    #[cfg(not(target_os = "macos"))]
    let tray = tray.icon(
        app.default_window_icon()
            .expect("bundled Prism icon")
            .clone(),
    );
    #[cfg(target_os = "macos")]
    let tray = tray
        .icon(tauri::image::Image::from_bytes(include_bytes!(
            "../icons/tray-macos.png"
        ))?)
        .icon_as_template(true);
    Ok(Tray {
        _icon: tray.build(app)?,
        gateway,
        watchdog,
        restart,
    })
}

#[cfg(target_os = "macos")]
fn install_macos_menu(app: &AppHandle) -> tauri::Result<()> {
    use tauri::menu::Submenu;
    let quit = MenuItem::with_id(app, "mac-quit", "退出 Prism", true, Some("CmdOrCtrl+Q"))?;
    let hide = MenuItem::with_id(app, "mac-close", "关闭窗口", true, Some("CmdOrCtrl+W"))?;
    let prism = Submenu::with_items(app, "Prism", true, &[&quit])?;
    let edit = Submenu::with_items(
        app,
        "编辑",
        true,
        &[
            &PredefinedMenuItem::undo(app, None)?,
            &PredefinedMenuItem::redo(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::cut(app, None)?,
            &PredefinedMenuItem::copy(app, None)?,
            &PredefinedMenuItem::paste(app, None)?,
            &PredefinedMenuItem::select_all(app, None)?,
        ],
    )?;
    let window = Submenu::with_items(app, "窗口", true, &[&hide])?;
    app.set_menu(Menu::with_items(app, &[&prism, &edit, &window])?)?;
    app.on_menu_event(|app, event| match event.id().as_ref() {
        "mac-quit" => request_exit(app),
        "mac-close" => {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.hide();
            }
        }
        _ => {}
    });
    Ok(())
}

fn toggle_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        if window.is_visible().unwrap_or(false) && !window.is_minimized().unwrap_or(false) {
            let _ = window.hide();
        } else {
            show_route(app, None);
        }
    }
}

fn update_status(app: &AppHandle, tray: &Tray, status: Status) {
    let state = app.state::<Desktop>();
    *state.status.lock().unwrap() = status;
    let _ = tray.gateway.set_text(status.label());
    let _ = tray.restart.set_enabled(matches!(status, Status::Managed));
    if state.closing.load(Ordering::Acquire) {
        return;
    }
    if let Some(window) = app.get_webview_window("main") {
        if status.ready() {
            let route = *state.route.lock().unwrap();
            let _ = window.navigate(console_url(route));
            show(&window);
        } else if matches!(status, Status::Failed(_)) {
            if !window.url().is_ok_and(|url| bootstrap_url(&url)) {
                let _ = window.navigate(bootstrap_address());
            }
            show(&window);
        }
    }
}

fn start_gateway(
    app: &AppHandle,
    tray: &Tray,
    client: &reqwest::blocking::Client,
) -> Option<Gateway> {
    let state = app.state::<Desktop>();
    match gateway::start(client, &state.closing, &state.config, &state.resources) {
        Ok(instance) => {
            let status = if instance.is_managed() {
                Status::Managed
            } else {
                Status::External
            };
            update_status(app, tray, status);
            Some(instance)
        }
        Err(error) => {
            update_status(app, tray, Status::Failed(error));
            None
        }
    }
}

fn manage_gateway(app: AppHandle, tray: Tray, actions: Receiver<Action>) {
    fn make_client(app: &AppHandle, tray: &Tray) -> Option<reqwest::blocking::Client> {
        match gateway::client() {
            Ok(client) => Some(client),
            Err(_) => {
                update_status(app, tray, Status::Failed("无法初始化本机网关探测。"));
                None
            }
        }
    }
    let mut client = make_client(&app, &tray);
    let mut gateway = client
        .as_ref()
        .and_then(|client| start_gateway(&app, &tray, client));
    while let Ok(action) = actions.recv() {
        match action {
            Action::Quit => break,
            Action::Retry => {
                if !app.state::<Desktop>().closing.load(Ordering::Acquire) && gateway.is_none() {
                    update_status(&app, &tray, Status::Starting);
                    if client.is_none() {
                        client = make_client(&app, &tray);
                    }
                    gateway = client
                        .as_ref()
                        .and_then(|client| start_gateway(&app, &tray, client));
                }
            }
            Action::Watchdog => {
                if let Some(client) = &client {
                    let _ = tray.watchdog.set_text(gateway::watchdog(client));
                }
            }
            Action::Restart => {
                if !app.state::<Desktop>().closing.load(Ordering::Acquire)
                    && gateway.as_ref().is_some_and(Gateway::is_managed)
                {
                    update_status(&app, &tray, Status::Starting);
                    if let Some(window) = app.get_webview_window("main") {
                        let _ = window.hide();
                        // Reloading the fixed local bootstrap detaches the SPA from the old gateway.
                        let _ = window.navigate(bootstrap_address());
                    }
                    gateway.take().expect("managed gateway").stop();
                    gateway = client
                        .as_ref()
                        .and_then(|client| start_gateway(&app, &tray, client));
                }
            }
        }
    }
    if let Some(instance) = gateway {
        instance.stop();
    }
    app.state::<Desktop>()
        .can_exit
        .store(true, Ordering::Release);
    app.exit(0);
}

pub fn run() {
    let builder = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            show_route(app, None)
        }))
        .plugin(
            tauri_plugin_window_state::Builder::new()
                .with_state_flags(StateFlags::SIZE | StateFlags::POSITION | StateFlags::MAXIMIZED)
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            desktop_update_status,
            desktop_check_update,
            desktop_set_auto_update,
            desktop_open_release,
            desktop_status,
            desktop_contrast,
            bootstrap_status,
            retry_gateway,
            pick_prism_root,
            open_logs_dir
        ])
        .setup(|app| {
            let (sender, actions) = mpsc::channel();
            let app_data = app.path().app_data_dir()?;
            let config = gateway::normalize_local_path(&app_data)
                .unwrap_or(app_data)
                .join("desktop-config.json");
            if let Ok(dir) = app.path().app_config_dir() {
                let updates =
                    std::sync::Arc::new(updates::Updates::new(dir.join("update-settings.json")));
                app.manage(updates.clone());
                // Advisory checks must never prevent the gateway from starting.
                let _ = thread::Builder::new()
                    .name("release-check".into())
                    .spawn(move || loop {
                        let _ = updates.check(false);
                        thread::sleep(std::time::Duration::from_secs(3600));
                    });
            }
            let resource_dir = app.path().resource_dir()?;
            let resources = gateway::normalize_local_path(&resource_dir).unwrap_or(resource_dir);
            app.manage(Desktop {
                status: Mutex::new(Status::Starting),
                config,
                resources,
                route: Mutex::new(HOME),
                closing: AtomicBool::new(false),
                can_exit: AtomicBool::new(false),
                actions: sender,
            });
            let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::App(BOOTSTRAP.into()))
                .title("Prism")
                .transparent(true);
            #[cfg(windows)]
            let window = window.decorations(false);
            #[cfg(target_os = "macos")]
            let window = window
                .decorations(true)
                .title_bar_style(tauri::TitleBarStyle::Overlay)
                .hidden_title(true);
            let _window = window
                .inner_size(1280.0, 840.0)
                .min_inner_size(960.0, 600.0)
                .visible(true)
                .on_navigation(|url| bootstrap_url(url) || console_route(url))
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .build()?;
            #[cfg(target_os = "macos")]
            install_macos_menu(app.handle())?;
            let tray = tray(app.handle())?;
            let app = app.handle().clone();
            thread::Builder::new()
                .name("prism-desktop-gateway".into())
                .spawn(move || {
                    manage_gateway(app, tray, actions);
                })?;
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        });
    builder
        .build(tauri::generate_context!())
        .expect("failed to initialize Prism desktop")
        .run(|app, event| {
            #[cfg(target_os = "macos")]
            if let RunEvent::Reopen { .. } = &event {
                show_route(app, None);
            }
            if let RunEvent::ExitRequested { api, .. } = event {
                if let Some(state) = app.try_state::<Desktop>() {
                    if !state.can_exit.load(Ordering::Acquire) {
                        api.prevent_exit();
                        request_exit(app);
                    }
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recovery_permissions_are_exclusive_to_the_packaged_origin() {
        let load = |source: &str| serde_json::from_str::<serde_json::Value>(source).unwrap();
        let console = load(include_str!("../capabilities/prism-console.json"));
        let startup = load(include_str!("../capabilities/prism-bootstrap.json"));
        assert_eq!(console["local"], false);
        assert_eq!(startup["local"], true);
        assert!(startup.get("remote").is_none());
        for permission in [
            "allow-desktop-update-status",
            "allow-desktop-set-auto-update",
            "allow-desktop-check-update",
            "allow-desktop-open-release",
        ] {
            assert!(console["permissions"]
                .as_array()
                .unwrap()
                .iter()
                .any(|p| p == permission));
            assert!(!startup["permissions"]
                .as_array()
                .unwrap()
                .iter()
                .any(|p| p == permission));
        }
        for permission in [
            "allow-bootstrap-status",
            "allow-retry-gateway",
            "allow-pick-prism-root",
            "allow-open-logs-dir",
        ] {
            assert!(startup["permissions"]
                .as_array()
                .unwrap()
                .iter()
                .any(|item| item == permission));
            assert!(!console["permissions"]
                .as_array()
                .unwrap()
                .iter()
                .any(|item| item == permission));
        }
        for url in [
            console_url("/dashboard"),
            Url::parse("https://tauri.localhost/index.html").unwrap(),
        ] {
            assert!(!bootstrap_url(&url));
        }
        let config = load(include_str!("../tauri.conf.json"));
        assert!(!config["app"]["security"]["csp"]
            .as_str()
            .unwrap()
            .contains("unsafe-inline"));
    }

    #[test]
    fn navigation_allows_only_fixed_console_origin_and_pages() {
        assert!(console_route(&console_url("/chat")));
        assert!(console_route(&console_url("/model-settings?tab=pricing")));
        for url in [
            "http://localhost:4000/chat",
            "http://127.0.0.1:4001/chat",
            "https://127.0.0.1:4000/chat",
            "http://127.0.0.1:4000/v1/models",
            "http://family.invalid/chat",
            "http://u@127.0.0.1:4000/chat",
        ] {
            assert!(!console_route(&Url::parse(url).unwrap()));
        }
        assert!(bootstrap_url(&bootstrap_address()));
        assert!(!bootstrap_url(
            &Url::parse("http://tauri.localhost:4000/index.html").unwrap()
        ));
    }
}
