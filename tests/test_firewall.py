import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import config
from mama.firewall import FirewallManager
from mama.machine import Machine
from mama.repository import MachineRepository


class FakeFirewalld:
    """Minimal in-memory firewall-cmd: separate runtime/permanent state, --reload copies permanent to runtime."""

    LISTS = ("services", "ports", "rich-rules", "sources", "ingress-zones", "egress-zones")

    def __init__(self):
        self.permanent = {"zones": {}, "policies": {}}
        self.runtime = {"zones": {}, "policies": {}}
        self.reloads = 0

    @classmethod
    def _new_obj(cls, kind):
        obj = {k: [] for k in cls.LISTS}
        obj["target"] = "default" if kind == "zones" else "CONTINUE"
        obj["priority"] = "-1"
        return obj

    def __call__(self, args):
        args = list(args)
        state = self.runtime
        if "--permanent" in args:
            args.remove("--permanent")
            state = self.permanent
        if args == ["--reload"]:
            self.reloads += 1
            import copy
            self.runtime = copy.deepcopy(self.permanent)
            return 0, "", ""
        if args == ["--get-zones"]:
            return 0, " ".join(state["zones"]), ""
        if args == ["--get-policies"]:
            return 0, " ".join(state["policies"]), ""
        opt, _, val = args[0].partition("=")
        for kind, flag in (("zones", "--new-zone"), ("policies", "--new-policy")):
            if opt == flag:
                if val in state[kind]:
                    return 26, "", "NAME_CONFLICT"
                state[kind][val] = self._new_obj(kind)
                return 0, "", ""
        for kind, flag in (("zones", "--delete-zone"), ("policies", "--delete-policy")):
            if opt == flag:
                state[kind].pop(val, None)
                return 0, "", ""
        if opt == "--get-zone-of-source":
            for name, z in state["zones"].items():
                if val in z["sources"]:
                    return 0, name, ""
            return 2, "no zone", ""

        kind = "zones" if opt == "--zone" else "policies"
        obj = state[kind].get(val)
        if obj is None:
            return 112, "", "INVALID_ZONE"
        action, _, item = args[1].partition("=")
        verb, _, what = action[2:].partition("-")
        if verb == "list":
            sep = "\n" if what == "rich-rules" else " "
            return 0, sep.join(obj[what]), ""
        if verb == "get":
            return 0, obj[what], ""
        if verb == "set":
            obj[what] = item
            return 0, "", ""
        key = what + "s"
        if verb == "add":
            if item in obj[key]:
                return 0, "", "Warning: ALREADY_ENABLED"
            if key == "sources":
                for other in state["zones"].values():
                    if item in other["sources"]:
                        return 26, "", "ZONE_CONFLICT"
            obj[key].append(item)
            return 0, "", ""
        if verb == "remove":
            if item in obj[key]:
                obj[key].remove(item)
            return 0, "", ""
        raise AssertionError(f"unhandled firewall-cmd args: {args}")


class TestFirewallRepository(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self.tmp_dir.name) / "test.db"
        config.DB_FILE = str(self.db_path)
        config.MAMA_PATH = self.tmp_dir.name
        MachineRepository.init_db()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_default_profiles_seeded(self):
        profiles = MachineRepository.get_firewall_profiles()
        p_names = {p["name"] for p in profiles}
        self.assertIn("none", p_names)
        self.assertIn("default", p_names)
        self.assertIn("sandbox", p_names)
        self.assertIn("claude-sandbox", p_names)

        default_prof = MachineRepository.get_firewall_profile("default")
        self.assertIsNotNone(default_prof)
        self.assertEqual(default_prof["is_builtin"], 1)
        self.assertEqual(default_prof["admin_ips"], "*")
        self.assertEqual(default_prof["allowed_out_ports"], "*")
        self.assertIn("192.168.1.0/24", default_prof["blocked_subnets"])
        self.assertIn("192.168.2.0/24", default_prof["blocked_subnets"])

        sandbox = MachineRepository.get_firewall_profile("sandbox")
        self.assertIsNotNone(sandbox)
        self.assertEqual(sandbox["is_builtin"], 1)
        self.assertIn("80/tcp", sandbox["allowed_out_ports"])
        self.assertIn("443/tcp", sandbox["allowed_out_ports"])
        self.assertEqual(sandbox["allow_dns"], 1)
        self.assertEqual(sandbox["allow_mama_infra"], 1)

    def test_upsert_and_delete_custom_profile(self):
        data = {
            "name": "custom-test",
            "description": "Test profile",
            "admin_ips": "192.168.2.55",
            "blocked_subnets": "10.0.0.0/8",
            "allowed_out_ports": "8080/tcp",
            "allow_dns": False,
            "allow_mama_infra": True,
        }
        MachineRepository.upsert_firewall_profile(data)

        prof = MachineRepository.get_firewall_profile("custom-test")
        self.assertIsNotNone(prof)
        self.assertEqual(prof["admin_ips"], "192.168.2.55")
        self.assertEqual(prof["blocked_subnets"], "10.0.0.0/8")
        self.assertEqual(prof["allow_dns"], 0)
        self.assertEqual(prof["allow_mama_infra"], 1)
        self.assertEqual(prof["is_builtin"], 0)

        # Successfully delete
        ok, msg = MachineRepository.delete_firewall_profile("custom-test")
        self.assertTrue(ok)
        self.assertIsNone(MachineRepository.get_firewall_profile("custom-test"))

    def test_cannot_delete_builtin_or_assigned_profile(self):
        # Cannot delete builtin
        ok, msg = MachineRepository.delete_firewall_profile("sandbox")
        self.assertFalse(ok)
        self.assertIn("built-in", msg)

        # Cannot delete assigned profile
        MachineRepository.upsert_firewall_profile({
            "name": "assigned-prof",
            "description": "Will be assigned",
        })
        MachineRepository.upsert_firewall_assignment("box1", "x86_64/sandbox", "assigned-prof")
        ok, msg = MachineRepository.delete_firewall_profile("assigned-prof")
        self.assertFalse(ok)
        self.assertIn("assigned", msg)

    def test_assignment_resolution_hierarchy(self):
        MachineRepository.upsert_firewall_profile({"name": "prof-exact"})
        MachineRepository.upsert_firewall_profile({"name": "prof-mach-star"})
        MachineRepository.upsert_firewall_profile({"name": "prof-star-os"})
        MachineRepository.upsert_firewall_profile({"name": "prof-star-star"})

        # 1. Fallback to 'none' when nothing assigned
        res = MachineRepository.get_firewall_profile_for_machine("m1", "x86_64/os1")
        self.assertEqual(res["name"], "none")

        # 2. Global wildcard (*, *)
        MachineRepository.upsert_firewall_assignment("*", "*", "prof-star-star")
        res = MachineRepository.get_firewall_profile_for_machine("m1", "x86_64/os1")
        self.assertEqual(res["name"], "prof-star-star")

        # 3. OS wildcard (*, os1) overrides (*, *)
        MachineRepository.upsert_firewall_assignment("*", "x86_64/os1", "prof-star-os")
        res = MachineRepository.get_firewall_profile_for_machine("m1", "x86_64/os1")
        self.assertEqual(res["name"], "prof-star-os")

        # 4. Machine wildcard (m1, *) overrides (*, os1)
        MachineRepository.upsert_firewall_assignment("m1", "*", "prof-mach-star")
        res = MachineRepository.get_firewall_profile_for_machine("m1", "x86_64/os1")
        self.assertEqual(res["name"], "prof-mach-star")

        # 5. Exact match (m1, os1) overrides (m1, *)
        MachineRepository.upsert_firewall_assignment("m1", "x86_64/os1", "prof-exact")
        res = MachineRepository.get_firewall_profile_for_machine("m1", "x86_64/os1")
        self.assertEqual(res["name"], "prof-exact")

        # Effective admin_ips and blocked_subnets fall back to config defaults
        self.assertEqual(res["admin_ips"], config.FIREWALL_ADMIN_IPS)
        self.assertEqual(res["blocked_subnets"], config.FIREWALL_LAN_NETWORK)

    def test_delete_firewall_assignment(self):
        MachineRepository.upsert_firewall_assignment("m1", "x86_64/test", "sandbox")
        self.assertIsNotNone(MachineRepository.get_firewall_assignment("m1", "x86_64/test"))

        deleted = MachineRepository.delete_firewall_assignment("m1", "x86_64/test")
        self.assertTrue(deleted)
        self.assertIsNone(MachineRepository.get_firewall_assignment("m1", "x86_64/test"))


class TestFirewallManager(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self.tmp_dir.name) / "test.db"
        config.DB_FILE = str(self.db_path)
        config.MAMA_PATH = self.tmp_dir.name
        config.FIREWALL_ENABLED = True
        config.FIREWALL_ADMIN_IPS = "192.168.2.1, 192.168.2.15"
        config.FIREWALL_LAN_NETWORK = "192.168.1.0/24"
        MachineRepository.init_db()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_zone_name_formatting(self):
        self.assertEqual(FirewallManager.get_zone_name("sandbox"), "mama-sandbox")
        self.assertEqual(FirewallManager.get_policy_names("sandbox"), ("mamao-sandbox", "mamai-sandbox"))

        # firewalld limits zone names to 17 and policy names to 18 characters
        long_a = FirewallManager.get_zone_name("Test-Profile 01")
        long_b = FirewallManager.get_zone_name("Test-Profile 02")
        self.assertNotEqual(long_a, long_b)
        for name in ("claude-sandbox", "Test-Profile 01", "a" * 60):
            self.assertLessEqual(len(FirewallManager.get_zone_name(name)), 17)
            for pol in FirewallManager.get_policy_names(name):
                self.assertLessEqual(len(pol), 18)

    @patch("mama.firewall.Util.is_root", return_value=False)
    @patch("mama.firewall.subprocess.run")
    def test_run_cmd_uses_sudo_only_without_direct_access(self, mock_run, mock_is_root):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        try:
            FirewallManager._direct_access = None
            FirewallManager.run_cmd(["--reload"])
            # First call probes access, second runs the command directly
            self.assertEqual(mock_run.call_args_list[0][0][0], ["firewall-cmd", "--permanent", "--get-zones"])
            self.assertEqual(mock_run.call_args_list[1][0][0], ["firewall-cmd", "--reload"])

            # The probe result is cached
            mock_run.reset_mock()
            FirewallManager.run_cmd(["--reload"])
            self.assertEqual([c[0][0] for c in mock_run.call_args_list], [["firewall-cmd", "--reload"]])

            FirewallManager._direct_access = None
            mock_run.reset_mock()
            mock_run.return_value = MagicMock(returncode=11, stdout="", stderr="NotAuthorizedException")
            FirewallManager.run_cmd(["--reload"])
            self.assertEqual(mock_run.call_args_list[1][0][0], ["sudo", "-n", "firewall-cmd", "--reload"])
        finally:
            FirewallManager._direct_access = None

    def test_parsing_helpers(self):
        ips = FirewallManager.parse_admin_ips("192.168.2.10, 192.168.2.20; 192.168.2.30")
        self.assertEqual(ips, ["192.168.2.10", "192.168.2.20", "192.168.2.30"])

        # Fallback to config
        self.assertEqual(FirewallManager.parse_admin_ips(""), ["192.168.2.1", "192.168.2.15"])

        # Blocked subnets fallback to config
        self.assertEqual(FirewallManager.parse_blocked_subnets(""), ["192.168.1.0/24"])

        # Ports
        ports = FirewallManager.parse_ports("80/tcp, 443/tcp, 53/udp, 8080")
        self.assertEqual(ports, [("80", "tcp"), ("443", "tcp"), ("53", "udp"), ("8080", "tcp")])

    @patch("mama.firewall.FirewallManager.run_cmd")
    def test_ensure_profile_zone(self, mock_run_cmd):
        mock_run_cmd.return_value = (0, "", "")

        profile = {
            "name": "sandbox",
            "admin_ips": "192.168.2.15",
            "blocked_subnets": "192.168.1.0/24",
            "allowed_out_ports": "80/tcp,443/tcp",
            "allow_dns": True,
            "allow_mama_infra": True,
        }

        with patch("mama.firewall.FirewallManager.get_existing_zones", return_value=[]):
            ok = FirewallManager.ensure_profile_zone(profile)
            self.assertTrue(ok)

        # Check commands executed
        called_args = [call[0][0] for call in mock_run_cmd.call_args_list]

        # Verified new-zone created
        self.assertTrue(any("--new-zone=mama-sandbox" in arg for cmd in called_args for arg in cmd))

        # Verified services added
        self.assertTrue(any("--add-service=dhcp" in arg for cmd in called_args for arg in cmd))
        self.assertTrue(any("--add-service=nfs" in arg for cmd in called_args for arg in cmd))
        self.assertTrue(any("--add-port=8080/tcp" in arg for cmd in called_args for arg in cmd))

        # Verified admin SSH rich rule added
        ssh_rich_rules = [arg for cmd in called_args for arg in cmd if "192.168.2.15" in arg and "22" in arg]
        self.assertTrue(len(ssh_rich_rules) > 0)

        # Verified LAN drop rich rule added
        lan_drop_rules = [arg for cmd in called_args for arg in cmd if "192.168.1.0/24" in arg and "drop" in arg]
        self.assertTrue(len(lan_drop_rules) > 0)

        # Verified reload invoked
        self.assertTrue(any("--reload" in arg for cmd in called_args for arg in cmd))

    @patch("mama.firewall.FirewallManager.run_cmd")
    def test_apply_and_remove_for_machine(self, mock_run_cmd):
        mock_run_cmd.return_value = (0, "", "")

        MachineRepository.upsert_machine({
            "name": "sandbox-box",
            "mac": "de:ad:be:ef:00:99",
            "ip": "192.168.2.140",
            "os": "x86_64/sandbox",
        })
        MachineRepository.upsert_firewall_assignment("sandbox-box", "x86_64/sandbox", "sandbox")

        mach = Machine("sandbox-box")
        mach.load()

        with patch("mama.firewall.FirewallManager.is_available", return_value=True), \
             patch("mama.firewall.FirewallManager.ensure_profile_zone", return_value=True):
            ok = FirewallManager.apply_for_machine(mach)
            self.assertTrue(ok)

            # Check that --add-source=192.168.2.140 was issued for mama-sandbox
            called_args = [call[0][0] for call in mock_run_cmd.call_args_list]
            self.assertTrue(any("--zone=mama-sandbox" in arg and "--add-source=192.168.2.140" in arg for cmd in called_args for arg in (cmd if len(cmd) == 1 else [" ".join(cmd)])))

            # Remove for machine
            mock_run_cmd.reset_mock()
            mock_run_cmd.side_effect = lambda args: (0, "mama-sandbox", "") if "--get-zone-of-source" in args[-1] else (0, "", "")
            FirewallManager.remove_for_machine(mach)
            called_args2 = [call[0][0] for call in mock_run_cmd.call_args_list]
            self.assertTrue(any("--zone=mama-sandbox" in arg and "--remove-source=192.168.2.140" in arg for cmd in called_args2 for arg in (cmd if len(cmd) == 1 else [" ".join(cmd)])))

    def _start_machine(self, name, ip, os_name="x86_64/sandbox"):
        MachineRepository.upsert_machine({"name": name, "mac": f"de:ad:be:ef:00:{ip.split('.')[-1][-2:]}", "ip": ip, "os": os_name})
        mach = Machine(name)
        mach.load()
        mach.is_started = True
        mach.state = "online"
        MachineRepository.update_fields(name, {"_is_started": 1, "state": "online"})
        mach.get_ip = lambda: ip
        return mach

    def test_sources_survive_reload_and_other_machine_starts(self):
        fw = FakeFirewalld()
        MachineRepository.upsert_firewall_assignment("*", "x86_64/sandbox", "sandbox")
        MachineRepository.upsert_firewall_assignment("box-b", "*", "claude-sandbox")
        a = self._start_machine("box-a", "192.168.2.140")
        b = self._start_machine("box-b", "192.168.2.141")
        with patch.object(FirewallManager, "run_cmd", side_effect=fw), \
             patch.object(FirewallManager, "is_available", return_value=True):
            self.assertTrue(FirewallManager.apply_for_machine(a))
            self.assertTrue(FirewallManager.apply_for_machine(b))
            fw("--reload".split())

        sandbox = FirewallManager.get_zone_name("sandbox")
        claude = FirewallManager.get_zone_name("claude-sandbox")
        self.assertEqual(fw.runtime["zones"][sandbox]["sources"], ["192.168.2.140"])
        self.assertEqual(fw.runtime["zones"][claude]["sources"], ["192.168.2.141"])

    def test_profile_rules_and_stale_rule_removal(self):
        fw = FakeFirewalld()
        prof = dict(MachineRepository.get_firewall_profile("claude-sandbox"))
        prof["admin_ips"] = "192.168.1.50"
        with patch.object(FirewallManager, "run_cmd", side_effect=fw):
            self.assertTrue(FirewallManager.ensure_profile_zone(prof))
            zone = FirewallManager.get_zone_name("claude-sandbox")
            pol_out, pol_in = FirewallManager.get_policy_names("claude-sandbox")

            z = fw.runtime["zones"][zone]
            self.assertEqual(z["target"], "default")
            self.assertEqual(z["rich-rules"], [])
            self.assertIn("nfs", z["services"])
            self.assertNotIn("ssh", z["services"])

            o = fw.runtime["policies"][pol_out]
            self.assertEqual((o["ingress-zones"], o["egress-zones"], o["target"]), ([zone], ["ANY"], "REJECT"))
            self.assertIn('rule family="ipv4" port port="443" protocol="tcp" accept', o["rich-rules"])
            self.assertIn('rule priority="-10" family="ipv4" destination address="192.168.1.0/24" drop', o["rich-rules"])

            i = fw.runtime["policies"][pol_in]
            self.assertEqual((i["ingress-zones"], i["egress-zones"], i["target"]), (["ANY"], [zone], "REJECT"))
            self.assertEqual(i["rich-rules"], ['rule family="ipv4" source address="192.168.1.50" port port="22" protocol="tcp" accept'])

            # Editing the profile removes rules that are no longer wanted
            prof["allowed_out_ports"] = "443/tcp"
            prof["admin_ips"] = "*"
            reloads = fw.reloads
            self.assertTrue(FirewallManager.ensure_profile_zone(prof))
            self.assertEqual(fw.reloads, reloads + 1)
            o = fw.runtime["policies"][pol_out]
            self.assertNotIn('rule family="ipv4" port port="80" protocol="tcp" accept', o["rich-rules"])
            i = fw.runtime["policies"][pol_in]
            self.assertEqual((i["rich-rules"], i["target"]), ([], "ACCEPT"))

            # Unchanged profile doesn't reload
            self.assertTrue(FirewallManager.ensure_profile_zone(prof))
            self.assertEqual(fw.reloads, reloads + 1)

    def test_sync_removes_stale_bindings_and_zones(self):
        fw = FakeFirewalld()
        MachineRepository.upsert_firewall_assignment("box-a", "*", "sandbox")
        a = self._start_machine("box-a", "192.168.2.140")
        sandbox = FirewallManager.get_zone_name("sandbox")
        fw(["--permanent", "--new-zone=mama-oldprofile"])
        fw(["--permanent", "--new-zone=" + sandbox])
        fw(["--permanent", "--zone=" + sandbox, "--add-source=192.168.2.199"])
        fw(["--reload"])

        with patch.object(FirewallManager, "run_cmd", side_effect=fw), \
             patch.object(FirewallManager, "is_available", return_value=True), \
             patch.object(Machine, "get_all", return_value=[a]):
            self.assertTrue(FirewallManager.sync())

        self.assertNotIn("mama-oldprofile", fw.runtime["zones"])
        for state in (fw.runtime, fw.permanent):
            self.assertEqual(state["zones"][sandbox]["sources"], ["192.168.2.140"])

    def test_format_profile_rules_table(self):
        profile = MachineRepository.get_firewall_profile("sandbox")
        table = FirewallManager.format_profile_rules_table(profile)
        self.assertIsNotNone(table)
        col_names = [c.header for c in table.columns]
        self.assertIn("Dir", col_names)
        self.assertIn("Action", col_names)
        self.assertIn("Protocol", col_names)
        self.assertIn("Source", col_names)
        self.assertIn("Destination", col_names)
        self.assertIn("Port", col_names)
        self.assertIn("Comment", col_names)


class TestFirewallCLI(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self.tmp_dir.name) / "test.db"
        config.DB_FILE = str(self.db_path)
        config.MAMA_PATH = self.tmp_dir.name
        MachineRepository.init_db()
        MachineRepository.upsert_machine({"name": "box1", "mac": "de:ad:be:ef:00:01", "os": "x86_64/sandbox"})
        (pathlib.Path(self.tmp_dir.name) / "machines" / "box1" / "x86_64" / "sandbox").mkdir(parents=True)

    def tearDown(self):
        self.tmp_dir.cleanup()

    @patch("mama.firewall.FirewallManager.sync")
    @patch("mama.cli_commands.Util.is_root", return_value=True)
    def test_cmd_firewall_assign_and_unassign(self, mock_is_root, mock_sync):
        from mama.cli_commands import cmd_firewall

        cmd_firewall("assign", machine="box1", os_name="x86_64/sandbox", profile="sandbox")
        a = MachineRepository.get_firewall_assignment("box1", "x86_64/sandbox")
        self.assertIsNotNone(a)
        self.assertEqual(a["profile_name"], "sandbox")
        mock_sync.assert_called_once()

        mock_sync.reset_mock()
        cmd_firewall("unassign", machine="box1", os_name="x86_64/sandbox")
        a2 = MachineRepository.get_firewall_assignment("box1", "x86_64/sandbox")
        self.assertIsNone(a2)
        mock_sync.assert_called_once()

    @patch("mama.firewall.FirewallManager.sync")
    @patch("mama.cli_commands.Util.is_root", return_value=True)
    def test_cmd_firewall_assign_validates_targets(self, mock_is_root, mock_sync):
        from mama.cli_commands import cmd_firewall

        with self.assertRaises(SystemExit):
            cmd_firewall("assign", machine="bx1", os_name="x86_64/sandbox", profile="sandbox")
        with self.assertRaises(SystemExit):
            cmd_firewall("assign", machine="box1", os_name="x86_64/sandbx", profile="sandbox")
        self.assertEqual(MachineRepository.get_firewall_assignments(), [])

        cmd_firewall("assign", machine="*", os_name="*", profile="sandbox")
        self.assertIsNotNone(MachineRepository.get_firewall_assignment("*", "*"))

    @patch("mama.firewall.FirewallManager.is_available", return_value=True)
    @patch("mama.firewall.FirewallManager.sync", return_value=False)
    @patch("mama.cli_commands.Util.is_root", return_value=True)
    def test_cmd_firewall_failures_exit_nonzero(self, mock_is_root, mock_sync, mock_avail):
        from mama.cli_commands import cmd_firewall

        with self.assertRaises(SystemExit):
            cmd_firewall("sync")
        with self.assertRaises(SystemExit):
            cmd_firewall("assign", machine="box1", os_name="*", profile="sandbox")
        with self.assertRaises(SystemExit):
            cmd_firewall("unassign", machine="nope", os_name="*")
        with self.assertRaises(SystemExit):
            cmd_firewall("profile-delete", profile="sandbox")

    @patch("mama.firewall.FirewallManager.has_direct_access", return_value=False)
    @patch("mama.cli_commands.subprocess.run")
    @patch("mama.cli_commands.Util.is_root", return_value=False)
    def test_cmd_firewall_profile_create_refuses_existing_and_bad_names(self, mock_is_root, mock_run, mock_direct):
        mock_run.return_value.returncode = 0
        from mama.cli_commands import cmd_firewall

        before = MachineRepository.get_firewall_profile("sandbox")
        with self.assertRaises(SystemExit):
            cmd_firewall("profile-create", profile="sandbox", no_dns=True)
        self.assertEqual(MachineRepository.get_firewall_profile("sandbox"), before)

        with self.assertRaises(SystemExit):
            cmd_firewall("profile-create", profile="a b")
        self.assertIsNone(MachineRepository.get_firewall_profile("a b"))

        cmd_firewall("profile-create", profile="new-prof")
        self.assertIsNotNone(MachineRepository.get_firewall_profile("new-prof"))

    @patch("mama.firewall.FirewallManager.has_direct_access", return_value=False)
    @patch("mama.firewall.FirewallManager.is_available", return_value=True)
    @patch("mama.firewall.FirewallManager.sync")
    @patch("mama.cli_commands.subprocess.run")
    @patch("mama.cli_commands.Util.is_root", return_value=False)
    def test_non_root_changes_run_sudo_sync(self, mock_is_root, mock_run, mock_sync, mock_avail, mock_direct):
        from mama.cli_commands import cmd_firewall

        mock_run.return_value.returncode = 0
        cmd_firewall("assign", machine="box1", os_name="*", profile="sandbox")
        mock_run.assert_called_once_with(["sudo", "mama", "firewall", "sync"])
        mock_sync.assert_not_called()

        # A failed (or cancelled) sudo sync is reported with a non-zero exit
        mock_run.reset_mock()
        mock_run.return_value.returncode = 1
        with self.assertRaises(SystemExit):
            cmd_firewall("unassign", machine="box1", os_name="*")
        mock_run.assert_called_once_with(["sudo", "mama", "firewall", "sync"])

    @patch("mama.firewall.Util.is_root", return_value=True)
    @patch("mama.firewall.FirewallManager.is_available", return_value=True)
    @patch("mama.firewall.FirewallManager.sync", return_value=True)
    @patch("mama.cli_commands.subprocess.run")
    @patch("mama.cli_commands.Util.is_root", return_value=True)
    def test_root_changes_sync_directly(self, mock_is_root, mock_run, mock_sync, mock_avail, mock_fw_root):
        from mama.cli_commands import cmd_firewall

        cmd_firewall("profile-create", profile="new-prof")
        cmd_firewall("profile-delete", profile="new-prof")
        cmd_firewall("sync")
        self.assertEqual(mock_sync.call_count, 3)
        mock_run.assert_not_called()

    @patch("mama.firewall.FirewallManager.has_direct_access", return_value=True)
    @patch("mama.firewall.FirewallManager.is_available", return_value=True)
    @patch("mama.firewall.FirewallManager.sync", return_value=True)
    @patch("mama.cli_commands.subprocess.run")
    @patch("mama.cli_commands.Util.is_root", return_value=False)
    def test_polkit_access_syncs_without_sudo(self, mock_is_root, mock_run, mock_sync, mock_avail, mock_direct):
        from mama.cli_commands import cmd_firewall

        cmd_firewall("assign", machine="box1", os_name="*", profile="sandbox")
        mock_sync.assert_called_once()
        mock_run.assert_not_called()

    def test_rename_and_delete_machine_update_assignments(self):
        MachineRepository.upsert_firewall_assignment("box1", "*", "sandbox")
        MachineRepository.rename_machine("box1", "box2")
        self.assertIsNone(MachineRepository.get_firewall_assignment("box1", "*"))
        self.assertIsNotNone(MachineRepository.get_firewall_assignment("box2", "*"))

        MachineRepository.delete_machine("box2")
        self.assertEqual(MachineRepository.get_firewall_assignments(), [])

    def test_cli_parser_firewall_subcommand(self):
        from mama.cli_parser import setup_cli_parser

        parser = setup_cli_parser()
        args = parser.parse_args(["firewall", "list"])
        self.assertEqual(args.command, "firewall")
        self.assertEqual(args.fw_action, "list")

        # Test alias 'fw'
        args_alias = parser.parse_args(["fw", "assign", "m1", "x86_64/sandbox", "--profile", "sandbox"])
        self.assertEqual(args_alias.command, "fw")
        self.assertEqual(args_alias.fw_action, "assign")
        self.assertEqual(args_alias.machine, "m1")
        self.assertEqual(args_alias.os, "x86_64/sandbox")
        self.assertEqual(args_alias.profile, "sandbox")

    @patch("mama.firewall.FirewallManager.has_direct_access", return_value=False)
    @patch("mama.cli_commands.subprocess.run")
    @patch("questionary.press_any_key_to_continue")
    @patch("questionary.confirm")
    @patch("questionary.text")
    @patch("questionary.select")
    def test_run_firewall_tui_create_profile(self, mock_select, mock_text, mock_confirm, mock_pause, mock_run, mock_direct):
        from mama.cli_commands import run_firewall_tui

        mock_run.return_value.returncode = 0

        mock_pause.return_value.ask.return_value = None

        # 1. Main menu select: "Create New Firewall Profile" then "Exit"
        mock_select.return_value.ask.side_effect = [
            "Create New Firewall Profile",
            "Exit",
        ]

        # 2. Text prompts: name, desc, admin_ips, blocked_lan, allowed_ports
        mock_text.return_value.ask.side_effect = [
            "tui-test",           # Profile Name
            "TUI Created Profile", # Description
            "192.168.2.99",       # Admin IPs
            "10.0.0.0/8",         # Blocked Subnets
            "80/tcp,443/tcp",     # Outbound Ports
        ]

        # 3. Confirm prompts: allow_dns, allow_infra, save confirm
        mock_confirm.return_value.ask.side_effect = [
            True,                 # Allow DNS
            True,                 # Allow Infra
            True,                 # Save Profile
        ]

        run_firewall_tui()

        prof = MachineRepository.get_firewall_profile("tui-test")
        self.assertIsNotNone(prof)
        self.assertEqual(prof["admin_ips"], "192.168.2.99")
        self.assertEqual(prof["blocked_subnets"], "10.0.0.0/8")
        self.assertEqual(prof["allowed_out_ports"], "80/tcp,443/tcp")


    @patch("mama.firewall.FirewallManager.has_direct_access", return_value=False)
    @patch("mama.firewall.FirewallManager.is_available", return_value=True)
    @patch("mama.cli_commands.subprocess.run")
    @patch("mama.cli_commands.Util.is_root", return_value=False)
    @patch("questionary.press_any_key_to_continue")
    @patch("questionary.confirm")
    @patch("questionary.text")
    @patch("questionary.select")
    def test_run_firewall_tui_edit_profile(self, mock_select, mock_text, mock_confirm, mock_pause, mock_is_root, mock_run, mock_avail, mock_direct):
        from mama.cli_commands import run_firewall_tui

        mock_run.return_value.returncode = 0

        mock_select.return_value.ask.side_effect = ["Edit Firewall Profile", "sandbox", "Exit"]
        mock_text.return_value.ask.side_effect = [
            "Edited sandbox",     # Description
            "192.168.1.50",       # Admin IPs
            "10.0.0.0/8",         # Blocked Subnets
            "443/tcp",            # Outbound Ports
        ]
        mock_confirm.return_value.ask.side_effect = [False, True, True]  # DNS, Infra, Save

        run_firewall_tui()

        # Prompts are pre-filled with the current values
        self.assertEqual(mock_text.call_args_list[3].kwargs["default"], "80/tcp,443/tcp")

        prof = MachineRepository.get_firewall_profile("sandbox")
        self.assertEqual(prof["description"], "Edited sandbox")
        self.assertEqual(prof["admin_ips"], "192.168.1.50")
        self.assertEqual(prof["blocked_subnets"], "10.0.0.0/8")
        self.assertEqual(prof["allowed_out_ports"], "443/tcp")
        self.assertEqual(prof["allow_dns"], 0)
        self.assertEqual(prof["is_builtin"], 1)

        # Saving applies the change through 'sudo mama firewall sync'
        mock_run.assert_called_once_with(["sudo", "mama", "firewall", "sync"])

    @patch("questionary.press_any_key_to_continue")
    @patch("questionary.confirm")
    @patch("questionary.text")
    @patch("questionary.select")
    def test_run_firewall_tui_edit_cancelled(self, mock_select, mock_text, mock_confirm, mock_pause):
        from mama.cli_commands import run_firewall_tui

        before = MachineRepository.get_firewall_profile("sandbox")
        mock_select.return_value.ask.side_effect = ["Edit Firewall Profile", "sandbox", "Exit"]
        mock_text.return_value.ask.side_effect = ["Changed", "", "", "*"]
        mock_confirm.return_value.ask.side_effect = [None]  # Ctrl-C at the DNS prompt

        run_firewall_tui()

        self.assertEqual(MachineRepository.get_firewall_profile("sandbox"), before)


if __name__ == "__main__":
    unittest.main()
