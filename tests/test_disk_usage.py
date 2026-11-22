import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import config
from mama.cli_commands import generate_machines_table
from mama.cli_parser import setup_cli_parser
from mama.machine import Machine
from mama.util import Util


class TestDiskUsage(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig_mama_path = config.MAMA_PATH
        config.MAMA_PATH = self.temp_dir.name

    def tearDown(self):
        config.MAMA_PATH = self.orig_mama_path
        self.temp_dir.cleanup()

    def test_format_size(self):
        self.assertEqual(Util.format_size(512), "512B")
        self.assertEqual(Util.format_size(1536), "1.5K")
        self.assertEqual(Util.format_size(3 * 1024 ** 3), "3.0G")

    def test_disk_usage_of_machine_and_os(self):
        mach = Machine(name="box", mac="00:11:22:33:44:55")
        os_dir = mach.get_dir() / "x86_64" / "leap"
        os_dir.mkdir(parents=True)
        (os_dir / "data").write_bytes(b"x" * 200000)

        total, complete = Util.get_disk_usage(mach.get_dir())
        self.assertTrue(complete)
        self.assertGreaterEqual(total, 200000)
        self.assertNotEqual(mach.get_disk_usage_str("x86_64/leap"), "-")
        self.assertEqual(mach.get_disk_usage_str("x86_64/missing"), "-")

    def test_disk_usage_marks_incomplete(self):
        with patch("mama.util.subprocess.run", return_value=MagicMock(stdout="4096\t/x\n", returncode=1)):
            self.assertEqual(Util.format_disk_usage(self.temp_dir.name), ">=4.0K")

    def test_list_size_column_only_when_requested(self):
        mach = Machine(name="box", mac="00:11:22:33:44:55")
        with patch("mama.cli_commands.Machine.get_all", return_value=[mach]), \
                patch("mama.cli_commands.JobQueue.get_queue_counts", return_value={}), \
                patch.object(Machine, "get_disk_usage", return_value=(1024 ** 3, True)) as mock_size:
            table = generate_machines_table(fast=True, verbose=True, show_size=True)
            self.assertIn("Size", [c.header for c in table.columns])
            mock_size.assert_called_once()

            table = generate_machines_table(fast=True, verbose=True)
            self.assertNotIn("Size", [c.header for c in table.columns])
            mock_size.assert_called_once()

    def test_list_reports_progress(self):
        machs = [Machine(name=f"box{i}", mac=f"00:11:22:33:44:5{i}") for i in range(3)]
        progress = []
        with patch("mama.cli_commands.Machine.get_all", return_value=machs), \
                patch("mama.cli_commands.JobQueue.get_queue_counts", return_value={}), \
                patch.object(Machine, "get_disk_usage", return_value=(1024 ** 3, True)):
            table = generate_machines_table(
                fast=True, verbose=True, show_size=True, on_progress=lambda d, t: progress.append((d, t))
            )
        self.assertEqual(progress, [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(table.row_count, 4)
        self.assertEqual(table.columns[1]._cells[-1], "[bold]Total[/bold]")
        self.assertEqual(table.columns[-1]._cells[-1], "[bold]3.0G[/bold]")

    def test_list_total_marks_incomplete(self):
        machs = [Machine(name=f"box{i}", mac=f"00:11:22:33:44:5{i}") for i in range(3)]
        usages = {"box0": (1024 ** 3, True), "box1": (1024 ** 3, False), "box2": None}
        with patch("mama.cli_commands.Machine.get_all", return_value=machs), \
                patch("mama.cli_commands.JobQueue.get_queue_counts", return_value={}), \
                patch.object(Machine, "get_disk_usage", autospec=True, side_effect=lambda m: usages[m.name]):
            table = generate_machines_table(fast=True, verbose=True, show_size=True)
        self.assertEqual(table.columns[-1]._cells[-1], "[bold]>=2.0G[/bold]")

    def test_info_verbose_flag(self):
        parser = setup_cli_parser()
        self.assertTrue(parser.parse_args(["info", "box", "-v"]).verbose)
        self.assertFalse(getattr(parser.parse_args(["info", "box"]), "verbose", False))


if __name__ == "__main__":
    unittest.main()
