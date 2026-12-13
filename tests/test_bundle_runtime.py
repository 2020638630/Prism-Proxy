import hashlib
import io
import os
import re
import subprocess
import sys
import tarfile

import pytest

from tools import bundle_runtime as bundle


@pytest.mark.parametrize(
    "path",
    [
        "/assets/../entry.js",
        "/assets/%2e%2e/entry.js",
        "/assets/entry.js?x=1",
        "//other.invalid/assets/entry.js",
        "/assets\\entry.js",
    ],
)
def test_entry_rejects_nonlocal_or_ambiguous_assets(path):
    with pytest.raises(ValueError):
        bundle.entry_assets(
            '<main id=root></main><script src="/assets/good.js"></script>'
            '<link rel="stylesheet" href="/assets/entry.css">'
            f'<script src="{path}"></script>'
        )


def test_entry_assets_match_the_assembled_application(tmp_path):
    source = tmp_path / "dist"
    assets = source / "assets"
    assets.mkdir(parents=True)
    source.joinpath("index.html").write_text(
        '<main id=root></main><script src="/assets/entry.js"></script>'
        '<link rel="stylesheet" href="/assets/entry.css">',
        encoding="utf-8",
    )
    source.joinpath("assets", "entry.js").write_bytes(b"")
    source.joinpath("assets", "entry.css").write_bytes(b"body{}")
    with pytest.raises(ValueError, match="Empty SPA asset"):
        bundle.stage_app(source, tmp_path / "app")
    source.joinpath("assets", "entry.js").write_bytes(b"export {}")
    app = tmp_path / "app"
    assert bundle.stage_app(source, app) == ["/assets/entry.css", "/assets/entry.js"]
    assert set(p.name for p in app.iterdir()) == {*bundle.APP_FILES, "web"}

    # Exercise transitive imports with no repository on sys.path. Missing
    # APP_MODULES entries must fail here, before a desktop release is built.
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0,sys.argv[1]); "
            "import prism_gateway; assert '/v1/agent/chat' in prism_gateway.app.openapi()['paths']",
            str(app),
        ],
        cwd=tmp_path,
        env={
            **bundle.clean_environment(),
            "PRISM_APP_DIR": str(app),
            "PRISM_DATA_DIR": str(tmp_path / "userdata"),
            "LOG_TO_FILE": "0",
        },
        check=True,
        timeout=60,
    )


def test_archive_cache_always_verifies_digest(tmp_path, monkeypatch):
    target = tmp_path / bundle.ARCHIVE
    target.write_bytes(b"changed")
    monkeypatch.setattr(
        bundle, "urlopen", lambda *_args, **_kwargs: pytest.fail("Unexpected network")
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        bundle.checked_archive(tmp_path)
    monkeypatch.setattr(bundle, "SHA256", hashlib.sha256(b"changed").hexdigest())
    assert bundle.checked_archive(tmp_path) == target


@pytest.mark.parametrize("target", [bundle.TARGET, bundle.MAC_ARM, bundle.MAC_INTEL])
def test_target_has_pinned_download_and_complete_wheel_lock(target):
    name, url, digest = bundle.archive_info(target)
    assert target in name and name.replace("+", "%2B") in url
    assert re.fullmatch("[a-f0-9]{64}", digest)
    lock = bundle.wheel_lock(target)
    lines = lock.splitlines()
    assert len(lines) == len(bundle.WHEEL_LOCK.splitlines())
    assert set(line.split("==")[0] for line in lines) == {
        line.split("==")[0] for line in bundle.WHEEL_LOCK.splitlines()
    }
    assert all(
        re.fullmatch(r"[^ ]+==[^ ]+ --hash=sha256:[a-f0-9]{64}", line) for line in lines
    )
    if target == bundle.TARGET:
        assert lock == bundle.WHEEL_LOCK
    else:
        for name, (version, digest) in bundle.MAC_WHEELS[target].items():
            assert f"{name}=={version} --hash=sha256:{digest}" in lines


def runtime_archive(path, links=(), extra_files=()):
    with tarfile.open(path, "w:gz") as archive:
        for name in ("python", "python/bin"):
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            entry.mode = 0o755
            archive.addfile(entry)
        for name in ("python/bin/python3.12", *extra_files):
            entry = tarfile.TarInfo(name)
            entry.mode = 0o755
            entry.size = 1
            archive.addfile(entry, io.BytesIO(b"x"))
        for name, target in links:
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.SYMTYPE
            entry.linkname = target
            archive.addfile(entry)


@pytest.mark.parametrize(
    ("links", "extra"),
    [
        ([("python/bin/python3", "../../../escape")], []),
        ([("python/bin/python3", "/etc/passwd")], []),
        ([("python/bin/python3", "..\\\\escape")], []),
        ([("python/bin/a", "b"), ("python/bin/b", "a")], []),
        ([("python/bin/a", "../bin")], ["python/bin/a/payload"]),
        ([], ["python/bin/../../escape"]),
        ([("python/bin/a", "absent")], []),
    ],
)
def test_runtime_rejects_unsafe_tar_members_before_extraction(tmp_path, links, extra):
    archive = tmp_path / "archive.tar.gz"
    runtime_archive(archive, links, extra)
    with pytest.raises(ValueError):
        bundle.unpack_runtime(archive, tmp_path, bundle.MAC_ARM)
    assert not (tmp_path / "python").exists()


@pytest.mark.skipif(
    os.name != "posix", reason="macOS uses POSIX archive modes and links"
)
def test_runtime_extracts_local_relative_alias_and_preserves_mode(tmp_path):
    archive = tmp_path / "archive.tar.gz"
    runtime_archive(archive, [("python/bin/python3", "python3.12")])
    bundle.unpack_runtime(archive, tmp_path, bundle.MAC_ARM)
    library = tmp_path / "runtime/bin"
    assert os.readlink(library / "python3") == "python3.12"
    assert (library / "python3.12").stat().st_mode & 0o111


def test_windows_tar_validation_still_rejects_relative_symlinks(tmp_path):
    archive = tmp_path / "archive.tar.gz"
    runtime_archive(archive, [("python/bin/python3", "python3.12")])
    with pytest.raises(ValueError, match="Invalid entry"):
        bundle.unpack_runtime(archive, tmp_path)


def test_native_target_rejects_unsupported_platforms(monkeypatch):
    monkeypatch.setattr(bundle.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(bundle.platform, "machine", lambda: "arm64")
    assert bundle.native_target() == bundle.MAC_ARM
    monkeypatch.setattr(bundle.platform, "machine", lambda: "x86_64")
    assert bundle.native_target() == bundle.MAC_INTEL
    monkeypatch.setattr(bundle.platform, "system", lambda: "Linux")
    assert bundle.native_target() is None
