mod gateway;
mod process;

use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, Sender},
        Mutex,
    },
    thread,
};

use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent},
    webview::{NewWindowResponse, PageLoadEvent},
    window::{Effect, EffectsBuilder},
    AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
    WindowEvent,
};
use tauri_plugin_window_state::StateFlags;

use gateway::{Gateway, ORIGIN};

const BOOTSTRAP: &str = "index.html";
const HOME: &str = "/dashboard";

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
    Restart,
    Watchdog,
    Quit,
}

struct Desktop {
    status: Mutex<Status>,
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
        ("tauri", Some("localhost")) | ("http" | "https", Some("tauri.localhost"))
    ) && url.port().is_none()
        && matches!(url.path(), "/" | "/index.html")
}

fn bootstrap_address() -> Url {
    Url::parse("http://tauri.localhost/index.html").expect("valid bundled bootstrap page")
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
    if matches!(status, Status::Starting) {
        return;
    }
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

fn bootstrap_status(window: &WebviewWindow, status: Status) {
    // In the packaged status page this only writes text, never markup.
    let escaped = serde_json::to_string(status.label()).expect("serializable status");
    let _ = window.eval(format!(
        "(() => {{ const statusNode = document.getElementById('status'); if (statusNode) statusNode.textContent = {escaped}; }})();"
    ));
}

#[tauri::command]
fn desktop_status(
    window: WebviewWindow,
    state: tauri::State<'_, Desktop>,
) -> Result<&'static str, &'static str> {
    validate_console(&window)?;
    Ok(state.status.lock().unwrap().label())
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
        Some(
            EffectsBuilder::new()
                .effect(Effect::Mica)
                .effect(Effect::Acrylic)
                .build(),
        )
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
    let watchdog = item("watchdog", "Colab 看门狗 · 点击查询", true)?;
    let restart = item("restart", "重启托管网关", false)?;
    let exit = item("exit", "退出 Prism", true)?;
    let line = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(
        app,
        &[
            &toggle, &chat, &dashboard, &studio, &line, &gateway, &watchdog, &restart, &exit,
        ],
    )?;
    let tray = TrayIconBuilder::with_id("prism")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .tooltip("Prism")
        .icon(
            app.default_window_icon()
                .expect("bundled Prism icon")
                .clone(),
        )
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
    Ok(Tray {
        _icon: tray.build(app)?,
        gateway,
        watchdog,
        restart,
    })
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
            if window.url().is_ok_and(|url| bootstrap_url(&url)) {
                bootstrap_status(&window, status);
            } else {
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
    match gateway::start(client, &app.state::<Desktop>().closing) {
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
    let client = match gateway::client() {
        Ok(client) => Some(client),
        Err(_) => {
            update_status(&app, &tray, Status::Failed("无法初始化本机网关探测。"));
            None
        }
    };
    let mut gateway = client
        .as_ref()
        .and_then(|client| start_gateway(&app, &tray, client));
    while let Ok(action) = actions.recv() {
        match action {
            Action::Quit => break,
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
        .invoke_handler(tauri::generate_handler![desktop_status, desktop_contrast])
        .setup(|app| {
            let (sender, actions) = mpsc::channel();
            app.manage(Desktop {
                status: Mutex::new(Status::Starting),
                route: Mutex::new(HOME),
                closing: AtomicBool::new(false),
                can_exit: AtomicBool::new(false),
                actions: sender,
            });
            let _window = WebviewWindowBuilder::new(app, "main", WebviewUrl::App(BOOTSTRAP.into()))
                .title("Prism")
                .decorations(false)
                .transparent(true)
                .inner_size(1280.0, 840.0)
                .min_inner_size(960.0, 600.0)
                .visible(false)
                .on_navigation(|url| bootstrap_url(url) || console_route(url))
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .on_page_load(|window, payload| {
                    if payload.event() == PageLoadEvent::Finished && bootstrap_url(payload.url()) {
                        bootstrap_status(
                            &window,
                            *window.state::<Desktop>().status.lock().unwrap(),
                        );
                    }
                })
                .build()?;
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
