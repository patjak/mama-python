import io
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import config
from mama.boot import iPXEHandler
from mama.bootinfo import generate_ipxe_menu
from mama.machine import Machine


class DummyHandler(iPXEHandler):
    """Subclass iPXEHandler without starting a full socket server for unit testing."""
    def __init__(self, path="/boot.py?mac=de:ad:be:ef:01:02", host="192.168.2.1:8080"):
        self.wfile = io.BytesIO()
        self.client_address = ("192.168.2.50", 12345)
        self.headers_sent = []
        self.response_status = None
        self.path = path
        self.headers = {"Host": host}
        self.server = MagicMock(server_port=8080)

    def send_response(self, code, message=None):
        self.response_status = code

    def send_header(self, keyword, value):
        self.headers_sent.append((keyword, value))

    def end_headers(self):
        pass

    def send_error(self, code, message=None):
        self.response_status = code

    def address_string(self):
        return "192.168.2.50"


class TestBootServer(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_file = pathlib.Path(self.temp_dir.name) / "vmlinuz-test"
        self.test_file.write_bytes(b"KERNELDATA12345")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_send_file_success(self):
        handler = DummyHandler()
        success = handler._send_file(self.test_file)

        self.assertTrue(success)
        self.assertEqual(handler.response_status, 200)
        self.assertEqual(handler.wfile.getvalue(), b"KERNELDATA12345")

    def test_send_file_client_disconnect(self):
        handler = DummyHandler()
        # Simulate BrokenPipeError when writing to wfile
        handler.wfile = MagicMock()
        handler.wfile.write.side_effect = BrokenPipeError("Broken pipe")

        success = handler._send_file(self.test_file)

        self.assertFalse(success)
        # Verify it didn't try to send a 500 header to a broken socket
        self.assertNotEqual(handler.response_status, 500)

    def test_generate_ipxe_menu_formatting(self):
        mach = MagicMock(spec=Machine)
        mach.name = "box1"
        mach.mac = "de:ad:be:ef:11:22"
        mach.os = "x86_64/os1"
        mach.get_installed_oses.return_value = ["x86_64/os1", "x86_64/os2", "x86_64/os3"]

        script = generate_ipxe_menu(mach, "192.168.2.1", 8080, timeout_secs=3)

        self.assertTrue(script.startswith("#!ipxe\n"))
        self.assertIn("set menu-timeout 3000", script)
        self.assertIn("menu Boot Menu for box1 (Auto-boot in 3s...)", script)
        self.assertIn("item --key d --default opt_default [Default] x86_64/os1", script)
        self.assertIn("item --key 1 opt_1 x86_64/os2", script)
        self.assertIn("item --key 2 opt_2 x86_64/os3", script)
        self.assertIn("item --key n opt_none NONE/NONE (Skip PXE boot)", script)
        self.assertIn("item --key b bios Exit iPXE (Boot Next Device)", script)
        self.assertIn("item --key s shell Drop to iPXE Shell", script)

        self.assertIn("choose --default opt_default --timeout ${menu-timeout} target && goto ${target} || goto opt_default", script)

        self.assertIn("chain --replace http://192.168.2.1:8080/boot.py?mac=de:ad:be:ef:11:22&os=x86_64/os1&menu=0", script)
        self.assertIn("chain --replace http://192.168.2.1:8080/boot.py?mac=de:ad:be:ef:11:22&os=x86_64/os2&menu=0", script)
        self.assertIn("chain --replace http://192.168.2.1:8080/boot.py?mac=de:ad:be:ef:11:22&os=x86_64/os3&menu=0", script)
        self.assertIn("chain --replace http://192.168.2.1:8080/boot.py?mac=de:ad:be:ef:11:22&os=NONE/NONE&menu=0", script)

    @patch("mama.machine.Machine.find_by_mac")
    @patch("mama.machine.Machine.set_state_by_mac")
    def test_do_get_returns_menu_when_multiple_oses(self, mock_set_state, mock_find):
        mach = MagicMock(spec=Machine)
        mach.name = "multi-box"
        mach.mac = "de:ad:be:ef:01:02"
        mach.os = "x86_64/claude"
        mach.get_installed_oses.return_value = ["x86_64/claude", "x86_64/tumbleweed"]
        mock_find.return_value = mach

        handler = DummyHandler(path="/boot.py?mac=de:ad:be:ef:01:02")
        handler.do_GET()

        body = handler.wfile.getvalue().decode("utf-8")
        self.assertEqual(handler.response_status, 200)
        self.assertIn("menu Boot Menu", body)
        self.assertIn("choose --default opt_default --timeout", body)
        self.assertIn("[Default] x86_64/claude", body)
        self.assertIn("x86_64/tumbleweed", body)

    @patch("mama.boot.bootinfo")
    @patch("mama.machine.Machine.find_by_mac")
    @patch("mama.machine.Machine.set_state_by_mac")
    def test_do_get_direct_boot_when_menu_zero(self, mock_set_state, mock_find, mock_bootinfo):
        mach = MagicMock(spec=Machine)
        mach.name = "multi-box"
        mach.mac = "de:ad:be:ef:01:02"
        mach.os = "x86_64/claude"
        mach.get_installed_oses.return_value = ["x86_64/claude", "x86_64/tumbleweed"]
        mock_find.return_value = mach
        mock_bootinfo.return_value = ("http://192.168.2.1:8080/kernel", "http://192.168.2.1:8080/initrd", "root=nfs:...")

        handler = DummyHandler(path="/boot.py?mac=de:ad:be:ef:01:02&menu=0")
        handler.do_GET()

        body = handler.wfile.getvalue().decode("utf-8")
        self.assertEqual(handler.response_status, 200)
        self.assertNotIn("menu Boot Menu", body)
        self.assertNotIn("choose --default", body)
        self.assertIn("kernel http://192.168.2.1:8080/kernel", body)
        self.assertIn("initrd http://192.168.2.1:8080/initrd", body)

    @patch("mama.firewall.FirewallManager.apply_for_machine")
    @patch("mama.os_mgr.Os.is_runnable", return_value=True)
    @patch("mama.boot.bootinfo")
    @patch("mama.machine.Machine.find_by_mac")
    @patch("mama.machine.Machine.set_state_by_mac")
    def test_do_get_switches_os_and_applies_firewall(self, mock_set_state, mock_find, mock_bootinfo, mock_runnable, mock_apply_fw):
        mach = MagicMock(spec=Machine)
        mach.name = "multi-box"
        mach.mac = "de:ad:be:ef:01:02"
        mach.os = "x86_64/claude"
        mach.get_installed_oses.return_value = ["x86_64/claude", "x86_64/tumbleweed"]
        mock_find.return_value = mach
        mock_bootinfo.return_value = ("http://192.168.2.1:8080/kernel", "http://192.168.2.1:8080/initrd", "root=nfs:...")

        handler = DummyHandler(path="/boot.py?mac=de:ad:be:ef:01:02&os=x86_64/tumbleweed&menu=0")
        handler.do_GET()

        mach.set.assert_called_with("os", "x86_64/tumbleweed")
        mock_apply_fw.assert_called_once_with(mach)

    @patch("mama.firewall.FirewallManager.apply_for_machine")
    @patch("mama.os_mgr.Os.is_runnable", return_value=False)
    @patch("mama.boot.bootinfo", side_effect=SystemExit(1))
    @patch("mama.machine.Machine.find_by_mac")
    @patch("mama.machine.Machine.set_state_by_mac")
    def test_do_get_selecting_none_skips_pxe(self, mock_set_state, mock_find, mock_bootinfo, mock_runnable, mock_apply_fw):
        mach = MagicMock(spec=Machine)
        mach.name = "multi-box"
        mach.mac = "de:ad:be:ef:01:02"
        mach.os = "x86_64/claude"
        mock_find.return_value = mach

        handler = DummyHandler(path="/boot.py?mac=de:ad:be:ef:01:02&os=NONE/NONE&menu=0")
        handler.do_GET()

        body = handler.wfile.getvalue().decode("utf-8")
        mach.set.assert_called_with("os", "NONE/NONE")
        self.assertIn("exit 1", body)

    @patch("mama.boot.bootinfo")
    @patch("mama.machine.Machine.find_by_mac")
    @patch("mama.machine.Machine.set_state_by_mac")
    def test_do_get_single_os_bypasses_menu_by_default(self, mock_set_state, mock_find, mock_bootinfo):
        mach = MagicMock(spec=Machine)
        mach.name = "single-box"
        mach.mac = "de:ad:be:ef:01:02"
        mach.os = "x86_64/single"
        mach.get_installed_oses.return_value = ["x86_64/single"]
        mock_find.return_value = mach
        mock_bootinfo.return_value = ("http://192.168.2.1:8080/kernel", "http://192.168.2.1:8080/initrd", "root=nfs:...")

        handler = DummyHandler(path="/boot.py?mac=de:ad:be:ef:01:02")
        handler.do_GET()

        body = handler.wfile.getvalue().decode("utf-8")
        self.assertEqual(handler.response_status, 200)
        self.assertNotIn("menu --timeout", body)
        self.assertIn("kernel http://192.168.2.1:8080/kernel", body)


if __name__ == "__main__":
    unittest.main()
