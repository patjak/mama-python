import io
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import bmc
from mama import config
from mama.cli_commands import cmd_bmc
from mama.cli_parser import setup_cli_parser
from mama.dhcp import DnsmasqManager
from mama.firewall import FirewallManager
from mama.machine import Machine
from mama.repository import MachineRepository


class FakeForwardPorts:
    """firewall-cmd stand-in that only knows one zone's permanent forward-ports."""

    def __init__(self, zone="public", ports=None):
        self.zone = zone
        self.ports = list(ports or [])

    def __call__(self, args):
        if args == ["--get-zone-of-interface=ens18"]:
            return 0, self.zone, ""
        assert args[:2] == ["--permanent", f"--zone={self.zone}"], args
        opt, _, val = args[2].partition("=")
        if opt == "--list-forward-ports":
            return 0, "\n".join(self.ports), ""
        if opt == "--add-forward-port":
            self.ports.append(val)
            return 0, "", ""
        if opt == "--remove-forward-port":
            self.ports.remove(val)
            return 0, "", ""
        raise AssertionError(f"unhandled firewall-cmd args: {args}")


class TestBmc(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig = (
            config.DB_FILE, config.MAMA_PATH, config.BMC_BASE_PORT, config.BMC_PUBLIC_HOST,
            config.DNSMASQ_LEASES_FILE, config.DNSMASQ_CONF_PATH,
        )
        config.DB_FILE = str(pathlib.Path(self.temp_dir.name) / "test.db")
        config.MAMA_PATH = self.temp_dir.name
        config.BMC_BASE_PORT = 8443
        config.BMC_PUBLIC_HOST = ""
        config.DNSMASQ_LEASES_FILE = str(pathlib.Path(self.temp_dir.name) / "dnsmasq.leases")
        config.DNSMASQ_CONF_PATH = str(pathlib.Path(self.temp_dir.name) / "mama.conf")
        MachineRepository.init_db()
        MachineRepository.add_machine(Machine(name="ws", mac="52:54:00:00:00:01", ip="192.168.5.150"))
        MachineRepository.add_machine(Machine(name="other", mac="52:54:00:00:00:02"))
        self.route = patch("mama.net_mgr.get_default_route", return_value=("ens18", "192.168.1.120"))
        self.route.start()

    def tearDown(self):
        self.route.stop()
        (
            config.DB_FILE, config.MAMA_PATH, config.BMC_BASE_PORT, config.BMC_PUBLIC_HOST,
            config.DNSMASQ_LEASES_FILE, config.DNSMASQ_CONF_PATH,
        ) = self.orig
        self.temp_dir.cleanup()

    def test_ports_are_stable_and_reused(self):
        self.assertEqual(MachineRepository.add_bmc("kvm1", "aa:00:00:00:00:01", "192.168.5.101", 8443), 8443)
        self.assertEqual(MachineRepository.add_bmc("kvm2", "aa:00:00:00:00:02", "192.168.5.102", 8443), 8444)
        self.assertEqual(MachineRepository.add_bmc("kvm3", "aa:00:00:00:00:03", "192.168.5.103", 8443), 8445)
        # Removing one BMC doesn't move the others; the freed port is handed out next
        MachineRepository.delete_bmc("kvm2")
        self.assertEqual(MachineRepository.get_bmc("kvm3")["port"], 8445)
        self.assertEqual(MachineRepository.add_bmc("kvm4", "aa:00:00:00:00:04", "192.168.5.104", 8443), 8444)

    def test_link_survives_machine_update_and_delete_unlinks(self):
        MachineRepository.add_bmc("kvm1", "aa:00:00:00:00:01", "192.168.5.101", 8443)
        mach = Machine.from_dict(MachineRepository.get_by_name("ws"))
        mach.set("bmc", "kvm1")
        MachineRepository.update_machine(Machine(name="ws", mac="52:54:00:00:00:01", os="x86_64/x"))
        self.assertEqual(MachineRepository.get_machine_bmc("ws")["name"], "kvm1")
        self.assertEqual(mach.get("bmc"), "kvm1")
        self.assertEqual(MachineRepository.get_bmc_links(), {"ws": "kvm1"})

        MachineRepository.delete_bmc("kvm1")
        self.assertIsNone(MachineRepository.get_machine_bmc("ws"))
        self.assertEqual(MachineRepository.get_bmc_links(), {})

    def test_set_unknown_bmc_is_refused(self):
        mach = Machine.from_dict(MachineRepository.get_by_name("ws"))
        with patch.object(Machine, "error") as mock_error:
            mach.set("bmc", "missing")
        mock_error.assert_called_once()
        self.assertIsNone(MachineRepository.get_machine_bmc("ws"))

    def test_bmc_ip_in_commands(self):
        MachineRepository.add_bmc("kvm1", "aa:00:00:00:00:01", "192.168.5.101", 8443)
        MachineRepository.set_machine_bmc("ws", "kvm1")
        mach = Machine.from_dict(MachineRepository.get_by_name("ws"))
        cmd = mach._preprocess_cmd("$MAMA_PATH/scripts/pikvm-power.sh $BMC_IP power short")
        self.assertEqual(cmd, f"{config.MAMA_PATH}/scripts/pikvm-power.sh 192.168.5.101 power short")

    def test_urls(self):
        b = {"name": "kvm1", "ip": "192.168.5.101", "port": 8444, "web_port": 443}
        self.assertEqual(bmc.web_url(b), "https://192.168.1.120:8444")
        self.assertEqual(bmc.local_url(b), "https://192.168.5.101")
        config.BMC_PUBLIC_HOST = "mama.lab"
        self.assertEqual(bmc.web_url(dict(b, web_port=80)), "http://mama.lab:8444")

    def test_dhcp_reservation(self):
        MachineRepository.add_bmc("kvm1", "AA:00:00:00:00:01".lower(), "192.168.5.101", 8443)
        conf = DnsmasqManager.generate_config()
        self.assertIn("dhcp-host=aa:00:00:00:00:01,192.168.5.101,kvm1", conf)

    def test_forwards_reconciled_without_touching_other_forwards(self):
        MachineRepository.add_bmc("kvm1", "aa:00:00:00:00:01", "192.168.5.101", 8443)
        MachineRepository.add_bmc("kvm2", "aa:00:00:00:00:02", "192.168.5.102", 8443, web_port=80)
        fake = FakeForwardPorts(ports=[
            "port=2222:proto=tcp:toport=22:toaddr=192.168.5.9",       # set up by hand
            "port=8443:proto=tcp:toport=443:toaddr=192.168.2.103",    # stale, from the old network
        ])
        with patch.object(FirewallManager, "run_cmd", side_effect=fake):
            self.assertEqual(FirewallManager._sync_bmc_forwards(), (True, True))
            self.assertEqual(sorted(fake.ports), sorted([
                "port=2222:proto=tcp:toport=22:toaddr=192.168.5.9",
                "port=8443:proto=tcp:toport=443:toaddr=192.168.5.101",
                "port=8444:proto=tcp:toport=80:toaddr=192.168.5.102",
            ]))
            # Nothing to do the second time
            self.assertEqual(FirewallManager._sync_bmc_forwards(), (True, False))

    @patch("mama.cli_commands.sync_firewall", return_value=True)
    @patch("mama.cli_commands.Util.is_root", return_value=False)
    def test_cmd_bmc_add_and_lookup(self, _root, mock_sync):
        buf = io.StringIO()
        with redirect_stdout(buf), patch("mama.cli_commands.out"):
            cmd_bmc(["add", "kvm1", "AA-00-00-00-00-01"])
        mock_sync.assert_called_once()
        b = MachineRepository.get_bmc("kvm1")
        self.assertEqual(b["mac"], "aa:00:00:00:00:01")
        self.assertEqual(b["port"], 8443)
        # The machine's IP is taken, so the BMC gets a different one
        self.assertTrue(b["ip"])
        self.assertNotEqual(b["ip"], "192.168.5.150")
        self.assertIn("https://192.168.1.120:8443", buf.getvalue())

        MachineRepository.set_machine_bmc("ws", "kvm1")
        buf = io.StringIO()
        with redirect_stdout(buf):
            cmd_bmc(["ws"])
        self.assertIn("BMC 'kvm1'", buf.getvalue())
        self.assertIn("https://192.168.1.120:8443", buf.getvalue())
        self.assertIn("controls: ws", buf.getvalue())

        with self.assertRaises(SystemExit):
            cmd_bmc(["other"])
        with self.assertRaises(SystemExit):
            cmd_bmc(["add", "kvm2", "52:54:00:00:00:02"])  # MAC of a machine
        with self.assertRaises(SystemExit):
            cmd_bmc(["add", "ws", "aa:00:00:00:00:09"])  # name of a machine

    @patch("mama.cli_commands.sync_firewall", return_value=True)
    @patch("mama.cli_commands.Util.is_root", return_value=False)
    def test_cmd_bmc_add_keeps_leased_ip(self, _root, _sync):
        pathlib.Path(config.DNSMASQ_LEASES_FILE).write_text(
            "0 aa:00:00:00:00:01 192.168.5.103 pikvm *\n", encoding="utf-8"
        )
        with redirect_stdout(io.StringIO()), patch("mama.cli_commands.out"):
            cmd_bmc(["add", "kvm1", "aa:00:00:00:00:01"])
        self.assertEqual(MachineRepository.get_bmc("kvm1")["ip"], "192.168.5.103")

    def test_parser(self):
        args = setup_cli_parser().parse_args(["bmc", "add", "kvm1", "aa:00:00:00:00:01", "--ip", "192.168.5.50"])
        self.assertEqual(args.command, "bmc")
        self.assertEqual(args.bmc_args, ["add", "kvm1", "aa:00:00:00:00:01"])
        self.assertEqual(args.ip, "192.168.5.50")


if __name__ == "__main__":
    unittest.main()
