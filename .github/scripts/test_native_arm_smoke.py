"""Focused guard tests; the smoke itself exercises the real release binary."""

import importlib.util
from pathlib import Path
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location(
    "native_arm_smoke", Path(__file__).with_name("native-arm-smoke.py")
)
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


class SnapshotTests(unittest.TestCase):
    def test_detects_ignored_and_untracked_tracker_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".gitignore").write_text(".beads/\n", encoding="utf-8")
            before = smoke.snapshot(root)
            (root / ".beads").mkdir()
            (root / ".beads" / "issues.jsonl").write_text("{}\n", encoding="utf-8")
            (root / "untracked.json").write_text("[]\n", encoding="utf-8")
            changes = smoke.changed_paths(before, smoke.snapshot(root))
            self.assertIn(".beads/issues.jsonl", changes)
            self.assertIn("untracked.json", changes)

    def test_detects_same_content_replacement_and_deletion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tracker = root / "issues.json"
            tracker.write_text("[]\n", encoding="utf-8")
            before = smoke.snapshot(root)
            replacement = root / "replacement"
            replacement.write_text("[]\n", encoding="utf-8")
            replacement.replace(tracker)
            self.assertIn("issues.json", smoke.changed_paths(before, smoke.snapshot(root)))
            tracker.unlink()
            self.assertIn("issues.json", smoke.changed_paths(before, smoke.snapshot(root)))

    def test_follows_no_symlinks_and_detects_retargeting(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "state"
            root.mkdir()
            outside = Path(temporary) / "outside"
            outside.write_text("not tracker state\n", encoding="utf-8")
            link = root / "link"
            link.symlink_to(outside)
            before = smoke.snapshot(root)
            outside.write_text("not read by the snapshot\n", encoding="utf-8")
            self.assertEqual(before, smoke.snapshot(root))
            link.unlink()
            link.symlink_to("different")
            self.assertIn("link", smoke.changed_paths(before, smoke.snapshot(root)))


class BinaryTests(unittest.TestCase):
    def test_checks_native_headers_not_just_executable_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            binary = Path(temporary) / "bend"
            elf = bytearray(32)
            elf[:6] = b"\x7fELF\x02\x01"
            elf[18:20] = (183).to_bytes(2, "little")
            binary.write_bytes(elf)
            smoke.check_binary_header(binary, "linux")
            elf[18:20] = (62).to_bytes(2, "little")
            binary.write_bytes(elf)
            with self.assertRaisesRegex(RuntimeError, "ARM64"):
                smoke.check_binary_header(binary, "linux")
            binary.write_bytes(b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + bytes(24))
            smoke.check_binary_header(binary, "darwin")
            with self.assertRaisesRegex(RuntimeError, "ARM64"):
                smoke.check_binary_header(binary, "linux")


if __name__ == "__main__":
    unittest.main()
