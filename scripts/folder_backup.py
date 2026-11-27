#!/usr/bin/env python3
"""Back up a folder to remote storage, with checksums, rotation and logging.

Creates a timestamped archive (tar.gz or zip) of a folder, writes a SHA-256
checksum next to it, uploads both to the destination and deletes the oldest
backups beyond --keep.

Destinations:
  /mnt/nas/backups                     local folder or mounted share
  s3://bucket/prefix                   AWS S3 or any S3-compatible storage
                                       (Backblaze B2, Wasabi, MinIO, Hetzner...)
  sftp://user@host[:port]/remote/path  any server reachable over SSH

Examples:
  python folder_backup.py /var/www -d s3://my-backups/www --keep 14 --exclude "*.log" cache
  python folder_backup.py ~/docs -d sftp://backup@nas.local/backups --ssh-key ~/.ssh/id_ed25519
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import logging
import os
import shutil
import sys
import tarfile
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlparse

log = logging.getLogger("folder_backup")

EXTENSIONS = {"tar.gz": ".tar.gz", "zip": ".zip"}


# --------------------------------------------------------------------------- #
# Archive creation
# --------------------------------------------------------------------------- #
@dataclass
class ArchiveInfo:
    path: Path
    files: int
    source_bytes: int
    sha256: str

    @property
    def size(self) -> int:
        return self.path.stat().st_size


def is_excluded(rel_path: str, patterns: list[str]) -> bool:
    """Match a pattern against the relative path or any single path component."""
    parts = PurePosixPath(rel_path).parts
    return any(
        fnmatch.fnmatch(rel_path, pat) or any(fnmatch.fnmatch(part, pat) for part in parts)
        for pat in patterns
    )


def iter_files(source: Path, excludes: list[str]) -> list[tuple[Path, str]]:
    """Return (absolute path, relative posix path) for every file to back up."""
    found: list[tuple[Path, str]] = []
    for root, dirs, files in os.walk(source, followlinks=False):
        rel_root = Path(root).relative_to(source).as_posix()
        rel_root = "" if rel_root == "." else rel_root + "/"
        # Prune excluded directories so we never descend into them.
        dirs[:] = sorted(d for d in dirs if not is_excluded(rel_root + d, excludes))
        for name in sorted(files):
            rel = rel_root + name
            if not is_excluded(rel, excludes):
                found.append((Path(root) / name, rel))
    return found


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_archive(
    source: Path, out_dir: Path, name: str, fmt: str, excludes: list[str], timestamp: str
) -> ArchiveInfo:
    files = iter_files(source, excludes)
    if not files:
        raise ValueError(f"Nothing to back up in {source} (all files excluded?)")
    archive = out_dir / f"{name}-{timestamp}{EXTENSIONS[fmt]}"
    top = source.name or "backup"
    total = 0
    if fmt == "zip":
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path, rel in files:
                zf.write(path, f"{top}/{rel}")
                total += path.stat().st_size
    else:
        with tarfile.open(archive, "w:gz", compresslevel=6) as tf:
            for path, rel in files:
                tf.add(path, arcname=f"{top}/{rel}", recursive=False)
                total += path.stat().st_size
    return ArchiveInfo(archive, len(files), total, sha256_file(archive))


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# --------------------------------------------------------------------------- #
# Storage backends
# --------------------------------------------------------------------------- #
class Backend(Protocol):
    def upload(self, local: Path, name: str) -> None: ...
    def list(self) -> list[str]: ...
    def delete(self, name: str) -> None: ...
    def describe(self) -> str: ...


class LocalBackend:
    def __init__(self, directory: Path) -> None:
        self.dir = directory.expanduser()

    def upload(self, local: Path, name: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f".{name}.partial"
        shutil.copy2(local, tmp)
        tmp.replace(self.dir / name)  # atomic: no half-written backups

    def list(self) -> list[str]:
        return sorted(p.name for p in self.dir.iterdir() if p.is_file()) if self.dir.is_dir() else []

    def delete(self, name: str) -> None:
        (self.dir / name).unlink(missing_ok=True)

    def describe(self) -> str:
        return str(self.dir)


class S3Backend:
    def __init__(self, bucket: str, prefix: str, endpoint_url: str | None, region: str | None) -> None:
        try:
            import boto3
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise SystemExit("S3 destinations need boto3: pip install boto3") from exc
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        # Credentials come from the standard AWS chain: env vars, ~/.aws, instance role.
        self.client = boto3.client("s3", endpoint_url=endpoint_url, region_name=region)

    def _key(self, name: str) -> str:
        return f"{self.prefix}/{name}" if self.prefix else name

    def upload(self, local: Path, name: str) -> None:
        self.client.upload_file(str(local), self.bucket, self._key(name))

    def list(self) -> list[str]:
        names: list[str] = []
        paginator = self.client.get_paginator("list_objects_v2")
        prefix = f"{self.prefix}/" if self.prefix else ""
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"][len(prefix) :]
                if key and "/" not in key:
                    names.append(key)
        return sorted(names)

    def delete(self, name: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(name))

    def describe(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}"


class SftpBackend:
    def __init__(
        self, host: str, port: int, user: str | None, path: str, key_file: Path | None, trust_new_host: bool
    ) -> None:
        try:
            import paramiko
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise SystemExit("SFTP destinations need paramiko: pip install paramiko") from exc
        self.host, self.port, self.path = host, port, path.rstrip("/") or "."
        self.ssh = paramiko.SSHClient()
        self.ssh.load_system_host_keys()
        # Refuse unknown hosts by default (protects against MITM); opt in explicitly.
        policy: Any = paramiko.AutoAddPolicy() if trust_new_host else paramiko.RejectPolicy()
        self.ssh.set_missing_host_key_policy(policy)
        self.ssh.connect(
            host,
            port=port,
            username=user,
            key_filename=str(key_file.expanduser()) if key_file else None,
            timeout=20,
        )
        self.sftp = self.ssh.open_sftp()
        self._mkdirs(self.path)

    def _mkdirs(self, path: str) -> None:
        current = "/" if path.startswith("/") else ""
        for part in PurePosixPath(path).parts:
            if part == "/":
                continue
            current = f"{current}{part}/"
            try:
                self.sftp.stat(current)
            except FileNotFoundError:
                self.sftp.mkdir(current)

    def upload(self, local: Path, name: str) -> None:
        tmp = f"{self.path}/.{name}.partial"
        self.sftp.put(str(local), tmp)
        self.sftp.posix_rename(tmp, f"{self.path}/{name}")

    def list(self) -> list[str]:
        return sorted(self.sftp.listdir(self.path))

    def delete(self, name: str) -> None:
        self.sftp.remove(f"{self.path}/{name}")

    def describe(self) -> str:
        return f"sftp://{self.host}:{self.port}{self.path}"


def make_backend(dest: str, args: argparse.Namespace) -> Backend:
    parsed = urlparse(dest)
    if parsed.scheme == "s3":
        if not parsed.netloc:
            raise ValueError("S3 destination must look like s3://bucket/prefix")
        return S3Backend(parsed.netloc, parsed.path, args.endpoint_url, args.region)
    if parsed.scheme == "sftp":
        if not parsed.hostname:
            raise ValueError("SFTP destination must look like sftp://user@host[:port]/path")
        return SftpBackend(
            parsed.hostname,
            parsed.port or 22,
            parsed.username,
            parsed.path or ".",
            args.ssh_key,
            args.trust_new_host,
        )
    if parsed.scheme in ("", "file") or len(parsed.scheme) == 1:  # len 1: Windows drive "C:"
        return LocalBackend(Path(parsed.path if parsed.scheme == "file" else dest))
    raise ValueError(f"Unsupported destination scheme: {parsed.scheme}://")


def rotate(backend: Backend, name: str, fmt: str, keep: int, dry_run: bool) -> list[str]:
    """Delete the oldest archives (and their .sha256) beyond `keep`."""
    ext = EXTENSIONS[fmt]
    existing = set(backend.list())
    archives = sorted(
        (n for n in existing if n.startswith(f"{name}-") and n.endswith(ext)), reverse=True
    )  # timestamped names sort chronologically
    removed = archives[keep:]
    for old in removed:
        if dry_run:
            log.info("[dry-run] would delete %s", old)
            continue
        backend.delete(old)
        if f"{old}.sha256" in existing:
            backend.delete(f"{old}.sha256")
        log.info("Rotated out %s", old)
    return removed


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Back up a folder to local, S3-compatible or SFTP storage with rotation.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("source", type=Path, help="folder to back up")
    p.add_argument(
        "-d", "--dest", required=True, help="destination: path, s3://bucket/prefix or sftp://user@host/path"
    )
    p.add_argument("-n", "--name", help="archive name prefix (default: source folder name)")
    p.add_argument("-k", "--keep", type=int, default=7, help="number of backups to keep at the destination")
    p.add_argument(
        "-x",
        "--exclude",
        nargs="+",
        default=[],
        metavar="PATTERN",
        help="glob patterns to skip, e.g. '*.log' node_modules .git",
    )
    p.add_argument("--format", choices=sorted(EXTENSIONS), default="tar.gz", help="archive format")
    p.add_argument("--endpoint-url", help="S3-compatible endpoint (B2, Wasabi, MinIO...)")
    p.add_argument("--region", help="S3 region")
    p.add_argument("--ssh-key", type=Path, help="private key for SFTP (default: ssh-agent / ~/.ssh)")
    p.add_argument(
        "--trust-new-host",
        action="store_true",
        help="accept unknown SFTP host keys (first connection only; insecure)",
    )
    p.add_argument("--work-dir", type=Path, help="where to build the archive (default: system temp)")
    p.add_argument("--keep-local", action="store_true", help="keep the local archive after upload")
    p.add_argument("--dry-run", action="store_true", help="show what would be backed up, upload nothing")
    p.add_argument("--log-file", type=Path, help="also log to this file")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p


def setup_logging(verbose: bool, log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    for noisy in ("botocore", "boto3", "s3transfer", "paramiko", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose, args.log_file)

    source: Path = args.source.expanduser().resolve()
    if not source.is_dir():
        log.error("Source is not a directory: %s", source)
        return 2
    if args.keep < 1:
        log.error("--keep must be at least 1")
        return 2
    name = args.name or source.name or "backup"
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    started = time.monotonic()

    if args.dry_run:
        files = iter_files(source, args.exclude)
        size = sum(p.stat().st_size for p, _ in files)
        log.info("[dry-run] %d files (%s) would be archived from %s", len(files), human(size), source)
        for _, rel in files[:20]:
            log.info("[dry-run]   %s", rel)
        if len(files) > 20:
            log.info("[dry-run]   ... and %d more", len(files) - 20)
        log.info("[dry-run] destination: %s  (keep %d)", args.dest, args.keep)
        return 0

    try:
        backend = make_backend(args.dest, args)
    except (ValueError, OSError) as exc:
        log.error("Cannot open destination %s: %s", args.dest, exc)
        return 2

    work_dir = Path(tempfile.mkdtemp(prefix="folder_backup-", dir=args.work_dir))
    try:
        log.info("Archiving %s ...", source)
        info = create_archive(source, work_dir, name, args.format, args.exclude, timestamp)
        log.info(
            "Created %s: %d files, %s -> %s (sha256 %s...)",
            info.path.name,
            info.files,
            human(info.source_bytes),
            human(info.size),
            info.sha256[:12],
        )

        checksum = work_dir / f"{info.path.name}.sha256"
        checksum.write_text(f"{info.sha256}  {info.path.name}\n", encoding="utf-8")

        log.info("Uploading to %s ...", backend.describe())
        backend.upload(info.path, info.path.name)
        backend.upload(checksum, checksum.name)
        if info.path.name not in backend.list():
            raise RuntimeError("Upload verification failed: archive not found at destination")
        log.info("Uploaded %s", info.path.name)

        removed = rotate(backend, name, args.format, args.keep, dry_run=False)
        log.info(
            "Backup OK in %.1fs (%d old backup(s) removed, keeping %d)",
            time.monotonic() - started,
            len(removed),
            args.keep,
        )
        if args.keep_local:
            log.info("Local copy kept at %s", info.path)
    except Exception as exc:  # noqa: BLE001 - top-level: log any failure and exit non-zero
        log.error("Backup FAILED: %s", exc)
        return 1
    finally:
        if not args.keep_local:
            shutil.rmtree(work_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
