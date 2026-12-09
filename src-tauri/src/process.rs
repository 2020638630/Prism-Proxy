use std::{
    env,
    ffi::{OsStr, OsString},
    io, mem,
    os::windows::{
        ffi::OsStrExt,
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
    },
    path::Path,
    ptr, thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use windows_sys::Win32::{
    Foundation::{
        GetLastError, ERROR_ALREADY_EXISTS, ERROR_INSUFFICIENT_BUFFER, HANDLE, WAIT_TIMEOUT,
    },
    NetworkManagement::IpHelper::{
        GetExtendedTcpTable, MIB_TCPTABLE_OWNER_PID, TCP_TABLE_OWNER_PID_LISTENER,
    },
    Networking::WinSock::AF_INET,
    System::{
        JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, IsProcessInJob,
            JobObjectBasicAccountingInformation, JobObjectExtendedLimitInformation,
            QueryInformationJobObject, SetInformationJobObject, TerminateJobObject,
            JOBOBJECT_BASIC_ACCOUNTING_INFORMATION, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        },
        Threading::{
            CreateEventW, CreateProcessW, OpenProcess, ResumeThread, SetEvent, TerminateProcess,
            WaitForSingleObject, CREATE_NO_WINDOW, CREATE_SUSPENDED, CREATE_UNICODE_ENVIRONMENT,
            PROCESS_INFORMATION, PROCESS_QUERY_LIMITED_INFORMATION, STARTUPINFOW,
        },
    },
};

// Read the project's Python dotenv configuration once, then keep the managed
// instance on the one listener approved for this desktop shell.
const PYTHON: &str = r#"
import ctypes
import os
import runpy
import signal
import sys
import threading
from ctypes import wintypes
import dotenv
# Isolation removes the current directory from sys.path. Add only the fixed, checked program directory.
program = os.environ['PRISM_APP_DIR']
data = os.environ['PRISM_DATA_DIR']
bundled = sys.argv[2] == 'bundled'
path_overrides = ('ENV_FILE', 'PROVIDERS_FILE', 'PRICES_FILE', 'USAGE_DIR', 'SIG_CACHE_FILE')
sys.path.insert(0, program)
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
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
kernel.OpenEventW.restype = wintypes.HANDLE
kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
kernel.WaitForSingleObject.restype = wintypes.DWORD
kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
stop = kernel.OpenEventW(0x00100000, False, sys.argv[1])
if not stop:
    raise ctypes.WinError(ctypes.get_last_error())
def wait_for_stop():
    result = kernel.WaitForSingleObject(stop, 0xffffffff)
    kernel.CloseHandle(stop)
    if result == 0:
        signal.raise_signal(signal.SIGINT)
threading.Thread(target=wait_for_stop, daemon=True).start()
try:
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

fn wide(s: impl AsRef<OsStr>) -> Vec<u16> {
    s.as_ref().encode_wide().chain([0]).collect()
}

fn child_environment(entries: impl Iterator<Item = (OsString, OsString)>) -> Vec<u16> {
    let mut retained = Vec::new();
    for (name, value) in entries {
        let folded = name.to_string_lossy().to_uppercase();
        if matches!(
            folded.as_str(),
            "PYTHONPATH"
                | "PYTHONHOME"
                | "PYTHONUSERBASE"
                | "PYTHONSTARTUP"
                | "VIRTUAL_ENV"
                | "CONDA_PREFIX"
                | "CONDA_DEFAULT_ENV"
                | "CONDA_SHLVL"
                | "PIP_PREFIX"
                | "__PYVENV_LAUNCHER__"
        ) || folded.starts_with("CONDA_PREFIX_")
        {
            continue;
        }
        retained.push((folded, name, value));
    }
    retained.sort_by(|left, right| left.0.cmp(&right.0));
    let mut block = Vec::new();
    for (_, name, value) in retained {
        block.extend(name.encode_wide());
        block.push(u16::from(b'='));
        block.extend(value.encode_wide());
        block.push(0);
    }
    if block.is_empty() {
        block.push(0);
    }
    block.push(0);
    block
}

fn owned(handle: HANDLE) -> io::Result<OwnedHandle> {
    if handle.is_null() {
        Err(io::Error::last_os_error())
    } else {
        // These APIs transfer ownership of a non-null Windows handle.
        Ok(unsafe { OwnedHandle::from_raw_handle(handle) })
    }
}

pub(crate) struct GatewayProcess {
    job: OwnedHandle,
    process: OwnedHandle,
    stop: OwnedHandle,
}

impl GatewayProcess {
    pub(crate) fn spawn(
        python: &Path,
        root: &Path,
        data: &Path,
        bundled: bool,
    ) -> io::Result<Self> {
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_nanos();
        let stop_name = format!(r"Local\Prism.Stop.{}.{stamp}", std::process::id());
        let mut command = OsString::from("\"");
        command.push(python.as_os_str());
        let mode = if bundled { "bundled" } else { "project" };
        command.push(format!(
            "\" -I -B -u -c \"{PYTHON}\" \"{stop_name}\" {mode}"
        ));
        let mut command = wide(command);
        let python = wide(python);
        let cwd = wide(root);
        let event_name = wide(stop_name);
        let overrides = [("PRISM_APP_DIR", root), ("PRISM_DATA_DIR", data)];
        let environment = child_environment(
            env::vars_os()
                .filter(|(key, _)| {
                    !overrides
                        .iter()
                        .any(|(name, _)| key.eq_ignore_ascii_case(name))
                        && !(bundled
                            && [
                                "ENV_FILE",
                                "PROVIDERS_FILE",
                                "PRICES_FILE",
                                "USAGE_DIR",
                                "SIG_CACHE_FILE",
                            ]
                            .iter()
                            .any(|name| key.eq_ignore_ascii_case(name)))
                })
                .chain(overrides.map(|(name, path)| (name.into(), path.as_os_str().into()))),
        );

        // Start suspended so the Python venv launcher cannot create children
        // before it belongs to the kill-on-close job.
        unsafe {
            let event = CreateEventW(ptr::null(), 1, 0, event_name.as_ptr());
            let error = GetLastError();
            let stop = owned(event)?;
            if error == ERROR_ALREADY_EXISTS {
                return Err(io::Error::from_raw_os_error(error as i32));
            }
            let job = owned(CreateJobObjectW(ptr::null(), ptr::null()))?;
            let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if SetInformationJobObject(
                job.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                mem::size_of_val(&limits) as u32,
            ) == 0
            {
                return Err(io::Error::last_os_error());
            }
            let info = STARTUPINFOW {
                cb: mem::size_of::<STARTUPINFOW>() as u32,
                ..Default::default()
            };
            let mut child = PROCESS_INFORMATION::default();
            if CreateProcessW(
                python.as_ptr(),
                command.as_mut_ptr(),
                ptr::null(),
                ptr::null(),
                0,
                CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
                environment.as_ptr().cast(),
                cwd.as_ptr(),
                &info,
                &mut child,
            ) == 0
            {
                return Err(io::Error::last_os_error());
            }
            let process = OwnedHandle::from_raw_handle(child.hProcess);
            let launch_thread = OwnedHandle::from_raw_handle(child.hThread);
            if AssignProcessToJobObject(job.as_raw_handle(), process.as_raw_handle()) == 0
                || ResumeThread(launch_thread.as_raw_handle()) == u32::MAX
            {
                let error = io::Error::last_os_error();
                TerminateProcess(process.as_raw_handle(), 1);
                return Err(error);
            }
            Ok(Self { job, process, stop })
        }
    }

    pub(crate) fn running(&self) -> bool {
        unsafe { WaitForSingleObject(self.process.as_raw_handle(), 0) == WAIT_TIMEOUT }
    }

    pub(crate) fn owns(&self, pid: u32) -> io::Result<bool> {
        unsafe {
            let process = owned(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid))?;
            let mut matched = 0;
            if IsProcessInJob(
                process.as_raw_handle(),
                self.job.as_raw_handle(),
                &mut matched,
            ) == 0
            {
                return Err(io::Error::last_os_error());
            }
            Ok(matched != 0)
        }
    }

    pub(crate) fn shutdown(self) {
        unsafe { SetEvent(self.stop.as_raw_handle()) };
        let deadline = Instant::now() + Duration::from_secs(6);
        while self.active_processes().is_ok_and(|count| count != 0) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(50));
        }
        if !self.active_processes().is_ok_and(|count| count == 0) {
            unsafe { TerminateJobObject(self.job.as_raw_handle(), 1) };
            let deadline = Instant::now() + Duration::from_secs(2);
            while self.active_processes().is_ok_and(|count| count != 0) && Instant::now() < deadline
            {
                thread::sleep(Duration::from_millis(50));
            }
        }
    }

    fn active_processes(&self) -> io::Result<u32> {
        let mut info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION::default();
        let result = unsafe {
            QueryInformationJobObject(
                self.job.as_raw_handle(),
                JobObjectBasicAccountingInformation,
                (&mut info as *mut JOBOBJECT_BASIC_ACCOUNTING_INFORMATION).cast(),
                mem::size_of_val(&info) as u32,
                ptr::null_mut(),
            )
        };
        if result == 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(info.ActiveProcesses)
        }
    }
}

pub(crate) fn listener(port: u16) -> io::Result<Option<u32>> {
    let mut bytes = 0;
    let mut buffer: Vec<u32> = Vec::new();
    for _ in 0..4 {
        let data = if buffer.is_empty() {
            ptr::null_mut()
        } else {
            buffer.as_mut_ptr().cast()
        };
        let status = unsafe {
            GetExtendedTcpTable(
                data,
                &mut bytes,
                0,
                AF_INET.into(),
                TCP_TABLE_OWNER_PID_LISTENER,
                0,
            )
        };
        if status == ERROR_INSUFFICIENT_BUFFER {
            if bytes > 4 * 1024 * 1024 {
                break;
            }
            buffer.resize((bytes as usize).div_ceil(4), 0);
            continue;
        }
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        let Some(&count) = buffer.first() else {
            return Ok(None);
        };
        let row_bytes =
            mem::size_of::<windows_sys::Win32::NetworkManagement::IpHelper::MIB_TCPROW_OWNER_PID>();
        let offset = mem::offset_of!(MIB_TCPTABLE_OWNER_PID, table);
        if (count as usize) > (buffer.len() * 4).saturating_sub(offset) / row_bytes {
            break;
        }
        let rows = unsafe {
            std::slice::from_raw_parts(
                buffer.as_ptr().cast::<u8>().add(offset).cast::<windows_sys::Win32::NetworkManagement::IpHelper::MIB_TCPROW_OWNER_PID>(),
                count as usize,
            )
        };
        return Ok(rows.iter().find_map(|row| {
            let address = row.dwLocalAddr.to_ne_bytes();
            (u16::from_be(row.dwLocalPort as u16) == port
                && (address == [127, 0, 0, 1] || address == [0, 0, 0, 0]))
            .then_some(row.dwOwningPid)
        }));
    }
    Err(io::Error::other("TCP listener table was unavailable"))
}

#[cfg(test)]
mod tests {
    #[test]
    fn child_environment_removes_interpreter_overrides_case_insensitively() {
        let fields = [
            ("pythonpath", "ignored"),
            ("PYTHONHOME", "ignored"),
            ("VIRTUAL_ENV", "ignored"),
            ("Conda_prefix_2", "ignored"),
            ("PiP_Prefix", "ignored"),
            ("Prism_Test", "keep"),
            ("SystemRoot", "keep"),
        ];
        let block = super::child_environment(
            fields
                .into_iter()
                .map(|(key, value)| (key.into(), value.into())),
        );
        assert_eq!(
            String::from_utf16(&block).unwrap(),
            "Prism_Test=keep\0SystemRoot=keep\0\0"
        );
    }

    #[test]
    fn identifies_local_listener_process() {
        let socket = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
        assert_eq!(
            super::listener(socket.local_addr().unwrap().port()).unwrap(),
            Some(std::process::id())
        );
    }

    #[test]
    #[ignore = "set PRISM_DESKTOP_TEST_PYTHON to the project venv to exercise a real Windows Job"]
    fn managed_python_exits_gracefully_and_reaps_its_child() {
        use super::*;
        use std::fs;
        let python = std::env::var_os("PRISM_DESKTOP_TEST_PYTHON").expect("test Python path");
        let root = std::env::temp_dir().join(format!("prism-job-test-{}", std::process::id()));
        fs::create_dir(&root).expect("create a private synthetic gateway directory");
        let data = root.join("user-data");
        fs::create_dir(&data).unwrap();
        fs::write(root.join(".env"), "PRISM_TEST_SENTINEL=legacy\n").unwrap();
        fs::write(
            data.join(".env"),
            "PRISM_TEST_SENTINEL=separate\nPROXY_PORT=4100\nUSAGE_DIR=unsafe\n",
        )
        .unwrap();
        fs::write(
            root.join("prism_gateway.py"),
            r#"
from pathlib import Path
import signal
import subprocess
import sys
import time
import os
from dotenv import load_dotenv
assert Path(os.environ['PRISM_APP_DIR']) == Path.cwd()
assert Path(os.environ['PRISM_DATA_DIR']) == Path.cwd() / 'user-data'
load_dotenv(override=True)
assert os.environ.get('PRISM_TEST_SENTINEL') == 'separate'
assert os.environ.get('PROXY_PORT') == '4000'
assert sys.argv[2] == 'bundled' and 'USAGE_DIR' not in os.environ
assert sys.flags.isolated == 1 and sys.dont_write_bytecode
assert not {'PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', 'CONDA_PREFIX', 'PIP_PREFIX'}.intersection(os.environ)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'])
stopping = False
def stop(*args):
    global stopping
    stopping = True
signal.signal(signal.SIGINT, stop)
Path('started').write_text(str(child.pid))
try:
    while not stopping:
        time.sleep(0.05)
finally:
    child.terminate()
    child.wait(timeout=3)
    Path('stopped').write_text('graceful')
"#,
        )
        .unwrap();
        let process = GatewayProcess::spawn(Path::new(&python), &root, &data, true).unwrap();
        let deadline = Instant::now() + Duration::from_secs(8);
        let child_pid: u32 = loop {
            if let Some(pid) = fs::read_to_string(root.join("started"))
                .ok()
                .and_then(|raw| raw.parse().ok())
            {
                break pid;
            }
            assert!(
                Instant::now() < deadline && process.running(),
                "gateway fixture did not start"
            );
            thread::sleep(Duration::from_millis(30));
        };
        assert!(process.owns(child_pid).unwrap());
        let child = unsafe {
            owned(OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | 0x100000,
                0,
                child_pid,
            ))
        }
        .unwrap();
        process.shutdown();
        assert_eq!(
            fs::read_to_string(root.join("stopped")).unwrap(),
            "graceful"
        );
        assert_eq!(unsafe { WaitForSingleObject(child.as_raw_handle(), 0) }, 0);
        fs::remove_dir_all(root).unwrap();
    }
}
