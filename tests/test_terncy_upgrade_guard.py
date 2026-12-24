"""File-only rehearsals: no HA, real instance or network access."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "tools/terncy_upgrade_guard.py"
spec = importlib.util.spec_from_file_location("terncy_guard", SCRIPT)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.cfg, self.src, self.bundle = root/"config", root/"upstream", root/"save"
        self.live = self.cfg/"custom_components/terncy"
        self.live.mkdir(parents=True)
        self.src.mkdir()
        (self.cfg/"configuration.yaml").write_text("# not copied")
        store = self.cfg/".storage"
        store.mkdir()
        (store/"canary").write_text("untouched")
        for root_, version, code in ((self.live, "1.0.60", "old+local-patch"),
                                     (self.src, "1.0.61", "new")):
            (root_/"manifest.json").write_text(json.dumps({"domain": "terncy", "version": version}))
            (root_/"switch.py").write_text(code)
        self.sha = guard.inspect(self.src)["sha256"]

    def run_guard(self, cmd, *extra):
        args = [sys.executable, str(SCRIPT), cmd, "--config", str(self.cfg)]
        if cmd != "rollback-plan":
            args.extend(["--source", str(self.src), "--expect-source", self.sha])
        if cmd != "plan":
            args.extend(["--bundle", str(self.bundle)])
        return subprocess.run([*args, *extra], capture_output=True, text=True)

    def ok(self, cmd):
        result = self.run_guard(cmd)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_prepare_dry_run_and_simulated_rollback(self):
        self.ok("plan")
        self.assertFalse(self.bundle.exists())
        self.ok("prepare")
        self.assertEqual(guard.inspect(self.bundle/"previous"), guard.inspect(self.live))
        self.assertEqual(guard.inspect(self.bundle/"candidate"), guard.inspect(self.src))
        self.assertEqual((self.live/"switch.py").read_text(), "old+local-patch")
        self.assertEqual({f.name for f in self.bundle.iterdir()}, {"previous","candidate","backup-manifest.json"})
        # Emulate the operator's offline directory swap in this TEMPORARY instance.
        old = self.temp.name + "/parked"
        self.live.rename(old)
        shutil.copytree(self.bundle/"candidate", self.live)
        cache = self.live/"__pycache__"
        cache.mkdir()
        (cache/"switch.cpython-313.pyc").write_bytes(b"local-cache")
        self.ok("rollback-plan")
        self.live.rename(self.temp.name + "/parked-new")
        shutil.copytree(self.bundle/"previous", self.live)
        self.ok("rollback-plan")
        self.assertEqual((self.live/"switch.py").read_text(), "old+local-patch")
        self.assertEqual((self.cfg/".storage/canary").read_text(), "untouched")

    def test_hash_mismatch_and_symlink_fail(self):
        self.sha = "1"*64
        self.assertNotEqual(self.run_guard("plan").returncode, 0)
        (self.src/"external").symlink_to(self.cfg/".storage")
        with self.assertRaises(ValueError):
            guard.inspect(self.src)
        self.assertFalse(self.bundle.exists())

    def test_backup_no_overwrite_no_overlap_and_tampering(self):
        dest = self.bundle
        self.bundle = self.cfg/"unsafe"
        self.assertNotEqual(self.run_guard("prepare").returncode, 0)
        self.assertFalse(self.bundle.exists())
        self.bundle = dest
        self.ok("prepare")
        self.assertNotEqual(self.run_guard("prepare").returncode, 0)
        (self.bundle/"previous/switch.py").write_text("not-original")
        self.assertNotEqual(self.run_guard("rollback-plan").returncode, 0)
        self.assertEqual((self.live/"switch.py").read_text(), "old+local-patch")

    def test_unexpected_current_version_and_after_install_edits(self):
        self.ok("prepare")
        (self.live/"switch.py").write_text("unrecorded")
        self.assertNotEqual(self.run_guard("rollback-plan").returncode, 0)
        (self.live/"manifest.json").write_text('{"domain":"terncy","version":"unrelated"}')
        self.assertNotEqual(self.run_guard("plan").returncode, 0)


if __name__ == "__main__":
    unittest.main()
