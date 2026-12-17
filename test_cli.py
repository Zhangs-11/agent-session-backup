import subprocess
import sys
import unittest
from pathlib import Path

import agent_session_backup as tool


class Checks(unittest.TestCase):
    def test_help(self):
        out = subprocess.check_output([sys.executable, tool.__file__, "--help"])
        self.assertIn(b"--help", out)

    def test_roundtrip(self):
        import tempfile

        if "SESSION_TEST_FILE" not in tool.os.environ:
            self.skipTest("请用 SESSION_TEST_FILE 指定允许用于测试的 JSONL")
        source = Path(tool.os.environ["SESSION_TEST_FILE"])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "src").mkdir()
            tool.shutil.copyfile(source, root / "src" / source.name)
            first = tool.snapshot(root / "src", root / "backup")
            second = tool.snapshot(root / "src", root / "backup")
            self.assertNotEqual(first, second)
            self.assertEqual(len(list((root / "backup/objects").iterdir())), 1)
            self.assertEqual(tool.verify(first, root / "restored"), 1)
            self.assertEqual(
                tool.digest(root / "restored" / source.name),
                tool.digest(root / "src" / source.name),
            )
            with self.assertRaises(FileExistsError):
                tool.verify(first, root / "restored")
            obj = next((root / "backup/objects").iterdir())
            with obj.open("ab") as stream:
                stream.write(b"\n")
            with self.assertRaises(ValueError):
                tool.verify(first, root / "damaged")
            self.assertFalse((root / "damaged").exists())
