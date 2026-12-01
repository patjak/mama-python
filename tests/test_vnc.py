import io
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import config
from mama import vm_mgr
from mama.cli_commands import cmd_vnc
from mama.cli_parser import setup_cli_parser
from mama.machine import Machine
from mama.repository import MachineRepository


class TestVnc(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig = (config.DB_FILE, config.MAMA_PATH, config.VNC_ENABLED, config.VNC_BASE_DISPLAY, config.MAMA_HOST)
        config.DB_FILE = str(pathlib.Path(self.temp_dir.name) / "test.db")
        config.MAMA_PATH = self.temp_dir.name
        config.VNC_ENABLED = True
        config.VNC_BASE_DISPLAY = 10
        config.MAMA_HOST = "192.168.2.1"
        MachineRepository.init_db()
        for i in range(3):
            MachineRepository.add_machine(Machine(name=f"vm{i}", mac=f"52:54:00:00:00:0{i}", os="x86_64/test-os", kernel="6.4.0"))

    def tearDown(self):
        config.DB_FILE, config.MAMA_PATH, config.VNC_ENABLED, config.VNC_BASE_DISPLAY, config.MAMA_HOST = self.orig
        self.temp_dir.cleanup()

    def test_displays_are_unique_and_stable(self):
        self.assertIsNone(MachineRepository.get_vnc_display("vm0"))
        self.assertEqual(MachineRepository.assign_vnc_display("vm0", 10), 10)
        self.assertEqual(MachineRepository.assign_vnc_display("vm1", 10), 11)
        # Asking again returns the same number
        self.assertEqual(MachineRepository.assign_vnc_display("vm0", 10), 10)
        self.assertEqual(MachineRepository.get_vnc_display("vm1"), 11)
        self.assertIsNone(MachineRepository.assign_vnc_display("missing", 10))

    def test_display_survives_machine_update_and_rename(self):
        MachineRepository.assign_vnc_display("vm0", 10)
        MachineRepository.update_machine(Machine(name="vm0", mac="52:54:00:00:00:00", os="x86_64/other"))
        self.assertEqual(MachineRepository.get_vnc_display("vm0"), 10)
        MachineRepository.rename_machine("vm0", "renamed")
        self.assertEqual(MachineRepository.get_vnc_display("renamed"), 10)

    def test_busy_ports_are_skipped_on_first_assignment(self):
        display = MachineRepository.assign_vnc_display("vm0", 10, is_usable=lambda d: d != 10)
        self.assertEqual(display, 11)

    def test_qemu_cmd_with_vnc(self):
        mach = Machine(name="vm0", mac="52:54:00:00:00:00", os="x86_64/test-os", kernel="6.4.0")
        mach.get_kernel_path = MagicMock(return_value="/tmp/k")
        cmd = vm_mgr.build_qemu_cmd(mach, pathlib.Path("/tmp/p"), pathlib.Path("/tmp/l"), vnc_display=12)
        self.assertEqual(cmd[cmd.index("-vnc") + 1], "127.0.0.1:12")
        self.assertIn("usb-tablet", cmd)
        self.assertIn("systemd.wants=getty@tty1.service", cmd[cmd.index("-append") + 1])

        cmd = vm_mgr.build_qemu_cmd(mach, pathlib.Path("/tmp/p"), pathlib.Path("/tmp/l"))
        self.assertNotIn("-vnc", cmd)
        self.assertNotIn("getty@tty1", cmd[cmd.index("-append") + 1])

    def test_qemu_cmd_aarch64_adds_display_devices(self):
        mach = Machine(name="vm0", mac="52:54:00:00:00:00", os="aarch64/test-os", kernel="6.4.0")
        mach.get_kernel_path = MagicMock(return_value="/tmp/k")
        cmd = vm_mgr.build_qemu_cmd(mach, pathlib.Path("/tmp/p"), pathlib.Path("/tmp/l"), vnc_display=12)
        self.assertIn("virtio-gpu-pci", cmd)
        self.assertIn("qemu-xhci", cmd)

    def test_own_vnc_in_vm_params(self):
        mach = Machine(name="vm0", mac="52:54:00:00:00:00", vm_params="-vnc :3")
        self.assertTrue(vm_mgr.has_own_vnc(mach))
        mach.vm_params = "-m 2048"
        self.assertFalse(vm_mgr.has_own_vnc(mach))

    def test_cmd_vnc_prints_connect_commands(self):
        mach = Machine(name="vm1", mac="52:54:00:00:00:01", os="x86_64/test-os", kernel="6.4.0")
        buf = io.StringIO()
        with patch("mama.cli_commands.select_machine", return_value=mach), \
                patch("mama.vm_mgr.is_vnc_port_free", return_value=True), \
                patch("mama.cli_commands.Util.get_user", return_value="patrik"), \
                patch.object(Machine, "get_vm_pid", return_value=1234), \
                redirect_stdout(buf):
            cmd_vnc("vm1")
        output = buf.getvalue()
        self.assertIn("display :10", output)
        self.assertIn("vncviewer -via patrik@192.168.2.1 localhost::5910", output)
        self.assertIn("ssh -N -L 5910:localhost:5910 patrik@192.168.2.1", output)

    def test_parser_vnc(self):
        args = setup_cli_parser().parse_args(["vnc", "vm1"])
        self.assertEqual(args.command, "vnc")
        self.assertEqual(args.machine, "vm1")


if __name__ == "__main__":
    unittest.main()
