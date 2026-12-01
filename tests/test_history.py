from __future__ import annotations

import pathlib
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import config
from mama.cli_commands import cmd_history
from mama.cli_parser import setup_cli_parser
from mama.machine import Machine
from mama.repository import MachineRepository


class TestHistory(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = pathlib.Path(self.temp_dir.name) / "test.db"
        self.orig_db = config.DB_FILE
        self.orig_mama_path = config.MAMA_PATH
        config.DB_FILE = str(self.db_file)
        config.MAMA_PATH = self.temp_dir.name
        MachineRepository.init_db()

        # Add dummy machines
        self.m1 = Machine(name="m1", mac="00:11:22:33:44:55", os="x86_64/os-a", start_timeout=240)
        self.m2 = Machine(name="m2", mac="00:11:22:33:44:66", os="x86_64/os-b", start_timeout=240)
        MachineRepository.add_machine(self.m1)
        MachineRepository.add_machine(self.m2)

    def tearDown(self):
        config.DB_FILE = self.orig_db
        config.MAMA_PATH = self.orig_mama_path
        self.temp_dir.cleanup()

    def _seed_history(self):
        now = int(time.time())
        # m1 on os-a: 3 samples of 40s
        for i in range(3):
            MachineRepository.record_start_time("m1", "x86_64/os-a", "bm", 40, start_time=now - (i * 100))
        # m1 on os-b: 2 samples of 60s
        for i in range(2):
            MachineRepository.record_start_time("m1", "x86_64/os-b", "bm", 60, start_time=now - (i * 100))
        # m2 on os-a: 3 samples of 80s
        for i in range(3):
            MachineRepository.record_start_time("m2", "x86_64/os-a", "bm", 80, start_time=now - (i * 100))

    def test_calculated_timeout_and_clear_for_specific_os(self):
        self._seed_history()

        # m1 on os-a should have calculated timeout: 40 * 1.5 = 60s
        timeout_before = MachineRepository.get_calculated_start_timeout("m1", "x86_64/os-a", "bm", default_timeout=240)
        self.assertEqual(timeout_before, 60)

        # Clear m1 on os-a
        deleted = MachineRepository.clear_boot_history("m1", os_name="x86_64/os-a")
        self.assertEqual(deleted, 3)

        # Now m1 on os-a should revert to default 240
        timeout_after = MachineRepository.get_calculated_start_timeout("m1", "x86_64/os-a", "bm", default_timeout=240)
        self.assertEqual(timeout_after, 240)

        # m2 on os-a should still have its calculated timeout: 80 * 1.5 = 120s
        timeout_m2 = MachineRepository.get_calculated_start_timeout("m2", "x86_64/os-a", "bm", default_timeout=240)
        self.assertEqual(timeout_m2, 120)

        # m1 on os-b should still have its 2 records
        records_m1_os_b = MachineRepository.get_boot_history("m1", os_name="x86_64/os-b")
        self.assertEqual(len(records_m1_os_b), 2)

    def test_calculated_timeout_ignores_short_starts(self):
        now = int(time.time())
        # Normal boots of ~100s plus two starts of an already running machine
        for i, duration in enumerate([100, 5, 110, 90, 3, 100]):
            MachineRepository.record_start_time("m1", "x86_64/os-a", "bm", duration, start_time=now - (i * 100))

        # Average of the normal boots is 100s -> 150s; the short ones are ignored
        timeout = MachineRepository.get_calculated_start_timeout("m1", "x86_64/os-a", "bm", default_timeout=240)
        self.assertEqual(timeout, 150)

    def test_start_keeps_machine_timeout_as_fallback_for_other_oses(self):
        now = int(time.time())
        for i in range(3):
            MachineRepository.record_start_time("m1", "x86_64/os-a", "bm", 40, start_time=now - 1000 - (i * 100))

        mach = Machine.from_dict(dict(self.m1.to_dict(), os="x86_64/os-a", kernel="6.4.0"))
        with patch.object(Machine, "lock", return_value=MagicMock()), \
                patch.object(Machine, "get_state", return_value="offline"), \
                patch.object(Machine, "set_state"), \
                patch.object(Machine, "wait_for_resources", return_value=True), \
                patch.object(Machine, "wait_for_state", return_value=True), \
                patch("mama.machine.Os.is_runnable", return_value=True), \
                patch("mama.firewall.FirewallManager.apply_for_machine"):
            self.assertTrue(mach.start())

        # The learned 60s stays with os-a; the machine default is untouched
        self.assertEqual(Machine.from_dict(MachineRepository.get_by_name("m1")).start_timeout, 240)
        self.assertEqual(MachineRepository.get_calculated_start_timeout("m1", "x86_64/os-a", "bm", 240), 60)
        self.assertEqual(MachineRepository.get_calculated_start_timeout("m1", "NONE/NONE", "bm", 240), 240)

    def test_clear_all_os_for_machine(self):
        self._seed_history()

        # Clear all records for m1
        deleted = MachineRepository.clear_boot_history("m1")
        self.assertEqual(deleted, 5)  # 3 from os-a + 2 from os-b

        records_m1 = MachineRepository.get_boot_history("m1")
        self.assertEqual(len(records_m1), 0)

        # m2 should be untouched
        records_m2 = MachineRepository.get_boot_history("m2")
        self.assertEqual(len(records_m2), 3)

    def test_clear_os_across_all_machines(self):
        self._seed_history()

        deleted = MachineRepository.clear_boot_history(None, os_name="x86_64/os-a")
        self.assertEqual(deleted, 6)  # 3 from m1 + 3 from m2

        records_os_a = MachineRepository.get_boot_history(None, os_name="x86_64/os-a")
        self.assertEqual(len(records_os_a), 0)

        # os-b should remain
        records_os_b = MachineRepository.get_boot_history(None, os_name="x86_64/os-b")
        self.assertEqual(len(records_os_b), 2)

    def test_cmd_history_clear_cli(self):
        self._seed_history()

        with patch("mama.cli_commands.out") as mock_out:
            cmd_history("m1", clear=True, os_name="x86_64/os-a")
            mock_out.assert_called_with("Cleared 3 boot history record(s) for machine 'm1' and OS 'x86_64/os-a'.")

        with patch("mama.cli_commands.out") as mock_out:
            cmd_history("m1", clear=True)
            mock_out.assert_called_with("Cleared 2 boot history record(s) for machine 'm1'.")

        with patch("mama.cli_commands.out") as mock_out:
            cmd_history(clear=True)
            mock_out.assert_called_with("Cleared 3 boot history record(s) for all machines and OSes.")

    def test_cli_parser_history_flags(self):
        parser = setup_cli_parser()

        args = parser.parse_args(["history", "m1", "--clear", "--os", "x86_64/leap"])
        self.assertEqual(args.command, "history")
        self.assertEqual(args.machine, "m1")
        self.assertTrue(args.clear)
        self.assertEqual(args.os_name, "x86_64/leap")

        args2 = parser.parse_args(["history", "--clear"])
        self.assertEqual(args2.command, "history")
        self.assertFalse(args2.machine)
        self.assertTrue(args2.clear)
        self.assertIsNone(args2.os_name)


if __name__ == "__main__":
    unittest.main()
