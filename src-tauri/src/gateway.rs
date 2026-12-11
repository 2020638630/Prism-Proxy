use std::{
    env, fs,
    io::{self, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpStream},
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

use dom_query::Document;
use reqwest::{
    blocking::{Client, Response},
    StatusCode,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
#[cfg(unix)]
use std::{
    ffi::CString,
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::{ffi::OsStrExt, fs::PermissionsExt},
    },
};
#[cfg(windows)]
use std::{
    os::windows::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt},
    },
    path::{Component, Prefix},
};
#[cfg(windows)]
use windows_sys::Win32::Storage::FileSystem::{
    MoveFileExW, FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS,
    FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_READ, FILE_SHARE_WRITE, MOVEFILE_REPLACE_EXISTING,
    MOVEFILE_WRITE_THROUGH,
};

use crate::process::{listener, GatewayProcess};

pub(crate) const PORT: u16 = 4000;
pub(crate) const ORIGIN: &str = "http://127.0.0.1:4000";
const MAX_RESPONSE: u64 = 256 * 1024;
const MAX_ASSET: u64 = 8 * 1024 * 1024;
const MAX_ASSETS: usize = 16;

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

fn entry_assets(page: &str) -> Option<Vec<String>> {
    let document = Document::from(page);
    if document.select("#root").is_empty() || !document.select("base[href]").is_empty() {
        return None;
    }
    let mut assets = Vec::new();
    let mut has_script = false;
    for element in document.select("script[src], link[href]").iter() {
        let (attribute, suffix) = if element.is("script") {
            ("src", ".js")
        } else {
            let rel = element.attr("rel").unwrap_or_default();
            if rel
                .split_ascii_whitespace()
                .any(|part| part.eq_ignore_ascii_case("stylesheet"))
            {
                ("href", ".css")
            } else if rel.eq_ignore_ascii_case("modulepreload") {
                ("href", ".js")
            } else {
                continue;
            }
        };
        let Some(path) = element.attr(attribute) else {
            continue;
        };
        let Some(rest) = path.strip_prefix("/assets/") else {
            continue;
        };
        if path.len() > 512
            || !rest
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b"/-._".contains(&byte))
            || rest.split('/').any(|part| matches!(part, "" | "." | ".."))
            || !rest.ends_with(suffix)
        {
            return None;
        }
        has_script |= attribute == "src";
        if !assets.iter().any(|asset| asset == path.as_ref()) {
            assets.push(path.to_string());
            if assets.len() > MAX_ASSETS {
                return None;
            }
        }
    }
    has_script.then_some(assets)
}

fn asset_ready(client: &Client, origin: &str, path: &str) -> bool {
    let Ok(response) = local_get(client, origin, path) else {
        return false;
    };
    if response.status() != StatusCode::OK
        || response
            .content_length()
            .is_some_and(|size| size == 0 || size > MAX_ASSET)
    {
        return false;
    }
    io::copy(&mut response.take(MAX_ASSET + 1), &mut io::sink())
        .is_ok_and(|size| (1..=MAX_ASSET).contains(&size))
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
        .and_then(|page| entry_assets(&page))
        .is_some_and(|paths| paths.iter().all(|path| asset_ready(client, origin, path)));
    if !console {
        return Err("Prism 网关在线，但控制台资源未就绪。请先构建 frontend。");
    }
    Ok(())
}

fn readiness(client: &Client) -> Result<(), &'static str> {
    readiness_at(client, ORIGIN)
}

#[cfg(windows)]
pub(crate) fn normalize_local_path(path: &Path) -> Option<PathBuf> {
    if !path.is_absolute() {
        return None;
    }
    let mut components = path.components();
    let Some(Component::Prefix(prefix)) = components.next() else {
        return None;
    };
    let drive = match prefix.kind() {
        Prefix::Disk(drive) | Prefix::VerbatimDisk(drive) => drive,
        _ => return None,
    };
    let mut normalized = PathBuf::from(format!("{}:\\", char::from(drive).to_ascii_uppercase()));
    let mut saw_root = false;
    for component in components {
        match component {
            Component::RootDir if !saw_root => saw_root = true,
            Component::Normal(part) if saw_root => {
                if part == "."
                    || part == ".."
                    || part.encode_wide().any(|unit| {
                        unit == u16::from(b'/') || unit == u16::from(b'\\') || unit == 0
                    })
                {
                    return None;
                }
                normalized.push(part);
            }
            _ => return None,
        }
    }
    saw_root.then_some(normalized)
}

fn local_path(path: &Path) -> bool {
    normalize_local_path(path).is_some()
}

#[cfg(windows)]
fn reparse(metadata: &fs::Metadata) -> bool {
    metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
}

#[cfg(windows)]
fn plain_path(path: &Path, directory: bool) -> bool {
    local_path(path)
        && path.ancestors().enumerate().all(|(index, component)| {
            fs::symlink_metadata(component).is_ok_and(|meta| {
                !reparse(&meta)
                    && if index != 0 || directory {
                        meta.is_dir()
                    } else {
                        meta.is_file()
                    }
            })
        })
}

#[cfg(windows)]
fn pin_directory(path: &Path) -> io::Result<Vec<fs::File>> {
    pin_windows(path, false)
}

#[cfg(windows)]
fn pin_windows(path: &Path, create: bool) -> io::Result<Vec<fs::File>> {
    if !local_path(path) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let mut ancestors: Vec<_> = path.ancestors().collect();
    ancestors.reverse();
    ancestors
        .into_iter()
        .map(|directory| {
            let open = || {
                fs::OpenOptions::new()
                    .access_mode(0)
                    .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
                    .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
                    .open(directory)
            };
            let handle = match open() {
                Err(e) if create && e.kind() == io::ErrorKind::NotFound => {
                    // Parent handles remain open while creating and validating each child.
                    match fs::create_dir(directory) {
                        Ok(()) => {}
                        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
                        Err(e) => return Err(e),
                    }
                    open()?
                }
                result => result?,
            };
            let info = handle.metadata()?;
            if !info.is_dir() || reparse(&info) {
                return Err(io::Error::other(
                    "directory redirects outside its checked name",
                ));
            }
            Ok(handle)
        })
        .collect()
}

#[cfg(windows)]
const PROJECT_PYTHON: &[&str] = &[r".venv\Scripts\python.exe"];
#[cfg(unix)]
const PROJECT_PYTHON: &[&str] = &[".venv/bin/python3", ".venv/bin/python3.12"];
#[cfg(windows)]
const BUNDLE_PYTHON: &str = "runtime/python.exe";
#[cfg(unix)]
const BUNDLE_PYTHON: &str = "runtime/bin/python3.12";
#[cfg(windows)]
const BUNDLE_SUPPORT: &[&str] = &["runtime/python312.dll", "runtime/Lib/os.py"];
#[cfg(unix)]
const BUNDLE_SUPPORT: &[&str] = &["runtime/lib/python3.12/os.py"];

fn project_python(root: &Path) -> Option<PathBuf> {
    PROJECT_PYTHON
        .iter()
        .map(|name| root.join(name))
        .find(|path| plain_executable(path))
}

pub(crate) fn usable_root(path: &Path) -> bool {
    let Some(path) = normalize_local_path(path) else {
        return false;
    };
    project_python(&path).is_some()
        && ["prism_gateway.py", "web/dist/index.html"]
            .iter()
            .all(|entry| plain_path(&path.join(entry), false))
}

#[derive(Serialize, Deserialize)]
struct DesktopConfig {
    project_root: PathBuf,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ProgramMode {
    Project,
    SavedProject,
    Bundled,
}

pub(crate) struct RootChoice {
    pub(crate) path: Option<PathBuf>,
    pub(crate) source: &'static str,
    mode: ProgramMode,
}

impl RootChoice {
    pub(crate) fn data_dir(&self, config: &Path) -> Option<PathBuf> {
        let root = self.path.as_deref().and_then(normalize_local_path)?;
        let config = normalize_local_path(config)?;
        if self.mode == ProgramMode::Bundled {
            let data = config.parent()?;
            let resources = root.parent()?;
            let overlaps = data.ancestors().any(|path| {
                // Default macOS filesystems are case insensitive too.
                path.as_os_str().eq_ignore_ascii_case(resources.as_os_str())
            });
            return (!overlaps).then(|| data.to_path_buf());
        }
        let data =
            if let Some(value) = env::var_os("PRISM_DATA_DIR").filter(|value| !value.is_empty()) {
                PathBuf::from(value)
            } else if self.mode == ProgramMode::SavedProject {
                config.parent()?.to_path_buf()
            } else {
                root
            };
        normalize_local_path(&data)
    }

    fn python(&self) -> Option<PathBuf> {
        let root = self.path.as_ref()?;
        if self.mode == ProgramMode::Bundled {
            Some(root.parent()?.join(BUNDLE_PYTHON))
        } else {
            project_python(root)
        }
    }
}

fn usable_bundle(resources: &Path) -> bool {
    let Some(resources) = normalize_local_path(resources) else {
        return false;
    };
    plain_executable(&resources.join(BUNDLE_PYTHON))
        && [
            "app/prism_gateway.py",
            "app/providers.json",
            "app/prices.json",
            "app/web/dist/index.html",
        ]
        .iter()
        .chain(BUNDLE_SUPPORT)
        .all(|item| plain_path(&resources.join(item), false))
}

pub(crate) fn project_root(config: &Path, resources: &Path) -> RootChoice {
    discover_root(
        config,
        resources,
        env::var_os("PRISM_DESKTOP_ROOT")
            .filter(|value| !value.is_empty())
            .map(PathBuf::from),
        env::current_exe().ok().as_deref(),
    )
}

fn saved_root(config: &Path) -> Option<PathBuf> {
    let saved: DesktopConfig = serde_json::from_slice(&read_config(config).ok()?).ok()?;
    normalize_local_path(&saved.project_root)
}

pub(crate) fn read_config(path: &Path) -> io::Result<Vec<u8>> {
    let path = normalize_local_path(path).ok_or(io::ErrorKind::InvalidInput)?;
    let parent = pin_directory(path.parent().ok_or(io::ErrorKind::InvalidInput)?)?;
    #[cfg(windows)]
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(&path)?;
    #[cfg(unix)]
    let file = open_at(
        parent.last().unwrap(),
        &unix_name(path.file_name().ok_or(io::ErrorKind::InvalidInput)?)?,
        libc::O_RDONLY | libc::O_NONBLOCK,
    )?;
    let metadata = file.metadata()?;
    #[cfg(windows)]
    if reparse(&metadata) {
        return Err(io::Error::other("unsafe config path"));
    }
    if !metadata.is_file() {
        return Err(io::Error::other("not a config file"));
    }
    let mut bytes = Vec::new();
    file.take(32769).read_to_end(&mut bytes)?;
    drop(parent);
    if bytes.len() > 32768 {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(bytes)
}

pub(crate) fn save_root(config: &Path, root: PathBuf) -> io::Result<()> {
    let root = normalize_local_path(&root).ok_or(io::ErrorKind::InvalidInput)?;
    if !usable_root(&root) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    write_config(
        config,
        &serde_json::to_vec(&DesktopConfig { project_root: root })?,
    )
}

fn discover_root(
    config: &Path,
    resources: &Path,
    explicit: Option<PathBuf>,
    development_exe: Option<&Path>,
) -> RootChoice {
    if let Some(path) = explicit {
        let normalized = normalize_local_path(&path).filter(|candidate| usable_root(candidate));
        return RootChoice {
            source: if normalized.is_some() {
                "环境变量 PRISM_DESKTOP_ROOT"
            } else {
                "环境变量 PRISM_DESKTOP_ROOT 无效"
            },
            path: normalized,
            mode: ProgramMode::Project,
        };
    }
    if let Some(config) = normalize_local_path(config) {
        if let Some(path) = saved_root(&config).filter(|path| usable_root(path)) {
            return RootChoice {
                path: Some(path),
                source: "桌面已保存目录",
                mode: ProgramMode::SavedProject,
            };
        }
    }
    if let Some(resources) = normalize_local_path(resources) {
        if usable_bundle(&resources) {
            return RootChoice {
                path: Some(resources.join("app")),
                source: "内置独立运行时",
                mode: ProgramMode::Bundled,
            };
        }
    }
    // Preserve source-tree development builds without an assembled bundle.
    let path = development_exe
        .and_then(normalize_local_path)
        .and_then(|exe| {
            exe.ancestors()
                .find(|path| usable_root(path))
                .map(Path::to_path_buf)
        });
    let source = if path.is_some() {
        "程序位置自动检测"
    } else {
        "未找到完整内置运行时或开发目录"
    };
    RootChoice {
        path,
        source,
        mode: ProgramMode::Project,
    }
}

#[cfg(windows)]
pub(crate) fn write_config(config: &Path, content: &[u8]) -> io::Result<()> {
    let config = normalize_local_path(config).ok_or(io::ErrorKind::InvalidInput)?;
    let directory = config.parent().ok_or(io::ErrorKind::InvalidInput)?;
    let _directory = pin_windows(directory, true)?;
    if fs::symlink_metadata(&config).is_ok_and(|meta| reparse(&meta) || !meta.is_file()) {
        return Err(io::Error::other("unsafe desktop config path"));
    }
    if content.len() > 32768 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "desktop config too large",
        ));
    }
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(io::Error::other)?
        .as_nanos();
    let temporary = config.with_extension(format!("{}-{nonce}.tmp", std::process::id()));
    let mut file = fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&temporary)?;
    let written = file.write_all(content).and_then(|()| file.sync_all());
    drop(file);
    let result = written.and_then(|()| {
        let wide = |path: &Path| {
            path.as_os_str()
                .encode_wide()
                .chain([0])
                .collect::<Vec<_>>()
        };
        let source = wide(&temporary);
        let destination = wide(&config);
        // The two names are local and in the same checked data directory.
        if unsafe {
            MoveFileExW(
                source.as_ptr(),
                destination.as_ptr(),
                MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
            )
        } == 0
        {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    });
    if result.is_err() {
        let _ = fs::remove_file(&temporary);
    }
    result
}

#[cfg(unix)]
pub(crate) fn normalize_local_path(path: &Path) -> Option<PathBuf> {
    let raw = path.as_os_str().as_bytes();
    (raw.starts_with(b"/")
        && !raw.starts_with(b"//")
        && !raw.contains(&0)
        && !raw
            .split(|byte| *byte == b'/')
            .any(|part| part == b"." || part == b".."))
    .then(|| path.to_path_buf())
}

#[cfg(unix)]
fn open_at(parent: &fs::File, name: &CString, flags: libc::c_int) -> io::Result<fs::File> {
    let fd = unsafe {
        libc::openat(
            parent.as_raw_fd(),
            name.as_ptr(),
            flags | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0o600,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { fs::File::from_raw_fd(fd) })
}

#[cfg(unix)]
fn unix_name(name: &std::ffi::OsStr) -> io::Result<CString> {
    CString::new(name.as_bytes()).map_err(|_| io::ErrorKind::InvalidInput.into())
}

#[cfg(unix)]
fn pin_unix(path: &Path, create: bool) -> io::Result<Vec<fs::File>> {
    if !local_path(path) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    use std::os::unix::fs::OpenOptionsExt;
    let root = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open("/")?;
    let mut chain = vec![root];
    for part in path.iter().skip(1) {
        let name = unix_name(part)?;
        let parent = chain.last().unwrap();
        let flags = libc::O_RDONLY | libc::O_DIRECTORY;
        let next = match open_at(parent, &name, flags) {
            Err(error) if create && error.kind() == io::ErrorKind::NotFound => {
                if unsafe { libc::mkdirat(parent.as_raw_fd(), name.as_ptr(), 0o700) } != 0 {
                    let error = io::Error::last_os_error();
                    if error.kind() != io::ErrorKind::AlreadyExists {
                        return Err(error);
                    }
                }
                open_at(parent, &name, flags)?
            }
            result => result?,
        };
        chain.push(next);
    }
    Ok(chain)
}

#[cfg(unix)]
fn pin_directory(path: &Path) -> io::Result<Vec<fs::File>> {
    pin_unix(path, false)
}

#[cfg(windows)]
fn plain_executable(path: &Path) -> bool {
    plain_path(path, false)
}

#[cfg(unix)]
fn plain_executable(path: &Path) -> bool {
    plain_file_metadata(path).is_some_and(|metadata| metadata.permissions().mode() & 0o111 != 0)
}

#[cfg(unix)]
fn plain_path(path: &Path, directory: bool) -> bool {
    if directory {
        pin_directory(path).is_ok()
    } else {
        plain_file_metadata(path).is_some()
    }
}

#[cfg(unix)]
fn plain_file_metadata(path: &Path) -> Option<fs::Metadata> {
    normalize_local_path(path)?;
    let parent = pin_directory(path.parent()?).ok()?;
    let name = unix_name(path.file_name()?).ok()?;
    let file = open_at(parent.last()?, &name, libc::O_RDONLY | libc::O_NONBLOCK).ok()?;
    let metadata = file.metadata().ok()?;
    metadata.is_file().then_some(metadata)
}

#[cfg(unix)]
pub(crate) fn write_config(config: &Path, content: &[u8]) -> io::Result<()> {
    if !local_path(config) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let chain = pin_unix(config.parent().ok_or(io::ErrorKind::InvalidInput)?, true)?;
    let directory = chain.last().unwrap();
    let name = unix_name(config.file_name().ok_or(io::ErrorKind::InvalidInput)?)?;
    match open_at(directory, &name, libc::O_RDONLY | libc::O_NONBLOCK) {
        Ok(file) if file.metadata()?.is_file() => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        _ => return Err(io::Error::other("unsafe desktop config path")),
    }
    if content.len() > 32768 {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(io::Error::other)?
        .as_nanos();
    let pending = CString::new(format!(
        ".desktop-config-{}-{nonce}.tmp",
        std::process::id()
    ))
    .unwrap();
    let mut file = open_at(
        directory,
        &pending,
        libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL,
    )?;
    let fd = directory.as_raw_fd();
    let result = file
        .write_all(content)
        .and_then(|()| file.sync_all())
        .and_then(|()| {
            // Use the held directory descriptor even if the configured pathname is renamed.
            if unsafe { libc::renameat(fd, pending.as_ptr(), fd, name.as_ptr()) } == 0 {
                Ok(())
            } else {
                Err(io::Error::last_os_error())
            }
        });
    if result.is_err() {
        unsafe {
            libc::unlinkat(fd, pending.as_ptr(), 0);
        }
    }
    result
}

pub(crate) fn with_logs_dir<T>(data: &Path, open: impl FnOnce(&Path) -> T) -> Option<T> {
    let data = normalize_local_path(data)?;
    let path = data.join("logs");
    let _pinned = pin_directory(&path).ok()?;
    Some(open(&path))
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

pub(crate) fn start(
    client: &Client,
    closing: &AtomicBool,
    config: &Path,
    resources: &Path,
) -> Result<Gateway, &'static str> {
    let address = SocketAddr::from((Ipv4Addr::LOCALHOST, PORT));
    let listening = listener(PORT).map_err(|_| "无法安全检查本机端口 4000。")?;
    if let Some(pid) = listening {
        readiness(client)?;
        return if listener(PORT).ok().flatten() == Some(pid) {
            Ok(Gateway::External)
        } else {
            Err("端口 4000 的归属已变化，请重新检测。")
        };
    }
    if TcpStream::connect_timeout(&address, Duration::from_millis(200)).is_ok() {
        return Err("无法确认端口 4000 的监听进程，请重新检测。");
    }
    let choice = project_root(config, resources);
    let root = choice
        .path
        .as_ref()
        .ok_or("无法定位完整的内置运行时或可用开发目录。")?;
    let data = choice
        .data_dir(config)
        .ok_or("PRISM_DATA_DIR 必须是本机绝对路径。")?;
    let _pinned = pin_directory(root).map_err(|_| "无法固定托管网关的程序目录。")?;
    let python = choice.python().ok_or("找不到 Prism Python。")?;
    let _runtime = pin_directory(python.parent().ok_or("找不到 Prism Python。")?)
        .map_err(|_| "无法固定 Prism Python 目录。")?;
    if !plain_path(&python, false) || !plain_path(&root.join("prism_gateway.py"), false) {
        return Err("Prism Python 或网关入口不是安全的本机文件。");
    }
    let process = GatewayProcess::spawn(&python, root, &data, choice.mode == ProgramMode::Bundled)
        .map_err(|_| "无法启动 Prism Python 网关。")?;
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

    fn executable_fixture(path: &Path) {
        fs::write(path, b"test").unwrap();
        #[cfg(unix)]
        fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
    }

    #[test]
    fn saves_only_usable_roots_and_opens_only_their_logs_folder() {
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let directory = normalize_local_path(&env::temp_dir().canonicalize().unwrap())
            .unwrap()
            .join(format!("prism-desktop-config-{stamp}"));
        let first = directory.join("first");
        let second = directory.join("second");
        let config = directory.join("app-data").join("desktop-config.json");
        for path in [&first, &second] {
            fs::create_dir_all(path.join(PROJECT_PYTHON[0]).parent().unwrap()).unwrap();
            fs::create_dir_all(path.join("web/dist")).unwrap();
            executable_fixture(&path.join(PROJECT_PYTHON[0]));
            fs::write(path.join("web/dist/index.html"), "").unwrap();
            fs::write(path.join("prism_gateway.py"), "").unwrap();
        }
        save_root(&config, first.clone()).unwrap();
        assert_eq!(saved_root(&config).unwrap(), first);
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            assert_eq!(
                fs::metadata(&config).unwrap().permissions().mode() & 0o777,
                0o600
            );
            symlink(&first, directory.join("alias")).unwrap();
            assert!(!usable_root(&directory.join("alias")));
            assert!(save_root(&config, directory.join("alias")).is_err());
            assert!(normalize_local_path(Path::new("/tmp/./prism")).is_none());
            assert!(normalize_local_path(Path::new("/tmp/../prism")).is_none());
        }
        save_root(&config, second.clone()).unwrap();
        assert!(save_root(&config, directory.clone()).is_err());
        assert_eq!(saved_root(&config).unwrap(), second);
        assert!(with_logs_dir(&second, |_| panic!("missing directory")).is_none());
        fs::create_dir(second.join("logs")).unwrap();
        let selected = with_logs_dir(&second, Path::to_path_buf).unwrap();
        assert_eq!(selected, second.join("logs"));
        fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn discovery_prefers_explicit_then_saved_then_complete_bundle() {
        let directory = normalize_local_path(&env::temp_dir().canonicalize().unwrap())
            .unwrap()
            .join(format!("prism-discovery-{}", std::process::id()));
        let resources = directory.join("resources");
        let config = directory.join("app-data").join("desktop-config.json");
        let dev = directory.join("project");
        let files = [
            "app/prism_gateway.py",
            "app/providers.json",
            "app/prices.json",
            "app/web/dist/index.html",
            BUNDLE_PYTHON,
        ];
        for relative in files.into_iter().chain(BUNDLE_SUPPORT.iter().copied()) {
            let file = resources.join(relative);
            fs::create_dir_all(file.parent().unwrap()).unwrap();
            fs::write(file, b"test").unwrap();
        }
        for relative in ["prism_gateway.py", PROJECT_PYTHON[0], "web/dist/index.html"] {
            let file = dev.join(relative);
            fs::create_dir_all(file.parent().unwrap()).unwrap();
            fs::write(file, b"test").unwrap();
        }

        executable_fixture(&resources.join(BUNDLE_PYTHON));
        executable_fixture(&dev.join(PROJECT_PYTHON[0]));
        #[cfg(unix)]
        std::os::unix::fs::symlink("python3.12", resources.join("runtime/bin/python3")).unwrap();
        let bundled = discover_root(&config, &resources, None, Some(&dev.join("prism.exe")));
        assert_eq!(bundled.mode, ProgramMode::Bundled);
        assert_eq!(bundled.python(), Some(resources.join(BUNDLE_PYTHON)));
        assert_eq!(
            bundled.data_dir(&config),
            config.parent().map(Path::to_path_buf)
        );
        assert!(bundled
            .data_dir(&resources.join("data/desktop-config.json"))
            .is_none());

        #[cfg(windows)]
        {
            let verbatim_resources = fs::canonicalize(&resources).unwrap();
            let verbatim_config = PathBuf::from(format!(r"\\?\{}", config.display()));
            let bundled_verbatim = discover_root(&verbatim_config, &verbatim_resources, None, None);
            assert_eq!(bundled_verbatim.mode, ProgramMode::Bundled);
            assert_eq!(bundled_verbatim.path, Some(resources.join("app")));
            assert_eq!(
                bundled_verbatim.python(),
                Some(resources.join("runtime").join("python.exe"))
            );
            assert_eq!(
                bundled_verbatim.data_dir(&verbatim_config),
                config.parent().map(Path::to_path_buf)
            );
            assert!(bundled_verbatim
                .data_dir(&verbatim_resources.join("data").join("desktop-config.json"))
                .is_none());
        }
        save_root(&config, dev.clone()).unwrap();
        assert_eq!(
            discover_root(&config, &resources, None, None).mode,
            ProgramMode::SavedProject
        );
        assert_eq!(
            discover_root(&config, &resources, Some(dev.clone()), None).mode,
            ProgramMode::Project
        );
        assert!(
            discover_root(&config, &resources, Some(directory.join("missing")), None)
                .path
                .is_none()
        );
        fs::remove_file(resources.join(BUNDLE_PYTHON)).unwrap();
        assert!(!usable_bundle(&resources));
        fs::remove_dir_all(directory).unwrap();
    }

    #[cfg(windows)]
    #[test]
    fn normalizes_verbatim_disk_and_rejects_unsafe_prefixes() {
        assert_eq!(
            normalize_local_path(Path::new(r"\\?\E:\cnooc\prism")),
            Some(PathBuf::from(r"E:\cnooc\prism"))
        );
        assert_eq!(
            normalize_local_path(Path::new(r"\\?\e:\")),
            Some(PathBuf::from(r"E:\"))
        );
        assert_eq!(
            normalize_local_path(Path::new(r"D:\Prism\app")),
            Some(PathBuf::from(r"D:\Prism\app"))
        );
        for unsafe_path in [
            r"\\?\E:\a\..\b",
            r"E:\a\..\b",
            r"\\?\E:\a\.\b",
            r"\\?\UNC\server\share\prism",
            r"\\server\share\prism",
            r"\\.\C:\prism",
            r"\\?\Volume{00000000-0000-0000-0000-000000000000}\prism",
            r"E:relative",
        ] {
            assert_eq!(
                normalize_local_path(Path::new(unsafe_path)),
                None,
                "{unsafe_path}"
            );
        }
    }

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
        fn serve(
            dashboard_status: &str,
            dashboard_body: &str,
            assets: &[(&str, &str, &str)],
        ) -> (String, thread::JoinHandle<()>) {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
            let origin = format!("http://{}", listener.local_addr().unwrap());
            let status = dashboard_status.to_string();
            let dash = dashboard_body.to_string();
            let assets: Vec<_> = assets
                .iter()
                .map(|(path, status, body)| {
                    (path.to_string(), status.to_string(), body.to_string())
                })
                .collect();
            let handle = thread::spawn(move || {
                for _ in 0..(3 + assets.len()) {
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
                        _ => {
                            let asset = assets.iter().find(|(asset, _, _)| asset == path)
                                .expect("only declared test assets may be probed");
                            (asset.1.as_str(), "application/octet-stream", asset.2.clone())
                        }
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
        let html = r#"<!doctype html><div id='root'></div><script src='/assets/app.js'></script><link rel='stylesheet' href='/assets/app.css'>"#;
        let (ok_origin, ok_server) = serve(
            "200 OK",
            html,
            &[
                ("/assets/app.js", "200 OK", "export {};"),
                ("/assets/app.css", "200 OK", "body {}"),
            ],
        );
        assert_eq!(readiness_at(&http, &ok_origin), Ok(()));
        ok_server.join().unwrap();

        let (missing_origin, missing_server) = serve(
            "503 Service Unavailable",
            "<p>build frontend first</p>",
            &[],
        );
        assert!(readiness_at(&http, &missing_origin).is_err());
        missing_server.join().unwrap();

        for (code, content) in [
            ("404 Not Found", ""),
            ("200 OK", ""),
            ("206 Partial Content", "partial"),
        ] {
            let (origin, server) = serve(
                "200 OK",
                html,
                &[
                    ("/assets/app.js", "200 OK", "export {};"),
                    ("/assets/app.css", code, content),
                ],
            );
            assert!(readiness_at(&http, &origin).is_err());
            server.join().unwrap();
        }
        let (origin, server) = serve("200 OK", html, &[("/assets/app.js", "404 Not Found", "")]);
        assert!(readiness_at(&http, &origin).is_err());
        server.join().unwrap();

        for path in [
            "/assets/../app.js",
            "/assets/%2e%2e/app.js",
            "/assets//app.js",
            "/assets/app.js?next=1",
            "https://example.invalid/assets/app.js",
        ] {
            let page = format!("<div id='root'></div><script src='{path}'></script>");
            assert!(entry_assets(&page).is_none(), "{path}");
        }
        assert!(entry_assets("<base href='https://example.invalid/'><div id='root'></div><script src='/assets/app.js'></script>").is_none());
    }
}
