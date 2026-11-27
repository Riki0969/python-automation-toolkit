from __future__ import annotations

import hashlib
import tarfile
import zipfile
from pathlib import Path

import pytest

import folder_backup as fb


@pytest.fixture
def source(tmp_path: Path) -> Path:
    src = tmp_path / "site"
    (src / "uploads").mkdir(parents=True)
    (src / "node_modules" / "pkg").mkdir(parents=True)
    (src / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (src / "uploads" / "photo.jpg").write_bytes(b"\xff\xd8" * 100)
    (src / "debug.log").write_text("noise", encoding="utf-8")
    (src / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
    return src


def test_is_excluded() -> None:
    assert fb.is_excluded("logs/app.log", ["*.log"])
    assert fb.is_excluded("a/node_modules/b.js", ["node_modules"])
    assert not fb.is_excluded("src/main.py", ["*.log", "node_modules"])


def test_iter_files_prunes_excluded(source: Path) -> None:
    rels = [rel for _, rel in fb.iter_files(source, ["*.log", "node_modules"])]
    assert rels == ["index.html", "uploads/photo.jpg"]


@pytest.mark.parametrize("fmt", ["tar.gz", "zip"])
def test_create_archive(source: Path, tmp_path: Path, fmt: str) -> None:
    info = fb.create_archive(source, tmp_path, "site", fmt, ["*.log"], "20261127-030000")
    assert info.path.name == f"site-20261127-030000{fb.EXTENSIONS[fmt]}"
    assert info.files == 3
    assert info.sha256 == hashlib.sha256(info.path.read_bytes()).hexdigest()
    names: list[str]
    if fmt == "zip":
        with zipfile.ZipFile(info.path) as zf:
            names = zf.namelist()
    else:
        with tarfile.open(info.path) as tf:
            names = tf.getnames()
    assert "site/uploads/photo.jpg" in names
    assert not any(n.endswith(".log") for n in names)


def test_backup_to_local_with_rotation(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dest = tmp_path / "backups"
    stamps = iter(["20261125-030000", "20261126-030000", "20261127-030000"])

    class FakeDatetime:
        @staticmethod
        def now() -> FakeDatetime:
            return FakeDatetime()

        def strftime(self, _fmt: str) -> str:
            return next(stamps)

    monkeypatch.setattr(fb, "datetime", FakeDatetime)
    for _ in range(3):
        assert fb.main([str(source), "-d", str(dest), "--keep", "2", "-x", "node_modules"]) == 0

    files = sorted(p.name for p in dest.iterdir())
    assert files == [
        "site-20261126-030000.tar.gz",
        "site-20261126-030000.tar.gz.sha256",
        "site-20261127-030000.tar.gz",
        "site-20261127-030000.tar.gz.sha256",
    ]
    digest, name = (dest / "site-20261127-030000.tar.gz.sha256").read_text().split()
    assert name == "site-20261127-030000.tar.gz"
    assert digest == hashlib.sha256((dest / name).read_bytes()).hexdigest()


def test_dry_run_uploads_nothing(source: Path, tmp_path: Path) -> None:
    dest = tmp_path / "backups"
    assert fb.main([str(source), "-d", str(dest), "--dry-run"]) == 0
    assert not dest.exists()


def test_invalid_source(tmp_path: Path) -> None:
    assert fb.main([str(tmp_path / "missing"), "-d", str(tmp_path / "b")]) == 2


def test_unsupported_scheme(source: Path, tmp_path: Path) -> None:
    assert fb.main([str(source), "-d", "ftp://host/path"]) == 2
