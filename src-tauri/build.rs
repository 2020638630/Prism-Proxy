use std::{env, path::PathBuf, process::Command};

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

fn main() {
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
