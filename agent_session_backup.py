import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(root, store):
    root = root.resolve(strict=True)
    store = store.resolve()
    if not root.is_dir() or store.is_relative_to(root) or root.is_relative_to(store):
        raise ValueError("源目录和备份目录必须分开")
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    if store.stat().st_mode & 0o077 or store.stat().st_uid != os.getuid():
        raise PermissionError("需要仅当前用户可访问的专用备份目录，权限 700")
    blobs = store / "objects"
    if blobs.is_symlink():
        raise ValueError("备份对象目录不能是软链接")
    blobs.mkdir(mode=0o700, exist_ok=True)
    entries = {}

    def fail(error):
        raise error

    for directory, _, files in os.walk(root, onerror=fail):
        for name in sorted(files):
            path = Path(directory) / name
            if not name.endswith(".jsonl") or path.is_symlink() or not path.is_file():
                continue
            with tempfile.TemporaryDirectory(dir=store) as folder:
                temp = Path(folder) / "content"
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
                    raise RuntimeError("源文件变化，请在会话停止写入后重试")
                target = blobs / key
                if target.is_symlink():
                    raise ValueError("对象不能是软链接")
                if target.exists():
                    if digest(target) != key:
                        raise ValueError("历史对象校验失败")
                else:
                    temp.chmod(0o600)
                    os.link(temp, target)
                entries[path.relative_to(root).as_posix()] = key
    if not entries:
        raise ValueError("未发现 JSONL，会话目录可能不正确")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    manifest = store / f"{stamp}-{uuid.uuid4().hex}.json"
    with tempfile.TemporaryDirectory(dir=store) as folder:
        temp = Path(folder) / "manifest"
        temp.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        temp.chmod(0o600)
        os.link(temp, manifest)
    return manifest


def verify(manifest, destination=None):
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(entries, dict) or not entries:
        raise ValueError("无效清单")
    blobs = manifest.parent / "objects"
    if blobs.is_symlink():
        raise ValueError("对象目录异常")
    for name, key in entries.items():
        path = Path(name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or path.as_posix() != name
            or path.suffix != ".jsonl"
            or not re.fullmatch("[0-9a-f]{64}", key)
        ):
            raise ValueError("清单路径或摘要无效")
        obj = blobs / key
        if obj.is_symlink() or not obj.is_file() or digest(obj) != key:
            raise ValueError("备份内容校验失败")
    if destination is not None:
        destination.mkdir(mode=0o700, exist_ok=False)
        for name, key in entries.items():
            out = destination / name
            out.parent.mkdir(parents=True, exist_ok=True)
            with (blobs / key).open("rb") as source, out.open("xb") as output:
                shutil.copyfileobj(source, output)
            if digest(out) != key:
                raise ValueError("恢复后校验失败")
    return len(entries)


def main():
    parser = argparse.ArgumentParser(description="本地 JSONL 会话快照")
    tasks = parser.add_subparsers(dest="command", required=True)
    save = tasks.add_parser("save")
    save.add_argument("root", type=Path)
    save.add_argument("store", type=Path)
    for name in ("verify", "restore"):
        task = tasks.add_parser(name)
        task.add_argument("manifest", type=Path)
        if name == "restore":
            task.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.command == "save":
        print(snapshot(args.root, args.store))
    else:
        print("已校验文件数", verify(args.manifest, getattr(args, "destination", None)))


if __name__ == "__main__":
    main()
