use std::{
    env,
    path::{Path, PathBuf},
    process::Command,
};

fn git(args: &[&str]) -> Option<String> {
    let output = Command::new("git")
        .env("GIT_OPTIONAL_LOCKS", "0")
        .args(args)
        .output()
        .ok()?;
    output
        .status
        .success()
        .then(|| String::from_utf8_lossy(&output.stdout).trim().into())
}

fn configure_resources() {
    let bundle = Path::new("runtime-bundle");
    println!("cargo:rerun-if-changed=runtime-bundle/manifest.json");
    let python = match env::var("CARGO_CFG_TARGET_OS").as_deref() {
        Ok("macos") => "runtime/bin/python3.12",
        _ => "runtime/python.exe",
    };
    let assembled = [
        "manifest.json",
        python,
        "app/prism_gateway.py",
        "app/web/dist/index.html",
    ]
    .iter()
    .all(|entry| bundle.join(entry).is_file());
    if assembled {
        return;
    }
    assert_ne!(
        env::var("PROFILE").as_deref(), Ok("release"),
        "Assemble the standalone resources with python tools/bundle_runtime.py before building a release."
    );
    // Source-tree checks must run without downloading or staging a runtime.
    let mut config = env::var("TAURI_CONFIG")
        .map(|value| serde_json::from_str::<serde_json::Value>(&value).expect("valid TAURI_CONFIG"))
        .unwrap_or_else(|_| serde_json::json!({}));
    config["bundle"]["resources"] = serde_json::Value::Null;
    env::set_var("TAURI_CONFIG", config.to_string());
}

fn main() {
    configure_resources();
    if env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        let shim = PathBuf::from(env::var_os("OUT_DIR").expect("OUT_DIR")).join("prism_proc.c");
        std::fs::write(&shim, MAC_PROC).expect("write native process shim");
        cc::Build::new().file(shim).compile("prism_proc");
        let appkit = PathBuf::from(env::var_os("OUT_DIR").expect("OUT_DIR")).join("prism_appkit.m");
        std::fs::write(&appkit, MAC_APPKIT).expect("write native AppKit shim");
        cc::Build::new().file(appkit).compile("prism_appkit");
        println!("cargo:rustc-link-lib=framework=AppKit");
    }
    let sha = git(&["rev-parse", "--short=12", "HEAD"])
        .filter(|sha| sha.len() == 12 && sha.bytes().all(|byte| byte.is_ascii_hexdigit()))
        .and_then(|sha| {
            git(&["status", "--porcelain", "--untracked-files=normal"]).map(|status| {
                if status.is_empty() {
                    sha.clone()
                } else {
                    format!("{sha}-dirty")
                }
            })
        })
        .unwrap_or_else(|| "unknown".into());

    for state in ["HEAD", "index", "logs/HEAD"] {
        if let Some(path) = git(&["rev-parse", "--git-path", state]) {
            println!("cargo:rerun-if-changed={path}");
        }
    }
    if let Some(reference) = git(&["symbolic-ref", "-q", "HEAD"]) {
        if let Some(path) = git(&["rev-parse", "--git-path", &reference]) {
            println!("cargo:rerun-if-changed={path}");
        }
    }
    if let (Some(root), Some(files)) = (
        git(&["rev-parse", "--show-toplevel"]),
        git(&[
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            ":/",
        ]),
    ) {
        for file in files.split('\0').filter(|file| !file.is_empty()) {
            println!(
                "cargo:rerun-if-changed={}",
                PathBuf::from(&root).join(file).display()
            );
        }
    }
    println!(
        "cargo:rustc-env=PRISM_BUILD_VERSION={}",
        env!("CARGO_PKG_VERSION")
    );
    println!("cargo:rustc-env=PRISM_GIT_SHA={sha}");
    println!(
        "cargo:rustc-env=PRISM_BUILD_TARGET={}",
        env::var("TARGET").expect("Cargo target")
    );

    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "desktop_update_status",
            "desktop_check_update",
            "desktop_set_auto_update",
            "desktop_open_release",
            "desktop_status",
            "desktop_contrast",
            "bootstrap_status",
            "retry_gateway",
            "pick_prism_root",
            "open_logs_dir",
        ]),
    ))
    .expect("failed to build Prism desktop metadata");
}

// Compile against the target SDK rather than hard-coding the socket ABI layout.
const MAC_PROC: &str = r#"
#include <errno.h>
#include <libproc.h>
#include <netinet/in.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/proc.h>
#include <sys/proc_info.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef SZOMB
#define SZOMB 5 /* Darwin proc_bsdinfo zombie status */
#endif

int prism_child_running(pid_t pid) {
    siginfo_t result = {0};
    if (waitid(P_PID, (id_t)pid, &result, WEXITED | WNOHANG | WNOWAIT) < 0)
        return -1;
    return result.si_pid == 0;
}

int prism_group_has_live_members(pid_t pgid) {
    int bytes = proc_listpids(PROC_PGRP_ONLY, (uint32_t)pgid, NULL, 0);
    if (bytes < 0) return -1;
    if (bytes == 0) return 0;
    int capacity = bytes + 256 * (int)sizeof(pid_t);
    pid_t *pids = calloc(1, (size_t)capacity);
    if (!pids) return -1;
    bytes = proc_listpids(PROC_PGRP_ONLY, (uint32_t)pgid, pids, capacity);
    int result = bytes < 0 || bytes >= capacity ? -1 : 0;
    for (int i = 0; result == 0 && i < bytes / (int)sizeof(pid_t); ++i) {
        struct proc_bsdinfo info = {0};
        if (pids[i] <= 0) continue;
        if (proc_pidinfo(pids[i], PROC_PIDTBSDINFO, 0, &info, sizeof(info)) == sizeof(info))
            result = info.pbi_status != SZOMB;
        else if (getpgid(pids[i]) == pgid)
            result = 1;
    }
    free(pids);
    return result;
}

int prism_tcp_listener(uint16_t port) {
    int count = proc_listallpids(NULL, 0);
    if (count <= 0) return -1;
    int capacity = (count + 256) * (int)sizeof(pid_t);
    pid_t *pids = calloc(1, (size_t)capacity);
    if (!pids) return -1;
    count = proc_listallpids(pids, capacity);
    int owner = count <= 0 || count >= capacity / (int)sizeof(pid_t) ? -1 : 0;
    for (int i = 0; owner >= 0 && i < count; ++i) {
        if (pids[i] <= 0) continue;
        int bytes = proc_pidinfo(pids[i], PROC_PIDLISTFDS, 0, NULL, 0);
        if (bytes <= 0) continue;
        int size = bytes + 32 * (int)sizeof(struct proc_fdinfo);
        struct proc_fdinfo *fds = malloc((size_t)size);
        if (!fds) { owner = -1; break; }
        bytes = proc_pidinfo(pids[i], PROC_PIDLISTFDS, 0, fds, size);
        if (bytes >= size) owner = -1;
        for (int j = 0; owner >= 0 && j < bytes / (int)sizeof(*fds); ++j) {
            if (fds[j].proc_fdtype != PROX_FDTYPE_SOCKET) continue;
            struct socket_fdinfo info = {0};
            if (proc_pidfdinfo(pids[i], fds[j].proc_fd, PROC_PIDFDSOCKETINFO, &info, sizeof(info)) != sizeof(info)) continue;
            if (info.psi.soi_kind != SOCKINFO_TCP || info.psi.soi_family != AF_INET) continue;
            struct tcp_sockinfo *tcp = &info.psi.soi_proto.pri_tcp;
            uint32_t addr = ntohl(tcp->tcpsi_ini.insi_laddr.ina_46.i46a_addr4.s_addr);
            if (tcp->tcpsi_state == TSI_S_LISTEN && ntohs((uint16_t)tcp->tcpsi_ini.insi_lport) == port &&
                (addr == INADDR_LOOPBACK || addr == INADDR_ANY)) {
                owner = owner == 0 || owner == pids[i] ? pids[i] : -1;
                break;
            }
        }
        free(fds);
    }
    free(pids);
    return owner;
}
"#;

const MAC_APPKIT: &str = r#"
#import <AppKit/AppKit.h>
#include <stdlib.h>
#include <string.h>

char *prism_choose_directory(void) {
    @autoreleasepool {
        NSOpenPanel *panel = [NSOpenPanel openPanel];
        panel.canChooseDirectories = YES;
        panel.canChooseFiles = NO;
        panel.allowsMultipleSelection = NO;
        panel.resolvesAliases = NO;
        if ([panel runModal] != NSModalResponseOK || !panel.URL.isFileURL)
            return NULL;
        const char *path = panel.URL.fileSystemRepresentation;
        return path ? strdup(path) : NULL;
    }
}

int prism_show_directory(const char *path) {
    @autoreleasepool {
        NSURL *url = [NSURL fileURLWithFileSystemRepresentation:path isDirectory:YES relativeToURL:nil];
        return url && [[NSWorkspace sharedWorkspace] openURL:url];
    }
}
"#;
