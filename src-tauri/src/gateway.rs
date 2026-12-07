use std::{
    env,
    io::Read,
    net::{Ipv4Addr, SocketAddr, TcpStream},
    path::{Component, Path, PathBuf, Prefix},
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

use reqwest::blocking::{Client, Response};
use serde_json::Value;

use crate::process::{listener, GatewayProcess};

pub(crate) const PORT: u16 = 4000;
pub(crate) const ORIGIN: &str = "http://127.0.0.1:4000";
const MAX_RESPONSE: u64 = 256 * 1024;

pub(crate) fn client() -> reqwest::Result<Client> {
    Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(400))
        .timeout(Duration::from_secs(2))
        .build()
}

fn local_get(client: &Client, origin: &str, path: &str) -> reqwest::Result<Response> {
    client
        .get(format!("{origin}{path}"))
        .send()?
        .error_for_status()
}

fn read_body(response: Response) -> Option<Vec<u8>> {
    if !response.status().is_success()
        || response
            .content_length()
            .is_some_and(|size| size > MAX_RESPONSE)
    {
        return None;
    }
    let mut body = Vec::new();
    response
        .take(MAX_RESPONSE + 1)
        .read_to_end(&mut body)
        .ok()?;
    ((body.len() as u64) <= MAX_RESPONSE).then_some(body)
}

fn json_at(client: &Client, origin: &str, path: &str) -> Option<Value> {
    let response = local_get(client, origin, path).ok()?;
    serde_json::from_slice(&read_body(response)?).ok()
}

fn json(client: &Client, path: &str) -> Option<Value> {
    json_at(client, ORIGIN, path)
}

fn prism_health(health: &Value) -> bool {
    health["ok"] == true
        && matches!(health["limit_mode"].as_str(), Some("warn" | "block"))
        && health["uptime"].as_u64().is_some()
}

fn prism_identity(schema: &Value) -> bool {
    schema["info"]["title"] == "Prism"
        && schema["paths"]["/healthz"]["get"].is_object()
        && schema["paths"]["/local/provider-settings"]["get"].is_object()
        && schema["paths"]["/local/colab-watchdog"]["get"].is_object()
}

fn readiness_at(client: &Client, origin: &str) -> Result<(), &'static str> {
    if !json_at(client, origin, "/healthz").is_some_and(|health| prism_health(&health))
        || !json_at(client, origin, "/openapi.json").is_some_and(|schema| prism_identity(&schema))
    {
        return Err("端口 4000 的服务无法确认为 Prism，未接管该进程。");
    }
    // `GET /` returns Prism service JSON; `/dashboard` serves the built SPA entry.
    let console = local_get(client, origin, "/dashboard")
        .ok()
        .and_then(read_body)
        .and_then(|body| String::from_utf8(body).ok())
        .is_some_and(|page| page.contains("id=\"root\"") && page.contains("/assets/"));
    if !console {
        return Err("Prism 网关在线，但控制台资源未就绪。请先构建 frontend。");
    }
    Ok(())
}

fn readiness(client: &Client) -> Result<(), &'static str> {
    readiness_at(client, ORIGIN)
}

fn usable_root(path: &Path) -> bool {
    let local = matches!(path.components().next(), Some(Component::Prefix(prefix)) if matches!(prefix.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_)));
    if !local || !path.is_absolute() || path.components().any(|part| part == Component::ParentDir) {
        return false;
    }
    path.join("prism_gateway.py").is_file()
        && path.join(r".venv\Scripts\python.exe").is_file()
        && path.join("web/dist/index.html").is_file()
}

fn project_root() -> Option<PathBuf> {
    if let Some(value) = env::var_os("PRISM_DESKTOP_ROOT").filter(|value| !value.is_empty()) {
        let path = PathBuf::from(value);
        return usable_root(&path).then_some(path);
    }
    // Cargo and CI can use the executable's checkout. Installed copies can
    // target a checkout explicitly without executing files from arbitrary cwd.
    let exe = env::current_exe().ok()?;
    exe.ancestors()
        .find(|path| usable_root(path))
        .map(Path::to_path_buf)
}

pub(crate) enum Gateway {
    External,
    Managed(GatewayProcess),
}

impl Gateway {
    pub(crate) fn is_managed(&self) -> bool {
        matches!(self, Self::Managed(_))
    }

    pub(crate) fn stop(self) {
        if let Self::Managed(process) = self {
            process.shutdown();
        }
    }
}

pub(crate) fn start(client: &Client, closing: &AtomicBool) -> Result<Gateway, &'static str> {
    let address = SocketAddr::from((Ipv4Addr::LOCALHOST, PORT));
    let listening = listener(PORT).map_err(|_| "无法安全检查本机端口 4000。")?;
    if listening.is_some()
        || TcpStream::connect_timeout(&address, Duration::from_millis(200)).is_ok()
    {
        return readiness(client).map(|()| Gateway::External);
    }
    let root = project_root()
        .ok_or("找不到已构建控制台并安装 Python 依赖的 Prism 目录。请设置 PRISM_DESKTOP_ROOT。")?;
    let process =
        GatewayProcess::spawn(&root).map_err(|_| "无法启动 Prism Python 网关。请检查虚拟环境。")?;
    let deadline = Instant::now() + Duration::from_secs(35);
    let outcome = loop {
        if closing.load(Ordering::Acquire) {
            break Err("正在退出 Prism。");
        }
        if let Ok(Some(pid)) = listener(PORT) {
            if readiness(client).is_ok() && listener(PORT).ok().flatten() == Some(pid) {
                match process.owns(pid) {
                    Ok(true) => return Ok(Gateway::Managed(process)),
                    Ok(false) => break Ok(Gateway::External),
                    Err(_) => break Err("无法确认网关进程归属，已停止本次托管。"),
                }
            }
        }
        if !process.running() {
            break Err("Python 网关提前退出。可查看 Prism 的日志目录。");
        }
        if Instant::now() >= deadline {
            break Err("等待 Python 网关就绪超时。可查看 Prism 的日志目录。");
        }
        thread::sleep(Duration::from_millis(200));
    };
    process.shutdown();
    outcome
}

pub(crate) fn watchdog(client: &Client) -> String {
    let Some(result) = json(client, "/local/colab-watchdog") else {
        return "Colab 看门狗 · 查询失败".to_string();
    };
    match (result["alive"].as_bool(), result["remaining_s"].as_u64()) {
        (Some(true), Some(seconds)) => format!(
            "Colab 看门狗 · 运行中，剩余 {} 分 {} 秒",
            seconds / 60,
            seconds % 60
        ),
        (Some(true), None) => "Colab 看门狗 · 运行中".to_string(),
        (Some(false), _) => "Colab 看门狗 · 未运行".to_string(),
        _ => "Colab 看门狗 · 状态未知".to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;

    #[test]
    fn validates_prism_identity_and_does_not_accept_generic_health() {
        assert!(!prism_health(&json!({"ok": true})));
        assert!(prism_health(
            &json!({"ok": true, "limit_mode": "block", "uptime": 0})
        ));
        assert!(!prism_identity(&json!({"info":{"title":"Prism"}})));
        assert!(prism_identity(&json!({
            "info": {"title": "Prism"},
            "paths": {
                "/healthz": {"get": {}},
                "/local/provider-settings": {"get": {}},
                "/local/colab-watchdog": {"get": {}}
            }
        })));
    }

    #[test]
    fn readiness_probes_dashboard_spa_when_root_returns_service_json() {
        fn serve(dashboard_status: &str, dashboard_body: &str) -> (String, thread::JoinHandle<()>) {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
            let origin = format!("http://{}", listener.local_addr().unwrap());
            let status = dashboard_status.to_string();
            let dash = dashboard_body.to_string();
            let handle = thread::spawn(move || {
                for _ in 0..3 {
                    let (mut stream, _) = listener.accept().unwrap();
                    let mut line = String::new();
                    BufReader::new(&stream).read_line(&mut line).unwrap();
                    let path = line.split_whitespace().nth(1).unwrap_or("");
                    let (code, ctype, body) = match path {
                        "/healthz" => (
                            "200 OK",
                            "application/json",
                            r#"{"ok":true,"limit_mode":"block","uptime":1}"#.to_string(),
                        ),
                        "/openapi.json" => (
                            "200 OK",
                            "application/json",
                            r#"{"info":{"title":"Prism"},"paths":{"/healthz":{"get":{}},"/local/provider-settings":{"get":{}},"/local/colab-watchdog":{"get":{}}}}"#.to_string(),
                        ),
                        "/dashboard" => (status.as_str(), "text/html", dash.clone()),
                        "/" => (
                            "200 OK",
                            "application/json",
                            r#"{"service":"prism"}"#.to_string(),
                        ),
                        _ => ("404 Not Found", "text/plain", String::new()),
                    };
                    let reply = format!(
                        "HTTP/1.1 {code}\r\nContent-Type: {ctype}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    stream.write_all(reply.as_bytes()).unwrap();
                }
            });
            (origin, handle)
        }

        let http = client().unwrap();
        let (ok_origin, ok_server) = serve(
            "200 OK",
            "<!doctype html><div id=\"root\"></div><script src=\"/assets/app.js\"></script>",
        );
        assert_eq!(readiness_at(&http, &ok_origin), Ok(()));
        ok_server.join().unwrap();

        let (missing_origin, missing_server) =
            serve("503 Service Unavailable", "<p>build frontend first</p>");
        assert!(readiness_at(&http, &missing_origin).is_err());
        missing_server.join().unwrap();
    }
}
