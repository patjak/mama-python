import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama.cli_parser import format_duration, setup_cli_parser


class TestCliParser(unittest.TestCase):
    def setUp(self):
        self.parser = setup_cli_parser()

    def test_format_duration(self):
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(-5), "0s")
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(125), "2m 5s")
        self.assertEqual(format_duration(3665), "1h 1m 5s")
        self.assertEqual(format_duration(90065), "1d 1h 1m 5s")

        # Test max_units limit
        self.assertEqual(format_duration(90065, max_units=1), "1d")
        self.assertEqual(format_duration(90065, max_units=2), "1d 1h")

    def test_parse_list_defaults(self):
        args = self.parser.parse_args(["list"])
        self.assertEqual(args.command, "list")
        self.assertEqual(args.item, "machines")
        self.assertFalse(args.verbose)
        self.assertFalse(args.fast)

    def test_common_options_before_and_after_subcommand(self):
        # Nested subparsers must not reset options given earlier on the command line
        for argv in (["--debug", "list"], ["list", "--debug"]):
            self.assertTrue(self.parser.parse_args(argv).debug, argv)

        for argv in (
            ["job", "j", "--args", "X", "--no-retry", "run", "m", "a", "o"],
            ["job", "j", "run", "m", "a", "o", "--args", "X", "--no-retry"],
            ["--args", "X", "--no-retry", "job", "j", "run", "m", "a", "o"],
        ):
            args = self.parser.parse_args(argv)
            self.assertEqual(args.args, "X", argv)
            self.assertTrue(args.no_retry, argv)

        args = self.parser.parse_args(["job", "j", "run", "m", "a", "o"])
        self.assertEqual(args.args, "")
        self.assertFalse(args.no_retry)
        self.assertFalse(args.debug)

    def test_parse_list_flags(self):
        args = self.parser.parse_args(["list", "-v", "--fast"])
        self.assertEqual(args.command, "list")
        self.assertTrue(args.verbose)
        self.assertTrue(args.fast)

    def test_parse_monitor_defaults(self):
        args = self.parser.parse_args(["monitor"])
        self.assertEqual(args.command, "monitor")
        self.assertEqual(args.interval, 2.0)
        self.assertFalse(args.fast)
        self.assertFalse(args.verbose)

    def test_parse_monitor_options(self):
        args = self.parser.parse_args(["monitor", "-i", "5.5", "--fast", "-v"])
        self.assertEqual(args.command, "monitor")
        self.assertEqual(args.interval, 5.5)
        self.assertTrue(args.fast)
        self.assertTrue(args.verbose)

    def test_parse_log_rotate(self):
        args = self.parser.parse_args(["log", "box1", "--rotate"])
        self.assertEqual(args.command, "log")
        self.assertEqual(args.machine, "box1")
        self.assertTrue(args.rotate)
        self.assertEqual(args.keep, 10)

        args_custom = self.parser.parse_args(["log", "--rotate", "--keep", "5"])
        self.assertEqual(args_custom.command, "log")
        self.assertTrue(args_custom.rotate)
        self.assertEqual(args_custom.keep, 5)

    def test_parse_start_and_stop(self):
        args_start = self.parser.parse_args(["start", "box1"])
        self.assertEqual(args_start.command, "start")
        self.assertEqual(args_start.machine, "box1")

        args_stop = self.parser.parse_args(["stop", "box1"])
        self.assertEqual(args_stop.command, "stop")
        self.assertEqual(args_stop.machine, "box1")

    def test_parse_reserve_and_release(self):
        args_res = self.parser.parse_args(["reserve", "box1"])
        self.assertEqual(args_res.command, "reserve")
        self.assertEqual(args_res.machine, "box1")

        args_rel = self.parser.parse_args(["release", "box1", "--force"])
        self.assertEqual(args_rel.command, "release")
        self.assertEqual(args_rel.machine, "box1")
        self.assertTrue(args_rel.force)

    def test_parse_job_run(self):
        args = self.parser.parse_args([
            "job", "igt", "run", "box1", "x86_64", "leap-16.0",
            "--timeout", "45",
            "--args", "test_param",
        ])
        self.assertEqual(args.command, "job")
        self.assertEqual(args.job_name, "igt")
        self.assertEqual(args.job_action, "run")
        self.assertEqual(args.machine, "box1")
        self.assertEqual(args.arch, "x86_64")
        self.assertEqual(args.os, "leap-16.0")
        self.assertEqual(args.timeout, 45)
        self.assertEqual(args.args, "test_param")

    def test_parse_dhcp_sync(self):
        args = self.parser.parse_args(["dhcp", "sync"])
        self.assertEqual(args.command, "dhcp")
        self.assertEqual(args.dhcp_action, "sync")

    def test_parse_build_os_defaults(self):
        args = self.parser.parse_args(["build-os", "x86_64", "leap-16.0"])
        self.assertEqual(args.command, "build-os")
        self.assertEqual(args.arch, "x86_64")
        self.assertEqual(args.os, "leap-16.0")
        self.assertEqual(args.builder, "os-builder")
        self.assertIsNone(args.kernel_repo)
        self.assertIsNone(args.kernel_branch)
        self.assertIsNone(args.kernel_config)

    def test_parse_build_os_with_kernel_options(self):
        args = self.parser.parse_args([
            "build-os", "x86_64", "leap-16.0", "custom-builder",
            "--kernel-repo", "/home/user/linux.git",
            "--kernel-branch", "v6.12",
            "--kernel-config", "defconfig",
            "--clean",
        ])
        self.assertEqual(args.command, "build-os")
        self.assertEqual(args.arch, "x86_64")
        self.assertEqual(args.os, "leap-16.0")
        self.assertEqual(args.builder, "custom-builder")
        self.assertEqual(args.kernel_repo, "/home/user/linux.git")
        self.assertEqual(args.kernel_branch, "v6.12")
        self.assertEqual(args.kernel_config, "defconfig")
        self.assertTrue(args.clean)

        # Also test alias --kernel-ref
        args_ref = self.parser.parse_args([
            "build-os", "x86_64", "leap-16.0",
            "--kernel-repo", "/home/user/linux.git",
            "--kernel-ref", "my-feature-branch",
        ])
        self.assertEqual(args_ref.kernel_branch, "my-feature-branch")
        self.assertFalse(args_ref.clean)

    def test_parse_optional_packages(self):
        args = self.parser.parse_args(["build-os", "x86_64", "tw", "jobs", "--optional-packages", "llamacpp torch"])
        self.assertEqual(args.optional_packages, "llamacpp torch")
        args = self.parser.parse_args(["run-os-build-script", "x86_64", "tw", "--optional-packages", "llamacpp"])
        self.assertEqual(args.optional_packages, "llamacpp")
        args = self.parser.parse_args(["build-os", "x86_64", "tw"])
        self.assertEqual(args.optional_packages, "")

    def test_parse_run_os_build_script_with_kernel_options(self):
        args = self.parser.parse_args([
            "run-os-build-script", "x86_64", "leap-16.0",
            "--kernel-repo", "/home/user/linux.git",
            "--kernel-branch", "main",
            "--kernel-config", "/path/to/.config",
            "--clean",
        ])
        self.assertEqual(args.command, "run-os-build-script")
        self.assertEqual(args.arch, "x86_64")
        self.assertEqual(args.os, "leap-16.0")
        self.assertEqual(args.kernel_repo, "/home/user/linux.git")
        self.assertEqual(args.kernel_branch, "main")
        self.assertEqual(args.kernel_config, "/path/to/.config")
        self.assertTrue(args.clean)

    def test_parse_install_kernel_options(self):
        args = self.parser.parse_args([
            "install-kernel", "box1",
            "--kernel-repo", "/home/user/linux.git",
            "--kernel-branch", "v6.12",
            "--kernel-config", "defconfig",
            "--no-set-default",
            "--clean",
        ])
        self.assertEqual(args.command, "install-kernel")
        self.assertEqual(args.machine, "box1")
        self.assertEqual(args.kernel_repo, "/home/user/linux.git")
        self.assertEqual(args.kernel_branch, "v6.12")
        self.assertEqual(args.kernel_config, "defconfig")
        self.assertTrue(args.no_set_default)
        self.assertTrue(args.clean)

        # Default options
        args_default = self.parser.parse_args([
            "install-kernel", "box1",
            "--kernel-repo", "/home/user/linux.git",
        ])
        self.assertEqual(args_default.command, "install-kernel")
        self.assertEqual(args_default.machine, "box1")
        self.assertEqual(args_default.kernel_repo, "/home/user/linux.git")
        self.assertIsNone(args_default.kernel_branch)
        self.assertIsNone(args_default.kernel_config)
        self.assertFalse(args_default.no_set_default)
        self.assertFalse(args_default.clean)

    def test_generate_machines_table(self):
        from unittest.mock import patch
        from mama.cli_commands import generate_machines_table
        from mama.machine import Machine

        dummy_mach = Machine(name="m1", ip="192.168.2.10", mac="00:11:22:33:44:55", is_started=True)
        with patch("mama.cli_commands.Machine.get_all", return_value=[dummy_mach]):
            with patch("mama.cli_commands.JobQueue.get_queue_counts", return_value={"m1": 0}):
                table = generate_machines_table(fast=True, verbose=True, title="Test Table")
                self.assertEqual(table.title, "Test Table")
                self.assertEqual(len(table.rows), 1)


if __name__ == "__main__":
    unittest.main()
