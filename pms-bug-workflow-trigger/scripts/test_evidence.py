"""使用临时文件验证附件选择范围，不访问真实工作目录。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import evidence
import pmslib


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"evidence")
        return path

    def test_scope(self):
        expected = [self.make(name) for name in (
            "BUG-123-修复.md", "screenshots/修复_bug123.PNG", "reports/PMS_123/复测.mp4",
            "bug-123/screenshots/验证.webp", "bug-123/record.md")]
        for other in ("other/bug-123.png", "bug-1234.png", "test123.mp4", "bug-123.txt",
                      ".bug-123.png", ".private/bug-123.md", "docs/bug-999/记录.md",
                      "docs/README.md", "debug-123.jpg", "bug-123/.secret.png",
                      "bug-123/bug-999.md", "bug-123-bug-999.webm"):
            self.make(other)
        self.assertCountEqual(evidence.collect(123, [], self.root), expected)
        self.assertEqual(evidence.collect(123, [], None), [])

    def test_explicit_and_duplicates(self):
        first = self.make("日志.txt")
        second = self.make("bug-123.md")
        (self.root / "bug-123-copy.md").hardlink_to(second)
        self.assertEqual(evidence.collect(123, [str(first), str(second), str(first)], self.root),
                         [first, second])
        self.assertEqual(first.read_bytes(), b"evidence")
        for name in ("missing", "."):
            with self.assertRaises(pmslib.PmsError):
                evidence.collect(123, [str(self.root / name)], None)

    def test_symlinks_and_home(self):
        path = self.make("private/other.md")
        (self.root / "bug-123.md").symlink_to(path)
        (self.root / "bug-123").symlink_to(path.parent, target_is_directory=True)
        self.assertEqual(evidence.collect(123, [], self.root), [])
        self.assertEqual(evidence.collect(123, [], self.root / "bug-123"), [])
        self.make("bug-123.png")
        with patch.object(Path, "home", return_value=self.root):
            self.assertEqual(evidence.collect(123, [], self.root), [])


if __name__ == "__main__":
    unittest.main()
