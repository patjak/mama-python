import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama import builder, config
from mama.machine import Machine

DESCRIPTION = """<?xml version="1.0" encoding="utf-8"?>
<image schemaversion="7.5" name="test">
    <preferences>
        <packagemanager>zypper</packagemanager>
    </preferences>
    <repository type="rpm-md" alias="kiwi" priority="1">
        <source path="obs://Virtualization:Appliances:Builder/openSUSE_Tumbleweed"/>
    </repository>
    <repository type="rpm-md">
        <source path="http://download.opensuse.org/tumbleweed/repo/oss"/>
    </repository>
</image>
"""


class TestOptionalPackages(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig_mama_path = config.MAMA_PATH
        config.MAMA_PATH = self.temp_dir.name
        self.desc = pathlib.Path(self.temp_dir.name) / "os-descriptions" / "x86_64" / "tw"
        self.desc.mkdir(parents=True)
        (self.desc / "config.xml").write_text(DESCRIPTION)

        # The zypper root is normally removed with "sudo rm", which is mocked
        self.zypper_roots = []
        orig_mkdtemp = tempfile.mkdtemp

        def mkdtemp(**kwargs):
            path = orig_mkdtemp(**kwargs)
            self.zypper_roots.append(path)
            return path

        patcher = patch("mama.builder.tempfile.mkdtemp", side_effect=mkdtemp)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("mama.builder.Util.is_root", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        config.MAMA_PATH = self.orig_mama_path
        for path in self.zypper_roots:
            shutil.rmtree(path, ignore_errors=True)
        self.temp_dir.cleanup()

    def zypper_results(self, search_codes, refresh_code=0):
        """Mock subprocess.run, answering zypper searches by package name."""
        def run(cmd, **kwargs):
            if "search" in cmd:
                return MagicMock(returncode=search_codes[cmd[-1]], stderr="")
            if "refresh" in cmd:
                return MagicMock(returncode=refresh_code, stderr="network down")
            return MagicMock(returncode=0, stderr="")
        return run

    def test_description_repositories_are_translated_like_kiwi(self):
        repos = builder.get_description_repositories(self.desc / "config.xml")
        self.assertEqual(repos[0], (
            "kiwi",
            "http://download.opensuse.org/repositories/Virtualization:/Appliances:/Builder/openSUSE_Tumbleweed/",
        ))
        alias, url = repos[1]
        self.assertEqual(url, "http://download.opensuse.org/tumbleweed/repo/oss")
        self.assertTrue(alias.startswith("mama-"))

    @patch("mama.builder.subprocess.run")
    def test_found_and_missing_packages(self, mock_run):
        mock_run.side_effect = self.zypper_results(
            {"llamacpp": 0, "python313-torch-rocm": builder.ZYPPER_EXIT_INF_CAP_NOT_FOUND}
        )

        found = builder.find_optional_packages("x86_64", "tw", ["llamacpp", "python313-torch-rocm"])

        self.assertEqual(found, ["llamacpp"])
        commands = [c[0][0] for c in mock_run.call_args_list]
        self.assertEqual(sum("addrepo" in cmd for cmd in commands), 2)
        # Packages of the OS's architecture are searched, by name or capability
        search = next(cmd for cmd in commands if "search" in cmd)
        self.assertIn("--provides", search)
        self.assertIn("--match-exact", search)
        zypp_conf = pathlib.Path(search[search.index("--config") + 1])
        self.assertEqual(zypp_conf.name, "zypp.conf")
        # The zypper root is removed afterwards
        self.assertEqual(commands[-1][:2], ["rm", "-Rf"])

    @patch("mama.builder.subprocess.run")
    def test_architecture_is_set_for_zypper(self, mock_run):
        written = {}

        def run(cmd, **kwargs):
            if "--config" in cmd and "search" in cmd:
                written["conf"] = pathlib.Path(cmd[cmd.index("--config") + 1]).read_text()
            return MagicMock(returncode=0, stderr="")

        mock_run.side_effect = run
        builder.find_optional_packages("x86_64", "tw", ["llamacpp"])
        self.assertIn("arch = x86_64", written["conf"])

    @patch("mama.builder.subprocess.run")
    def test_failed_refresh_fails_the_check(self, mock_run):
        mock_run.side_effect = self.zypper_results({"llamacpp": 0}, refresh_code=4)
        self.assertIsNone(builder.find_optional_packages("x86_64", "tw", ["llamacpp"]))

    @patch("mama.builder.subprocess.run")
    def test_failed_search_fails_the_check(self, mock_run):
        mock_run.side_effect = self.zypper_results({"llamacpp": 1})
        self.assertIsNone(builder.find_optional_packages("x86_64", "tw", ["llamacpp"]))

    def test_only_zypper_descriptions_are_supported(self):
        (self.desc / "config.xml").write_text(DESCRIPTION.replace("zypper", "dnf5"))
        self.assertIsNone(builder.find_optional_packages("x86_64", "tw", ["llamacpp"]))

    @patch("mama.builder.find_optional_packages")
    def test_add_optional_packages(self, mock_find):
        self.assertEqual(builder.add_optional_packages("x86_64", "tw", "vim", ""), "vim")
        mock_find.assert_not_called()

        mock_find.return_value = ["llamacpp"]
        self.assertEqual(
            builder.add_optional_packages("x86_64", "tw", "vim", "llamacpp torch"), "vim llamacpp"
        )
        mock_find.assert_called_once_with("x86_64", "tw", ["llamacpp", "torch"])

        mock_find.return_value = None
        self.assertIsNone(builder.add_optional_packages("x86_64", "tw", "vim", "llamacpp"))

    @patch("mama.builder.run_os_build_script", return_value=True)
    @patch("mama.builder.find_optional_packages")
    @patch("mama.machine.Machine.get_by_name")
    @patch("mama.os_mgr.Arch.is_buildable", return_value=True)
    @patch("mama.os_mgr.Os.is_buildable", return_value=True)
    def test_build_os_installs_found_optional_packages(
        self, mock_os_ok, mock_arch_ok, mock_mach, mock_find, mock_run_script
    ):
        mock_builder = MagicMock(spec=Machine)
        mock_builder.only_vm = True
        mock_mach.return_value = mock_builder

        mock_find.return_value = ["llamacpp"]
        with patch("mama.builder.subprocess.check_output", return_value="x86_64"):
            self.assertTrue(builder.build_os(
                "x86_64", "tw", builder="jobs", packages="vim", optional_packages="llamacpp torch"
            ))
        mock_run_script.assert_called_once_with("x86_64", "tw", packages="vim llamacpp", clean=False)

        # Nothing is built when the optional packages can't be checked
        mock_run_script.reset_mock()
        mock_find.return_value = None
        self.assertFalse(builder.build_os("x86_64", "tw", builder="jobs", optional_packages="llamacpp"))
        mock_run_script.assert_not_called()


if __name__ == "__main__":
    unittest.main()
