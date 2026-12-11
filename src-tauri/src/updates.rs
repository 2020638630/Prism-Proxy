//! Native, advisory-only release checks. Neither URLs nor credentials come from the webview.
use crate::gateway::{read_config, write_config};
use reqwest::{blocking::Client, redirect::Policy};
use semver::Version;
use serde::{Deserialize, Serialize};
use std::{
    io::{self, Read},
    path::PathBuf,
    sync::Mutex,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const API: &str = "https://api.github.com/repos/2020638630/Prism-Proxy/releases/latest";
const RELEASES: &str = "https://github.com/2020638630/Prism-Proxy/releases";
const DAY: u64 = 24 * 3600;
const CURRENT: &str = env!("PRISM_BUILD_VERSION");

#[derive(Deserialize)]
struct Release {
    tag_name: String,
    draft: bool,
    prerelease: bool,
}

fn newer(tag: &str, current: &str) -> Option<String> {
    let candidate = Version::parse(tag.strip_prefix('v')?).ok()?;
    let installed = Version::parse(current).ok()?;
    (candidate.pre.is_empty() && candidate.cmp_precedence(&installed).is_gt())
        .then(|| candidate.to_string())
}

fn stable_release(response: &[u8]) -> Option<Version> {
    let release: Release = serde_json::from_slice(response).ok()?;
    if release.draft || release.prerelease {
        return None;
    }
    let version = Version::parse(release.tag_name.strip_prefix('v')?).ok()?;
    version.pre.is_empty().then_some(version)
}

fn fetch() -> Option<Vec<u8>> {
    let client = Client::builder()
        .https_only(true)
        .redirect(Policy::none())
        .timeout(Duration::from_secs(5))
        .connect_timeout(Duration::from_secs(3))
        .user_agent(concat!("Prism-Desktop/", env!("PRISM_BUILD_VERSION")))
        .build()
        .ok()?;
    let response = client.get(API).send().ok()?;
    release_body(response.status(), response)
}

fn release_body(status: reqwest::StatusCode, response: impl Read) -> Option<Vec<u8>> {
    if status != reqwest::StatusCode::OK {
        return None;
    }
    let mut body = Vec::new();
    response.take(65537).read_to_end(&mut body).ok()?;
    (body.len() <= 65536).then_some(body)
}

#[derive(Clone, Deserialize, Serialize)]
pub(crate) struct Status {
    automatic: bool,
    last_attempt: Option<u64>,
    available: Option<String>,
}

impl Default for Status {
    fn default() -> Self {
        Self {
            automatic: true,
            last_attempt: None,
            available: None,
        }
    }
}

pub(crate) struct Updates {
    path: PathBuf,
    lock: Mutex<()>,
}

impl Updates {
    pub(crate) fn new(path: PathBuf) -> Self {
        Self {
            path,
            lock: Mutex::new(()),
        }
    }
    fn load(&self) -> io::Result<Status> {
        match read_config(&self.path) {
            Ok(bytes) => {
                let mut settings: Status = serde_json::from_slice(&bytes)?;
                settings.available = settings
                    .available
                    .and_then(|v| newer(&format!("v{v}"), CURRENT));
                Ok(settings)
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(Status::default()),
            Err(e) => Err(e),
        }
    }
    fn save(&self, status: &Status) -> io::Result<()> {
        write_config(&self.path, &serde_json::to_vec(status)?)
    }
    pub(crate) fn status(&self) -> io::Result<Status> {
        self.load()
    }
    pub(crate) fn enable(&self, enabled: bool) -> io::Result<Status> {
        let _guard = self
            .lock
            .lock()
            .map_err(|_| io::Error::other("settings busy"))?;
        let mut settings = self.load()?;
        settings.automatic = enabled;
        self.save(&settings)?;
        Ok(settings)
    }
    pub(crate) fn check(&self, manual: bool) -> io::Result<Status> {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_secs();
        self.check_at(manual, now, fetch)
    }
    fn check_at(
        &self,
        manual: bool,
        now: u64,
        get: impl FnOnce() -> Option<Vec<u8>>,
    ) -> io::Result<Status> {
        let _guard = self
            .lock
            .lock()
            .map_err(|_| io::Error::other("settings busy"))?;
        let mut state = self.load()?;
        if !manual
            && (!state.automatic
                || state
                    .last_attempt
                    .is_some_and(|t| now.saturating_sub(t) < DAY))
        {
            return Ok(state);
        }
        state.last_attempt = Some(now);
        self.save(&state)?;
        if let Some(version) = get().as_deref().and_then(stable_release) {
            let available = newer(&format!("v{version}"), CURRENT);
            if available != state.available {
                state.available = available;
                self.save(&state)?;
            }
        }
        Ok(state)
    }
}

// The published release index is the only browser destination, including after a mocked API response.
fn release_page(url: &str) -> io::Result<&str> {
    if url == RELEASES {
        Ok(RELEASES)
    } else {
        Err(io::ErrorKind::InvalidInput.into())
    }
}
pub(crate) fn open_release() -> io::Result<()> {
    let page = release_page(RELEASES)?;
    #[cfg(windows)]
    {
        let wide: Vec<u16> = page.encode_utf16().chain([0]).collect();
        let result = unsafe {
            windows_sys::Win32::UI::Shell::ShellExecuteW(
                std::ptr::null_mut(),
                std::ptr::null(),
                wide.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                1,
            )
        };
        if result as isize > 32 {
            return Ok(());
        }
    }
    #[cfg(target_os = "macos")]
    if std::process::Command::new("/usr/bin/open")
        .arg(page)
        .status()?
        .success()
    {
        return Ok(());
    }
    Err(io::Error::other("无法打开发布页"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    fn scratch() -> PathBuf {
        let dir = std::env::temp_dir().canonicalize().unwrap().join(format!(
            "prism-update-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        dir
    }
    #[test]
    fn stable_releases_only() {
        assert_eq!(newer("v1.10.0", "1.2.0").as_deref(), Some("1.10.0"));
        for tag in [
            "v1.2.0+build",
            "v1.1.9",
            "v9.0.0-rc.1",
            "v2.0",
            "https://example.org",
        ] {
            assert!(newer(tag, "1.2.0").is_none());
        }
        for (draft, pre) in [(true, false), (false, true)] {
            assert!(stable_release(
                &serde_json::to_vec(
                    &serde_json::json!({"tag_name":"v9.0.0","draft":draft,"prerelease":pre})
                )
                .unwrap()
            )
            .is_none());
        }
        for url in [
            "http://github.com/2020638630/Prism-Proxy/releases",
            "https://github.com.evil.example/",
            "https://github.com/other/releases",
            "file:///tmp/x",
        ] {
            assert!(release_page(url).is_err());
        }
        assert_eq!(release_page(RELEASES).unwrap(), RELEASES);
    }
    #[test]
    fn rejected_or_oversized_responses_are_ignored() {
        use reqwest::StatusCode;
        for status in [
            StatusCode::FOUND,
            StatusCode::FORBIDDEN,
            StatusCode::TOO_MANY_REQUESTS,
        ] {
            assert!(release_body(status, b"ignored".as_slice()).is_none());
        }
        assert!(release_body(StatusCode::OK, io::repeat(0)).is_none());
        assert!(stable_release(b"invalid").is_none());
    }
    #[test]
    fn settings_survive_restart_and_offline_checks() {
        let dir = scratch();
        let path = dir.join("prefs.json");
        let svc = Updates::new(path.clone());
        let found = svc
            .check_at(false, 123, || {
                Some(br#"{"tag_name":"v9.0.0","draft":false,"prerelease":false}"#.to_vec())
            })
            .unwrap();
        assert_eq!(found.available.as_deref(), Some("9.0.0"));
        let svc = Updates::new(path.clone());
        svc.check_at(false, 123 + DAY - 1, || panic!("throttle"))
            .unwrap();
        assert_eq!(
            svc.check_at(false, 123 + DAY, || None)
                .unwrap()
                .last_attempt,
            Some(123 + DAY)
        );
        svc.enable(false).unwrap();
        let svc = Updates::new(path);
        assert!(
            !svc.check_at(false, 3 * DAY, || panic!("disabled"))
                .unwrap()
                .automatic
        );
        assert_eq!(
            svc.check_at(true, 3 * DAY, || None).unwrap().available,
            found.available
        );
        assert_eq!(svc.status().unwrap().last_attempt, Some(3 * DAY));
        let ignored = svc
            .check_at(true, 4 * DAY, || {
                Some(br#"{"tag_name":"v10.0.0","draft":true,"prerelease":false}"#.to_vec())
            })
            .unwrap();
        assert_eq!(ignored.available, found.available);
        let installed =
            serde_json::json!({"tag_name":format!("v{CURRENT}"),"draft":false,"prerelease":false});
        assert!(svc
            .check_at(true, 5 * DAY, || Some(
                serde_json::to_vec(&installed).unwrap()
            ))
            .unwrap()
            .available
            .is_none());
        fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn linked_config_directory_is_refused() {
        let dir = scratch();
        let outside = dir.join("real");
        let alias = dir.join("alias");
        fs::create_dir(&outside).unwrap();
        #[cfg(windows)]
        assert!(std::process::Command::new("cmd")
            .args(["/d", "/c", "mklink", "/J"])
            .arg(&alias)
            .arg(&outside)
            .output()
            .unwrap()
            .status
            .success());
        #[cfg(unix)]
        std::os::unix::fs::symlink(&outside, &alias).unwrap();
        let svc = Updates::new(alias.join("prefs.json"));
        assert!(svc.enable(false).is_err());
        assert!(svc.check_at(false, 42, || panic!("unsafe fetch")).is_err());
        assert!(!outside.join("prefs.json").exists());
        #[cfg(windows)]
        fs::remove_dir(alias).unwrap();
        #[cfg(unix)]
        fs::remove_file(alias).unwrap();
        fs::remove_dir_all(dir).unwrap();
    }
}
