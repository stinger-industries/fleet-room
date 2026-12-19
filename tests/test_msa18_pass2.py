import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fleet_room  # noqa: E402


class Msa18Pass2Tests(unittest.TestCase):
    def test_tools_md_uses_absolute_script_path(self):
        md = fleet_room.default_tools_md()
        script = str(Path(fleet_room.__file__).resolve())
        self.assertIn(script, md)
        self.assertNotIn("python fleet_room.py", md)

    def test_pid_matches_fails_closed_when_start_time_unreadable(self):
        with mock.patch.object(fleet_room, "pid_alive", return_value=True), \
             mock.patch.object(fleet_room, "process_start_time", return_value=None):
            self.assertFalse(fleet_room.pid_matches(12345, expected_start_time=999))

    def test_pid_matches_darwin_reads_ps_lstart(self):
        fake = mock.Mock(returncode=0, stdout="Sat Dec 19 12:00:00 2026\n")
        with mock.patch.object(fleet_room.sys, "platform", "darwin"), \
             mock.patch.object(fleet_room, "IS_WINDOWS", False), \
             mock.patch.object(fleet_room.subprocess, "run", return_value=fake) as run_mock:
            t1 = fleet_room.process_start_time(4242)
            t2 = fleet_room.process_start_time(4242)
            self.assertIsInstance(t1, int)
            self.assertEqual(t1, t2)
            run_mock.assert_called()

    def test_update_meta_merges_fields_and_preserves_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp)
            fleet_room.write_json(jdir / "meta.json", {
                "state": "running",
                "runner_pid": 111,
                "runner_start_time": 222,
                "pid": None,
            })
            fleet_room.update_meta(jdir, pid=333, pid_start_time=444)
            m = fleet_room.read_json(jdir / "meta.json")
            self.assertEqual(m["runner_pid"], 111)
            self.assertEqual(m["pid"], 333)
            fleet_room.update_meta(jdir, preserve_stopped=False, state="stopped", ended="now")
            fleet_room.update_meta(jdir, state="done", ended="later", exit_code=0, started="t0")
            m2 = fleet_room.read_json(jdir / "meta.json")
            self.assertEqual(m2["state"], "stopped")
            self.assertEqual(m2["ended"], "now")
            self.assertEqual(m2["started"], "t0")


if __name__ == "__main__":
    unittest.main()
