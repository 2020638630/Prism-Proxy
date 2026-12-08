import hashlib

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
