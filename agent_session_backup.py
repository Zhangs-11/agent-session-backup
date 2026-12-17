from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile
import time
import uuid

__version__ = "0.2.0"

IS_POSIX = os.name == "posix" and hasattr(os, "getuid")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
MANIFEST_RE = re.compile(r"^(\d{8}T\d{6}Z)-[0-9a-f]{32}\.json$")
DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
HARDLINK_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EPERM", "EXDEV", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EINVAL")
    if (code := getattr(errno, name, None)) is not None
)


@dataclass(frozen=True)
class SnapshotResult:
    manifest: Path
    files: int
    new_objects: int
    reused_objects: int
    total_bytes: int
    new_bytes: int
    skipped: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "command": "save",
            "manifest": str(self.manifest),
            "files": self.files,
            "new_objects": self.new_objects,
            "reused_objects": self.reused_objects,
            "total_bytes": self.total_bytes,
            "new_bytes": self.new_bytes,
            "skipped": list(self.skipped),
        }


def digest(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _chmod_if_posix(path: Path, mode: int) -> None:
    if IS_POSIX:
        path.chmod(mode)


def _check_private_dir(path: Path, label: str) -> None:
    if not IS_POSIX:
        return
    st = path.stat()
    if st.st_mode & 0o077 or st.st_uid != os.getuid():
        raise PermissionError(
            f"{label} must be owned by the current user with 0700 permissions: {path}"
        )


def _open_exclusive_private(path: Path):
    if IS_POSIX:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        return os.fdopen(fd, "wb")
    return path.open("xb")


def _publish_hardlink(
    temp: Path, target: Path, expected_digest: str | None = None
) -> bool:
    _chmod_if_posix(temp, 0o600)
    try:
        os.link(temp, target)
        return True
    except FileExistsError:
        if expected_digest is None:
            raise
        if (
            target.is_symlink()
            or not target.is_file()
            or digest(target) != expected_digest
        ):
            raise ValueError(f"Existing object integrity check failed: {target.name}")
        return False
    except OSError as exc:
        if exc.errno in HARDLINK_UNSUPPORTED_ERRNOS:
            raise OSError(
                exc.errno,
                f"Filesystem for '{target.parent}' does not support hard links "
                f"({exc.strerror or exc})",
            ) from exc
        raise


def _copy_if_stable(path: Path, temp: Path) -> tuple[str, int] | None:
    try:
        with path.open("rb") as source, temp.open("xb") as output:
            before = os.fstat(source.fileno())
            shutil.copyfileobj(source, output)
        key = digest(temp)
        after = path.stat()
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size
            or digest(path) != key
        ):
            return None
        return key, before.st_size
    except FileNotFoundError:
        return None


def _format_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024**2:
        return f"{num / 1024:.1f} KiB"
    if num < 1024**3:
        return f"{num / (1024**2):.1f} MiB"
    return f"{num / (1024**3):.1f} GiB"


def _validate_entry(name: object, key: object) -> PurePosixPath:
    if not isinstance(name, str) or not isinstance(key, str):
        raise ValueError("Manifest paths and digests must be strings")
    if "\\" in name or "\x00" in name:
        raise ValueError(f"Invalid manifest path: {name!r}")
    rel = PurePosixPath(name)
    if (
        rel.is_absolute()
        or not rel.parts
        or DRIVE_PREFIX_RE.match(rel.parts[0])
        or any(part in ("", ".", "..") for part in rel.parts)
        or rel.as_posix() != name
        or rel.suffix != ".jsonl"
        or not SHA256_RE.fullmatch(key)
    ):
        raise ValueError(f"Invalid manifest path or digest: {name!r}")
    return rel


def _load_manifest(manifest: Path) -> dict[str, str]:
    manifest = Path(manifest)
    if manifest.is_symlink():
        raise ValueError(f"Manifest must not be a symlink: {manifest}")
    if not manifest.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest}")
    try:
        entries = json.loads(manifest.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid manifest JSON: {manifest}") from exc
    if not isinstance(entries, dict) or not entries:
        raise ValueError(f"Invalid or empty manifest: {manifest}")
    for name, key in entries.items():
        _validate_entry(name, key)
    return entries


def _parse_manifest_timestamp(name: str) -> str | None:
    match = MANIFEST_RE.fullmatch(name)
    if not match:
        return None
    stamp = match.group(1)
    dt = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _iter_store_manifests(store: Path) -> list[tuple[str, Path]]:
    store = Path(store)
    if not store.exists():
        raise FileNotFoundError(f"Backup store not found: {store}")
    if not store.is_dir():
        raise ValueError(f"Backup store is not a directory: {store}")
    store = store.resolve()
    found: list[tuple[str, int, str, str, Path]] = []
    for item in store.iterdir():
        if item.is_symlink() or not item.is_file():
            continue
        match = MANIFEST_RE.fullmatch(item.name)
        if not match:
            continue
        stamp = match.group(1)
        iso_ts = _parse_manifest_timestamp(item.name)
        assert iso_ts is not None
        found.append((stamp, item.stat().st_mtime_ns, item.name, iso_ts, item))
    found.sort(key=lambda row: (row[0], row[1], row[2]))
    return [(row[3], row[4]) for row in found]


def latest_manifest(store: Path) -> Path:
    manifests = _iter_store_manifests(store)
    if not manifests:
        raise FileNotFoundError(f"No snapshots found in backup store: {store}")
    return manifests[-1][1]


def resolve_manifest(manifest_or_store: Path) -> Path:
    target = Path(manifest_or_store)
    if target.is_dir():
        return latest_manifest(target)
    return target


def snapshot_with_stats(
    root: Path,
    store: Path,
    *,
    skip_changing: bool = False,
    retry_delay: float = 0.1,
) -> SnapshotResult:
    root_path = Path(root)
    store_path = Path(store)
    if store_path.is_symlink():
        raise ValueError(f"Backup store must not be a symlink: {store_path}")
    root_resolved = root_path.resolve(strict=True)
    store_resolved = store_path.resolve()
    if not root_resolved.is_dir():
        raise ValueError(f"Source root is not a directory: {root_resolved}")
    if store_resolved.exists() and not store_resolved.is_dir():
        raise ValueError(f"Backup store is not a directory: {store_resolved}")
    if store_resolved.is_relative_to(root_resolved) or root_resolved.is_relative_to(
        store_resolved
    ):
        raise ValueError("Source root and backup store must not overlap")

    store_resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private_dir(store_resolved, "Backup store")

    blobs = store_resolved / "objects"
    if blobs.is_symlink():
        raise ValueError(f"Backup objects directory must not be a symlink: {blobs}")
    blobs.mkdir(mode=0o700, exist_ok=True)
    _check_private_dir(blobs, "Backup objects directory")

    entries: dict[str, str] = {}
    skipped: list[str] = []
    new_objects = 0
    reused_objects = 0
    total_bytes = 0
    new_bytes = 0

    def fail(error: OSError) -> None:
        raise error

    for directory, dirs, files in os.walk(root_resolved, onerror=fail):
        dirs.sort()
        for name in sorted(files):
            path = Path(directory) / name
            if not name.endswith(".jsonl") or path.is_symlink() or not path.is_file():
                continue
            rel_path = path.relative_to(root_resolved).as_posix()
            result: tuple[str, int] | None = None
            with tempfile.TemporaryDirectory(dir=store_resolved) as folder:
                temp = Path(folder) / "content"
                for attempt in range(2):
                    if temp.exists():
                        temp.unlink()
                    result = _copy_if_stable(path, temp)
                    if result is not None:
                        break
                    if attempt == 0 and retry_delay > 0:
                        time.sleep(retry_delay)
                if result is None:
                    if skip_changing:
                        skipped.append(rel_path)
                        continue
                    raise RuntimeError(
                        f"Source file changed during backup: {rel_path} "
                        "(pause active sessions or pass --skip-changing)"
                    )
                key, size = result
                target = blobs / key
                if target.is_symlink():
                    raise ValueError(f"Backup object must not be a symlink: {key}")
                if target.exists():
                    if not target.is_file() or digest(target) != key:
                        raise ValueError(
                            f"Existing object integrity check failed: {key}"
                        )
                    reused_objects += 1
                else:
                    created = _publish_hardlink(temp, target, expected_digest=key)
                    if created:
                        new_objects += 1
                        new_bytes += size
                    else:
                        reused_objects += 1
                total_bytes += size
                entries[rel_path] = key

    if not entries:
        if skipped:
            raise RuntimeError(
                "All discovered .jsonl files were changing during backup; "
                "no snapshot created"
            )
        raise ValueError(f"No .jsonl files found under {root_resolved}")

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    manifest = store_resolved / f"{stamp}-{uuid.uuid4().hex}.json"
    with tempfile.TemporaryDirectory(dir=store_resolved) as folder:
        temp = Path(folder) / "manifest"
        temp.write_text(
            json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        _publish_hardlink(temp, manifest)

    return SnapshotResult(
        manifest=manifest,
        files=len(entries),
        new_objects=new_objects,
        reused_objects=reused_objects,
        total_bytes=total_bytes,
        new_bytes=new_bytes,
        skipped=tuple(skipped),
    )


def snapshot(root: Path, store: Path, *, skip_changing: bool = False) -> Path:
    return snapshot_with_stats(root, store, skip_changing=skip_changing).manifest


def list_snapshots(store: Path, *, reverse: bool = False) -> dict[str, object]:
    store_path = Path(store)
    manifests = _iter_store_manifests(store_path)
    store_path = store_path.resolve()
    if reverse:
        manifests = list(reversed(manifests))

    blobs = store_path / "objects"
    blobs_ok = blobs.is_dir() and not blobs.is_symlink()

    size_cache: dict[str, int | None] = {}

    def blob_size(key: str) -> int | None:
        if key not in size_cache:
            if not blobs_ok:
                size_cache[key] = None
            else:
                obj = blobs / key
                if obj.is_symlink() or not obj.is_file():
                    size_cache[key] = None
                else:
                    size_cache[key] = obj.stat().st_size
        return size_cache[key]

    snapshots: list[dict[str, object]] = []
    for timestamp, manifest_path in manifests:
        entries = _load_manifest(manifest_path)
        unique_keys = set(entries.values())
        total_bytes = 0
        unique_bytes = 0
        missing_objects = 0
        for key in entries.values():
            size = blob_size(key)
            if size is not None:
                total_bytes += size
        for key in unique_keys:
            size = blob_size(key)
            if size is None:
                missing_objects += 1
            else:
                unique_bytes += size
        snapshots.append(
            {
                "name": manifest_path.name,
                "path": str(manifest_path),
                "timestamp": timestamp,
                "files": len(entries),
                "unique_objects": len(unique_keys),
                "total_bytes": total_bytes,
                "unique_bytes": unique_bytes,
                "missing_objects": missing_objects,
            }
        )

    store_objects = 0
    store_bytes = 0
    if blobs_ok:
        for obj in blobs.iterdir():
            if not obj.is_symlink() and obj.is_file() and SHA256_RE.fullmatch(obj.name):
                store_objects += 1
                store_bytes += obj.stat().st_size

    return {
        "command": "list",
        "store": str(store_path),
        "snapshot_count": len(snapshots),
        "store_objects": store_objects,
        "store_bytes": store_bytes,
        "snapshots": snapshots,
    }


def diff_manifests(old_target: Path, new_target: Path) -> dict[str, object]:
    old_manifest = resolve_manifest(old_target)
    new_manifest = resolve_manifest(new_target)
    old_entries = _load_manifest(old_manifest)
    new_entries = _load_manifest(new_manifest)

    old_keys = set(old_entries)
    new_keys = set(new_entries)

    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    common = sorted(old_keys & new_keys)
    modified = [name for name in common if old_entries[name] != new_entries[name]]
    unchanged = [name for name in common if old_entries[name] == new_entries[name]]

    return {
        "command": "diff",
        "old_manifest": str(old_manifest),
        "new_manifest": str(new_manifest),
        "old_files": len(old_entries),
        "new_files": len(new_entries),
        "added": added,
        "modified": modified,
        "removed": removed,
        "unchanged": unchanged,
        "counts": {
            "added": len(added),
            "modified": len(modified),
            "removed": len(removed),
            "unchanged": len(unchanged),
        },
    }


def verify_manifest(
    manifest_or_store: Path,
    destination: Path | None = None,
    *,
    _verified_blobs: set[str] | None = None,
) -> dict[str, object]:
    manifest = resolve_manifest(manifest_or_store)
    entries = _load_manifest(manifest)
    blobs = manifest.parent / "objects"
    if blobs.is_symlink() or not blobs.is_dir():
        raise ValueError(f"Backup objects directory is invalid: {blobs}")

    unique_keys: set[str] = set()
    total_bytes = 0
    for name, key in entries.items():
        unique_keys.add(key)
        obj = blobs / key
        if _verified_blobs is None or key not in _verified_blobs:
            if obj.is_symlink() or not obj.is_file() or digest(obj) != key:
                raise ValueError(f"Backup integrity check failed for {name} ({key})")
            if _verified_blobs is not None:
                _verified_blobs.add(key)
        total_bytes += obj.stat().st_size

    if destination is not None:
        dest = Path(destination)
        if dest.exists() or dest.is_symlink():
            raise FileExistsError(f"Destination already exists: {dest}")
        dest.mkdir(mode=0o700, exist_ok=False)
        try:
            _chmod_if_posix(dest, 0o700)
            for name, key in entries.items():
                rel = PurePosixPath(name)
                current = dest
                for part in rel.parent.parts:
                    current = current / part
                    if not current.exists():
                        current.mkdir(mode=0o700, exist_ok=True)
                        _chmod_if_posix(current, 0o700)
                out = dest.joinpath(*rel.parts)
                with (blobs / key).open("rb") as source, _open_exclusive_private(
                    out
                ) as output:
                    shutil.copyfileobj(source, output)
                _chmod_if_posix(out, 0o600)
                if digest(out) != key:
                    raise ValueError(f"Restored file integrity check failed: {name}")
        except BaseException:
            shutil.rmtree(dest, ignore_errors=True)
            raise

        return {
            "command": "restore",
            "manifest": str(manifest),
            "destination": str(dest),
            "files": len(entries),
            "unique_objects": len(unique_keys),
            "total_bytes": total_bytes,
            "ok": True,
        }

    return {
        "command": "verify",
        "manifest": str(manifest),
        "files": len(entries),
        "unique_objects": len(unique_keys),
        "total_bytes": total_bytes,
        "ok": True,
    }


def verify_store(store: Path, *, verify_all: bool = False) -> dict[str, object]:
    store_path = Path(store)
    if not verify_all:
        return verify_manifest(latest_manifest(store_path))

    manifests = _iter_store_manifests(store_path)
    store_path = store_path.resolve()
    if not manifests:
        raise FileNotFoundError(f"No snapshots found in backup store: {store_path}")

    verified_blobs: set[str] = set()
    snapshots: list[dict[str, object]] = []
    total_entries = 0
    for timestamp, manifest_path in manifests:
        res = verify_manifest(manifest_path, _verified_blobs=verified_blobs)
        files = int(res["files"])
        total_entries += files
        snapshots.append(
            {
                "name": manifest_path.name,
                "path": str(manifest_path),
                "timestamp": timestamp,
                "files": files,
                "unique_objects": int(res["unique_objects"]),
            }
        )

    return {
        "command": "verify",
        "store": str(store_path),
        "all": True,
        "snapshot_count": len(snapshots),
        "total_entries": total_entries,
        "unique_objects": len(verified_blobs),
        "snapshots": snapshots,
        "ok": True,
    }


def verify(manifest: Path, destination: Path | None = None) -> int:
    result = verify_manifest(manifest, destination=destination)
    return int(result["files"])


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-session-backup",
        description="Local incremental snapshots and integrity checks for JSONL agent sessions",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    tasks = parser.add_subparsers(dest="command", required=True)

    save_cmd = tasks.add_parser(
        "save", help="Create a deduplicated snapshot of .jsonl files"
    )
    save_cmd.add_argument("root", type=Path, help="Source sessions directory")
    save_cmd.add_argument("store", type=Path, help="Private backup store directory")
    save_cmd.add_argument(
        "--skip-changing",
        action="store_true",
        help="Skip files that keep changing during backup instead of aborting",
    )
    save_cmd.add_argument("--json", action="store_true", help="Output result as JSON")

    list_cmd = tasks.add_parser("list", help="List snapshots in a backup store")
    list_cmd.add_argument("store", type=Path, help="Backup store directory")
    list_cmd.add_argument(
        "-r",
        "--reverse",
        action="store_true",
        help="Show newest snapshots first",
    )
    list_cmd.add_argument("--json", action="store_true", help="Output result as JSON")

    diff_cmd = tasks.add_parser("diff", help="Compare two snapshot manifests")
    diff_cmd.add_argument(
        "old_manifest", type=Path, help="Older manifest file (or store for latest)"
    )
    diff_cmd.add_argument(
        "new_manifest", type=Path, help="Newer manifest file (or store for latest)"
    )
    diff_cmd.add_argument("--json", action="store_true", help="Output result as JSON")

    verify_cmd = tasks.add_parser(
        "verify", help="Verify snapshot manifest and object SHA-256 digests"
    )
    verify_cmd.add_argument(
        "target",
        type=Path,
        help="Manifest file path or backup store directory (defaults to latest)",
    )
    verify_cmd.add_argument(
        "--all",
        action="store_true",
        dest="verify_all",
        help="Verify all snapshots in a backup store directory",
    )
    verify_cmd.add_argument("--json", action="store_true", help="Output result as JSON")

    restore_cmd = tasks.add_parser(
        "restore", help="Restore a verified snapshot into a new directory"
    )
    restore_cmd.add_argument(
        "target",
        type=Path,
        help="Manifest file path or backup store directory (defaults to latest)",
    )
    restore_cmd.add_argument(
        "destination", type=Path, help="New non-existent output directory"
    )
    restore_cmd.add_argument(
        "--json", action="store_true", help="Output result as JSON"
    )

    return parser


def _print_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "save":
            result = snapshot_with_stats(
                args.root, args.store, skip_changing=args.skip_changing
            )
            if args.json:
                _print_json(result.to_dict())
            else:
                print(f"Manifest: {result.manifest}")
                print(
                    f"Files:    {result.files} "
                    f"({result.new_objects} new, {result.reused_objects} deduplicated)"
                )
                print(
                    f"Size:     {_format_bytes(result.total_bytes)} total "
                    f"({_format_bytes(result.new_bytes)} new)"
                )
                if result.skipped:
                    print(
                        f"Skipped:  {len(result.skipped)} "
                        f"({', '.join(result.skipped)})"
                    )
            return 0

        if args.command == "list":
            result = list_snapshots(args.store, reverse=args.reverse)
            if args.json:
                _print_json(result)
            else:
                snapshots = result["snapshots"]
                assert isinstance(snapshots, list)
                if not snapshots:
                    print(f"No snapshots found in {result['store']}")
                else:
                    for snap in snapshots:
                        missing = int(snap["missing_objects"])
                        suffix = f", {missing} missing" if missing else ""
                        print(
                            f"{snap['timestamp']}  {snap['name']}  "
                            f"{snap['files']} files  "
                            f"{snap['unique_objects']} objects  "
                            f"{_format_bytes(int(snap['total_bytes']))}{suffix}"
                        )
                    print(
                        f"Total: {result['snapshot_count']} snapshots, "
                        f"{result['store_objects']} unique objects in store "
                        f"({_format_bytes(int(result['store_bytes']))})"
                    )
            return 0

        if args.command == "diff":
            result = diff_manifests(args.old_manifest, args.new_manifest)
            if args.json:
                _print_json(result)
            else:
                counts = result["counts"]
                assert isinstance(counts, dict)
                print(
                    f"Old: {Path(str(result['old_manifest'])).name} "
                    f"({result['old_files']} files)"
                )
                print(
                    f"New: {Path(str(result['new_manifest'])).name} "
                    f"({result['new_files']} files)"
                )
                print(
                    f"Summary: +{counts['added']} added, "
                    f"~{counts['modified']} modified, "
                    f"-{counts['removed']} removed, "
                    f"{counts['unchanged']} unchanged"
                )
                for item in result["added"]:  # type: ignore[union-attr]
                    print(f"+ {item}")
                for item in result["modified"]:  # type: ignore[union-attr]
                    print(f"~ {item}")
                for item in result["removed"]:  # type: ignore[union-attr]
                    print(f"- {item}")
            return 0

        if args.command == "verify":
            if args.verify_all:
                if not args.target.is_dir():
                    raise ValueError(
                        "--all requires a backup store directory, not a single manifest"
                    )
                result = verify_store(args.target, verify_all=True)
                if args.json:
                    _print_json(result)
                else:
                    print(
                        f"Verified {result['snapshot_count']} snapshots "
                        f"({result['total_entries']} entries, "
                        f"{result['unique_objects']} unique objects)"
                    )
            else:
                result = verify_manifest(args.target)
                if args.json:
                    _print_json(result)
                else:
                    print(
                        f"Verified {result['files']} files "
                        f"({result['unique_objects']} unique objects, "
                        f"{_format_bytes(int(result['total_bytes']))}) "
                        f"[manifest: {Path(str(result['manifest'])).name}]"
                    )
            return 0

        if args.command == "restore":
            result = verify_manifest(args.target, destination=args.destination)
            if args.json:
                _print_json(result)
            else:
                print(
                    f"Restored {result['files']} files "
                    f"({_format_bytes(int(result['total_bytes']))}) "
                    f"to {result['destination']} "
                    f"[manifest: {Path(str(result['manifest'])).name}]"
                )
            return 0

        parser.error(f"Unknown command: {args.command}")
    except (
        ValueError,
        PermissionError,
        FileExistsError,
        FileNotFoundError,
        RuntimeError,
        OSError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
