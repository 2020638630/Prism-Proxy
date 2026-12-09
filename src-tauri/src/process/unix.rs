use std::{
    env, io,
    os::unix::process::CommandExt,
    path::Path,
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};

const PYTHON: &str = r#"
import os
import runpy
import sys
program = os.environ["PRISM_APP_DIR"]
data = os.environ["PRISM_DATA_DIR"]
sys.path.insert(0, program)
try:
    import dotenv
    # Isolation removes the current directory from sys.path. Add only the fixed, checked program directory.
    bundled = sys.argv[1] == 'bundled'
    path_overrides = ('ENV_FILE', 'PROVIDERS_FILE', 'PRICES_FILE', 'USAGE_DIR', 'SIG_CACHE_FILE')
    read_env = dotenv.load_dotenv
    def load_desktop_env(*args, **kwargs):
        if not args and not kwargs.get('dotenv_path') and not kwargs.get('stream'):
            selected = os.path.join(data, '.env')
            kwargs['dotenv_path'] = selected if bundled else os.environ.get('ENV_FILE') or (
                selected if os.path.lexists(selected) else os.path.join(program, '.env')
            )
        try:
            return read_env(*args, **kwargs)
        finally:
            if bundled:
                for name in path_overrides:
                    os.environ.pop(name, None)
            os.environ['PRISM_APP_DIR'] = program
            os.environ['PRISM_DATA_DIR'] = data
            os.environ['PROXY_HOST'] = '127.0.0.1'
            os.environ['PROXY_PORT'] = '4000'
    dotenv.load_dotenv = load_desktop_env
    runpy.run_path(os.path.join(program, 'prism_gateway.py'), run_name='__main__')
except Exception:
    try:
        from pathlib import Path
        import traceback
        import local_paths
        with local_paths.pin_directory(Path(data) / 'logs', create=True) as log_dir:
            name = 'desktop-startup-' + str(os.getpid()) + '.log'
            with os.fdopen(log_dir.open_write(name, exclusive=True), 'w', encoding='utf-8') as stream:
                stream.write(traceback.format_exc())
                stream.flush()
    except Exception:
        pass
    raise
"#;

#[cfg(target_os = "macos")]
extern "C" {
    fn prism_child_running(pid: libc::pid_t) -> libc::c_int;
    fn prism_group_has_live_members(pgid: libc::pid_t) -> libc::c_int;
    fn prism_tcp_listener(port: u16) -> libc::c_int;
}

pub(crate) struct GatewayProcess {
    child: Child,
    pgid: libc::pid_t,
    stopped: bool,
}

impl GatewayProcess {
    pub(crate) fn spawn(
        python: &Path,
        root: &Path,
        data: &Path,
        bundled: bool,
    ) -> io::Result<Self> {
        let mut command = Command::new(python);
        command
            .args([
                "-I",
                "-B",
                "-u",
                "-c",
                PYTHON,
                if bundled { "bundled" } else { "project" },
            ])
            .current_dir(root)
            .process_group(0)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .env_clear()
            .envs(env::vars_os().filter(|(name, _)| {
                let name = name.to_string_lossy().to_ascii_uppercase();
                !["PYTHON", "CONDA_", "_CONDA", "DYLD_", "LD_"]
                    .iter()
                    .any(|prefix| name.starts_with(prefix))
                    && !matches!(
                        name.as_str(),
                        "VIRTUAL_ENV" | "PIP_PREFIX" | "__PYVENV_LAUNCHER__"
                    )
                    && !(bundled
                        && matches!(
                            name.as_str(),
                            "ENV_FILE"
                                | "PROVIDERS_FILE"
                                | "PRICES_FILE"
                                | "USAGE_DIR"
                                | "SIG_CACHE_FILE"
                        ))
            }))
            .env("PRISM_APP_DIR", root)
            .env("PRISM_DATA_DIR", data)
            .env("PROXY_HOST", "127.0.0.1")
            .env("PROXY_PORT", "4000");
        let child = command.spawn()?;
        let pgid = child.id() as libc::pid_t;
        Ok(Self {
            child,
            pgid,
            stopped: false,
        })
    }

    pub(crate) fn running(&self) -> bool {
        // Do not reap the leader before signalling the group: its PID reserves the PGID.
        #[cfg(target_os = "macos")]
        {
            unsafe { prism_child_running(self.pgid) == 1 }
        }
        #[cfg(not(target_os = "macos"))]
        {
            let mut info = unsafe { std::mem::zeroed::<libc::siginfo_t>() };
            unsafe {
                libc::waitid(
                    libc::P_PID,
                    self.pgid as libc::id_t,
                    &mut info,
                    libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
                ) == 0
                    && info.si_pid() == 0
            }
        }
    }

    pub(crate) fn owns(&self, pid: u32) -> io::Result<bool> {
        let pid = libc::pid_t::try_from(pid)
            .ok()
            .filter(|pid| *pid > 0)
            .ok_or(io::ErrorKind::InvalidInput)?;
        let group = unsafe { libc::getpgid(pid) };
        if group < 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ESRCH) {
                return Err(error);
            }
        }
        Ok(group == self.pgid)
    }

    fn group_live(&self) -> bool {
        #[cfg(target_os = "macos")]
        {
            unsafe { prism_group_has_live_members(self.pgid) != 0 }
        }
        #[cfg(not(target_os = "macos"))]
        {
            self.running() || unsafe { libc::kill(-self.pgid, 0) == 0 }
        }
    }

    fn stop(&mut self) {
        if self.stopped {
            return;
        }
        unsafe {
            libc::kill(-self.pgid, libc::SIGTERM);
        }
        let deadline = Instant::now() + Duration::from_secs(6);
        while self.group_live() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(30));
        }
        if self.group_live() {
            unsafe {
                libc::kill(-self.pgid, libc::SIGKILL);
            }
            #[cfg(target_os = "macos")]
            {
                let reap_deadline = Instant::now() + Duration::from_secs(1);
                while self.group_live() && Instant::now() < reap_deadline {
                    thread::sleep(Duration::from_millis(20));
                }
            }
        }
        let _ = self.child.wait();
        self.stopped = true;
    }

    pub(crate) fn shutdown(mut self) {
        self.stop();
    }
}

impl Drop for GatewayProcess {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(target_os = "macos")]
pub(crate) fn listener(port: u16) -> io::Result<Option<u32>> {
    match unsafe { prism_tcp_listener(port) } {
        0 => Ok(None),
        pid if pid > 0 => Ok(Some(pid as u32)),
        _ => Err(io::Error::other(
            "TCP listener ownership is unavailable or ambiguous",
        )),
    }
}

#[cfg(not(target_os = "macos"))]
pub(crate) fn listener(_port: u16) -> io::Result<Option<u32>> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "No native listener provider",
    ))
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::*;
    use std::net::TcpListener;

    #[test]
    fn listener_reports_the_native_process() {
        for address in ["127.0.0.1", "0.0.0.0"] {
            let socket = TcpListener::bind((address, 0)).unwrap();
            assert_eq!(
                listener(socket.local_addr().unwrap().port()).unwrap(),
                Some(std::process::id())
            );
        }
    }

    #[test]
    fn process_group_exits_and_reaps_its_child() {
        let script =
            "sleep 30 & child=$!; trap 'wait $child; exit 0' TERM; echo $child; wait $child";
        let mut child = Command::new("/bin/sh")
            .args(["-c", script])
            .process_group(0)
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let pgid = child.id() as libc::pid_t;
        let mut line = String::new();
        std::io::BufRead::read_line(
            &mut std::io::BufReader::new(child.stdout.take().unwrap()),
            &mut line,
        )
        .unwrap();
        let descendant = line.trim().parse::<u32>().unwrap();
        let process = GatewayProcess {
            child,
            pgid,
            stopped: false,
        };
        assert!(process.running() && process.owns(descendant).unwrap());
        process.shutdown();
        assert_eq!(unsafe { libc::kill(descendant as libc::pid_t, 0) }, -1);
        assert_eq!(unsafe { libc::kill(-pgid, 0) }, -1);
    }

    #[test]
    fn stop_kills_a_group_that_ignores_sigterm() {
        use std::io::BufRead;
        let mut child = Command::new("/bin/sh")
            .args(["-c", "trap '' TERM; echo ready; while :; do :; done"])
            .process_group(0)
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let pgid = child.id() as libc::pid_t;
        let mut line = String::new();
        std::io::BufReader::new(child.stdout.take().unwrap())
            .read_line(&mut line)
            .unwrap();
        assert_eq!(line.trim(), "ready");
        let process = GatewayProcess {
            child,
            pgid,
            stopped: false,
        };
        process.shutdown();
        assert_eq!(unsafe { libc::kill(-pgid, 0) }, -1);
    }
}
