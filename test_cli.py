from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import agent_session_backup as tool


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record, sort_keys=True) for record in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, tool.__file__, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _try_symlink(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target)
        return True
    except OSError:
        return False


class AgentSessionBackupTests(unittest.TestCase):
    def test_help_and_version(self) -> None:
        help_res = _run_cli("--help")
        self.assertEqual(help_res.returncode, 0)
        for sub in ("save", "list", "diff", "verify", "restore"):
            self.assertIn(sub, help_res.stdout)

        ver_res = _run_cli("--version")
        self.assertEqual(ver_res.returncode, 0)
        self.assertIn(tool.__version__, ver_res.stdout)

    def test_full_lifecycle_dedup_list_diff_verify_restore(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "sessions"
            store = root / "backup"

            _write_jsonl(
                src / "project-a" / "s1.jsonl",
                [{"role": "user", "text": "hello"}],
            )
            _write_jsonl(
                src / "project-a" / "s2.jsonl",
                [{"role": "user", "text": "keep unchanged"}],
            )
            _write_jsonl(
                src / "project-b" / "s3.jsonl",
                [{"role": "user", "text": "will be removed"}],
            )
            # Non-JSONL files should be ignored
            (src / "notes.txt").write_text("ignore me\n", encoding="utf-8")
            # Symlinked JSONL should be ignored
            _try_symlink(src / "link.jsonl", src / "project-a" / "s1.jsonl")

            # 1) Initial save (backwards-compatible snapshot() returns Path)
            first_manifest = tool.snapshot(src, store)
            self.assertIsInstance(first_manifest, Path)
            self.assertTrue(first_manifest.is_file())
            manifest_data = json.loads(first_manifest.read_text(encoding="utf-8"))
            self.assertEqual(
                sorted(manifest_data.keys()),
                ["project-a/s1.jsonl", "project-a/s2.jsonl", "project-b/s3.jsonl"],
            )
            self.assertEqual(len(list((store / "objects").iterdir())), 3)

            # 2) Incremental save with no changes: 0 new objects, 3 reused
            second_res = tool.snapshot_with_stats(src, store)
            self.assertNotEqual(first_manifest, second_res.manifest)
            self.assertEqual(second_res.files, 3)
            self.assertEqual(second_res.new_objects, 0)
            self.assertEqual(second_res.reused_objects, 3)
            self.assertEqual(second_res.new_bytes, 0)
            self.assertEqual(len(list((store / "objects").iterdir())), 3)

            # 3) Modify s1, delete s3, add s4 -> third save
            _write_jsonl(
                src / "project-a" / "s1.jsonl",
                [
                    {"role": "user", "text": "hello"},
                    {"role": "assistant", "text": "updated"},
                ],
            )
            (src / "project-b" / "s3.jsonl").unlink()
            _write_jsonl(
                src / "project-c" / "s4.jsonl",
                [{"role": "user", "text": "brand new"}],
            )
            third_res = tool.snapshot_with_stats(src, store)
            self.assertEqual(third_res.files, 3)
            self.assertEqual(third_res.new_objects, 2)
            self.assertEqual(third_res.reused_objects, 1)
            self.assertEqual(len(list((store / "objects").iterdir())), 5)

            # 4) list (oldest first and newest first)
            listing = tool.list_snapshots(store)
            self.assertEqual(listing["snapshot_count"], 3)
            self.assertEqual(listing["store_objects"], 5)
            snaps = listing["snapshots"]
            self.assertIsInstance(snaps, list)
            self.assertEqual(snaps[0]["path"], str(first_manifest))
            self.assertEqual(snaps[-1]["path"], str(third_res.manifest))

            rev_listing = tool.list_snapshots(store, reverse=True)
            self.assertEqual(rev_listing["snapshots"][0]["path"], str(third_res.manifest))

            # 5) diff between first and third manifest
            diff = tool.diff_manifests(first_manifest, third_res.manifest)
            self.assertEqual(diff["added"], ["project-c/s4.jsonl"])
            self.assertEqual(diff["modified"], ["project-a/s1.jsonl"])
            self.assertEqual(diff["removed"], ["project-b/s3.jsonl"])
            self.assertEqual(diff["unchanged"], ["project-a/s2.jsonl"])
            self.assertEqual(
                diff["counts"],
                {"added": 1, "modified": 1, "removed": 1, "unchanged": 1},
            )

            # 6) verify: exact manifest, store latest, and store --all
            self.assertEqual(tool.verify(first_manifest), 3)
            self.assertEqual(tool.verify(store), 3)
            all_res = tool.verify_store(store, verify_all=True)
            self.assertEqual(all_res["snapshot_count"], 3)
            self.assertEqual(all_res["total_entries"], 9)
            self.assertEqual(all_res["unique_objects"], 5)

            # 7) restore from first manifest -> exact bytes + POSIX 0o700/0o600 perms
            restored_first = root / "restored-first"
            self.assertEqual(tool.verify(first_manifest, restored_first), 3)
            self.assertTrue((restored_first / "project-b" / "s3.jsonl").is_file())
            self.assertFalse((restored_first / "notes.txt").exists())
            self.assertFalse((restored_first / "link.jsonl").exists())
            self.assertEqual(
                tool.digest(restored_first / "project-a" / "s2.jsonl"),
                tool.digest(src / "project-a" / "s2.jsonl"),
            )
            if tool.IS_POSIX:
                self.assertEqual(stat.S_IMODE(restored_first.stat().st_mode), 0o700)
                self.assertEqual(
                    stat.S_IMODE((restored_first / "project-a").stat().st_mode), 0o700
                )
                self.assertEqual(
                    stat.S_IMODE(
                        (restored_first / "project-a" / "s1.jsonl").stat().st_mode
                    ),
                    0o600,
                )

            # 8) restore from store directory -> restores latest (third) snapshot
            restored_latest = root / "restored-latest"
            self.assertEqual(tool.verify(store, restored_latest), 3)
            self.assertTrue((restored_latest / "project-c" / "s4.jsonl").is_file())
            self.assertFalse((restored_latest / "project-b" / "s3.jsonl").exists())
            self.assertEqual(
                tool.digest(restored_latest / "project-a" / "s1.jsonl"),
                tool.digest(src / "project-a" / "s1.jsonl"),
            )

            # 9) restore refuses existing destination and keeps its contents intact
            sentinel = restored_first / "keep.txt"
            sentinel.write_text("do not delete", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                tool.verify(first_manifest, restored_first)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do not delete")

    def test_overlapping_and_empty_directories_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "src"
            _write_jsonl(src / "s1.jsonl", [{"ok": True}])

            with self.assertRaises(ValueError):
                tool.snapshot(src, src)
            with self.assertRaises(ValueError):
                tool.snapshot(src, src / "nested-store")
            with self.assertRaises(ValueError):
                tool.snapshot(src, root)

            empty = root / "empty"
            empty.mkdir()
            (empty / "readme.md").write_text("not jsonl\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                tool.snapshot(empty, root / "store-empty")

    def test_store_permissions_enforced_on_posix(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "src"
            _write_jsonl(src / "s1.jsonl", [{"ok": True}])
            store = root / "loose-store"
            store.mkdir(mode=0o755)
            if tool.IS_POSIX:
                store.chmod(0o755)
                with self.assertRaises(PermissionError):
                    tool.snapshot(src, store)
                store.chmod(0o700)
                manifest = tool.snapshot(src, store)
                self.assertTrue(manifest.is_file())
                # Loose objects dir also rejected
                (store / "objects").chmod(0o755)
                with self.assertRaises(PermissionError):
                    tool.snapshot(src, store)
            else:
                # On non-POSIX (e.g. Windows), snapshot works cleanly without POSIX getuid
                manifest = tool.snapshot(src, store)
                self.assertTrue(manifest.is_file())

    def test_manifest_validation_rejects_traversal_and_malformed_entries(self) -> None:
        valid_hash = "a" * 64
        bad_payloads = [
            {"../escape.jsonl": valid_hash},
            {"sub/../escape.jsonl": valid_hash},
            {"/abs/path.jsonl": valid_hash},
            {"sub\\escape.jsonl": valid_hash},
            {"C:escape.jsonl": valid_hash},
            {"./dot.jsonl": valid_hash},
            {"notes.txt": valid_hash},
            {".jsonl": valid_hash},
            {"good.jsonl": "not-a-sha256"},
            {"good.jsonl": "A" * 64},
            {"good.jsonl": 123},
            {},
            ["not", "a", "dict"],
        ]
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / "store"
            (store / "objects").mkdir(parents=True)
            for idx, payload in enumerate(bad_payloads):
                manifest = store / f"bad-{idx}.json"
                manifest.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Payload should fail: {payload}"):
                    tool.verify(manifest)

            bad_json = store / "corrupt.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ValueError):
                tool.verify(bad_json)

    def test_symlinked_objects_and_corrupted_blob_and_partial_restore_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "src"
            store = root / "store"
            _write_jsonl(src / "a.jsonl", [{"seq": 1}])
            _write_jsonl(src / "b.jsonl", [{"seq": 2}])

            manifest = tool.snapshot(src, store)

            # Simulate mid-copy failure during restore -> partial destination must be cleaned up
            partial_dest = root / "partial-dest"
            real_copy = shutil.copyfileobj
            calls = {"count": 0}

            def flaky_copy(src_f, dst_f):
                calls["count"] += 1
                if calls["count"] == 2:
                    raise OSError(errno.ENOSPC, "Simulated disk full")
                return real_copy(src_f, dst_f)

            with mock.patch.object(tool.shutil, "copyfileobj", side_effect=flaky_copy):
                with self.assertRaises(OSError):
                    tool.verify(manifest, partial_dest)
            self.assertFalse(partial_dest.exists())

            # Corrupt an object -> verify & restore fail without creating destination
            blobs = sorted((store / "objects").iterdir())
            target_blob = blobs[0]
            with target_blob.open("ab") as stream:
                stream.write(b"\n")
            damaged_dest = root / "damaged-dest"
            with self.assertRaises(ValueError):
                tool.verify(manifest, damaged_dest)
            self.assertFalse(damaged_dest.exists())
            with self.assertRaises(ValueError):
                tool.verify_store(store, verify_all=True)

            # Symlinked object rejected
            fake_target = root / "outside.jsonl"
            fake_target.write_text('{"x": 1}\n', encoding="utf-8")
            target_blob.unlink()
            if _try_symlink(target_blob, fake_target):
                with self.assertRaises(ValueError):
                    tool.verify(manifest)
            else:
                target_blob.write_text('{"x": 1}\n', encoding="utf-8")
                with mock.patch.object(Path, "is_symlink", return_value=True):
                    with self.assertRaises(ValueError):
                        tool.verify(manifest)

    def test_concurrent_hardlink_and_unsupported_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "src"
            store = root / "store"
            _write_jsonl(src / "s1.jsonl", [{"msg": "concurrent"}])

            # 1) os.link races with another writer that wrote the same valid object
            real_link = os.link

            def racing_valid_link(src_p: Path, dst_p: Path) -> None:
                if Path(dst_p).parent.name == "objects":
                    shutil.copyfile(src_p, dst_p)
                    raise FileExistsError("already created concurrently")
                real_link(src_p, dst_p)

            with mock.patch.object(tool.os, "link", side_effect=racing_valid_link):
                res = tool.snapshot_with_stats(src, store)
            self.assertEqual(res.files, 1)
            self.assertEqual(res.new_objects, 0)
            self.assertEqual(res.reused_objects, 1)

            # 2) os.link races with a corrupted existing target -> ValueError
            store2 = root / "store2"

            def racing_corrupt_link(src_p: Path, dst_p: Path) -> None:
                if Path(dst_p).parent.name == "objects":
                    Path(dst_p).write_bytes(b"corrupted")
                    raise FileExistsError("corrupted race")
                real_link(src_p, dst_p)

            with mock.patch.object(tool.os, "link", side_effect=racing_corrupt_link):
                with self.assertRaises(ValueError):
                    tool.snapshot_with_stats(src, store2)

            # 3) Unsupported filesystem -> clear OSError mentioning hard links
            store3 = root / "store3"
            unsupported_errno = getattr(errno, "EOPNOTSUPP", errno.EPERM)
            with mock.patch.object(
                tool.os,
                "link",
                side_effect=OSError(unsupported_errno, "Not supported"),
            ):
                with self.assertRaises(OSError) as ctx:
                    tool.snapshot_with_stats(src, store3)
            self.assertIn("hard link", str(ctx.exception).lower())

    def test_changing_source_file_retry_and_skip_changing(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "src"
            store = root / "store"
            _write_jsonl(src / "stable.jsonl", [{"ok": 1}])
            _write_jsonl(src / "active.jsonl", [{"ok": 2}])

            real_copy_if_stable = tool._copy_if_stable

            # 1) Transient change on attempt 1, stable on attempt 2 -> succeeds
            seen_active = {"calls": 0}

            def transient_change(path: Path, temp: Path):
                if path.name == "active.jsonl":
                    seen_active["calls"] += 1
                    if seen_active["calls"] == 1:
                        return None
                return real_copy_if_stable(path, temp)

            with mock.patch.object(
                tool, "_copy_if_stable", side_effect=transient_change
            ):
                res = tool.snapshot_with_stats(src, store, retry_delay=0.0)
            self.assertEqual(res.files, 2)
            self.assertEqual(res.skipped, ())
            self.assertEqual(seen_active["calls"], 2)

            # 2) Persistent change: default fails fast, --skip-changing skips active.jsonl
            def persistent_change(path: Path, temp: Path):
                if path.name == "active.jsonl":
                    return None
                return real_copy_if_stable(path, temp)

            with mock.patch.object(
                tool, "_copy_if_stable", side_effect=persistent_change
            ):
                with self.assertRaises(RuntimeError):
                    tool.snapshot_with_stats(src, store, skip_changing=False, retry_delay=0.0)

                skipped_res = tool.snapshot_with_stats(
                    src, store, skip_changing=True, retry_delay=0.0
                )
            self.assertEqual(skipped_res.files, 1)
            self.assertEqual(skipped_res.skipped, ("active.jsonl",))

            # 3) All files changing even with --skip-changing -> RuntimeError
            with mock.patch.object(tool, "_copy_if_stable", return_value=None):
                with self.assertRaises(RuntimeError):
                    tool.snapshot_with_stats(src, store, skip_changing=True, retry_delay=0.0)

    def test_cli_json_subcommands_and_friendly_errors(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "src"
            store = root / "store"
            _write_jsonl(src / "chat.jsonl", [{"turn": 1}])

            # save --json
            r1 = _run_cli("save", str(src), str(store), "--json")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            d1 = json.loads(r1.stdout)
            self.assertEqual(d1["command"], "save")
            self.assertEqual(d1["files"], 1)
            self.assertEqual(d1["new_objects"], 1)
            m1 = d1["manifest"]

            # modify and save again
            _write_jsonl(src / "chat.jsonl", [{"turn": 1}, {"turn": 2}])
            _write_jsonl(src / "extra.jsonl", [{"turn": 3}])
            r2 = _run_cli("save", str(src), str(store), "--json")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            d2 = json.loads(r2.stdout)
            m2 = d2["manifest"]

            # list --json
            rl = _run_cli("list", str(store), "--json")
            self.assertEqual(rl.returncode, 0, rl.stderr)
            dl = json.loads(rl.stdout)
            self.assertEqual(dl["snapshot_count"], 2)

            # diff --json
            rd = _run_cli("diff", m1, m2, "--json")
            self.assertEqual(rd.returncode, 0, rd.stderr)
            dd = json.loads(rd.stdout)
            self.assertEqual(dd["added"], ["extra.jsonl"])
            self.assertEqual(dd["modified"], ["chat.jsonl"])

            # verify store --all --json
            rv = _run_cli("verify", str(store), "--all", "--json")
            self.assertEqual(rv.returncode, 0, rv.stderr)
            dv = json.loads(rv.stdout)
            self.assertTrue(dv["ok"])
            self.assertEqual(dv["snapshot_count"], 2)

            # verify --all on single manifest -> friendly error, no traceback
            rv_bad = _run_cli("verify", m1, "--all")
            self.assertEqual(rv_bad.returncode, 1)
            self.assertTrue(rv_bad.stderr.startswith("Error:"))
            self.assertNotIn("Traceback", rv_bad.stderr)

            # restore --json
            dest = root / "out"
            rr = _run_cli("restore", str(store), str(dest), "--json")
            self.assertEqual(rr.returncode, 0, rr.stderr)
            dr = json.loads(rr.stdout)
            self.assertEqual(dr["files"], 2)
            self.assertTrue((dest / "extra.jsonl").is_file())

            # restore onto existing dest -> friendly error, no traceback
            rr_bad = _run_cli("restore", str(store), str(dest))
            self.assertEqual(rr_bad.returncode, 1)
            self.assertTrue(rr_bad.stderr.startswith("Error:"))
            self.assertNotIn("Traceback", rr_bad.stderr)


if __name__ == "__main__":
    unittest.main()
