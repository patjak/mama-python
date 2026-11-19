import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from mama.builder import (
    build_os,
    check_kernel_build_dependencies,
    compile_and_install_kernel,
    deploy_kernel_to_rootfs,
    run_os_build_script,
    sanitize_kernel_config,
)
from mama.machine import Machine


class TestBuilderKernel(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root_dir = pathlib.Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    @patch("shutil.which", return_value="/usr/bin/tool")
    def test_check_dependencies_success(self, mock_which):
        # Should complete without error when all tools exist
        check_kernel_build_dependencies()

    @patch("shutil.which", side_effect=lambda x: None if x in ("bison", "bc") else f"/usr/bin/{x}")
    def test_check_dependencies_missing(self, mock_which):
        with self.assertRaises(SystemExit):
            check_kernel_build_dependencies()

    @patch("mama.builder.subprocess.run")
    def test_sanitize_kernel_config(self, mock_run):
        scripts_cfg = self.root_dir / "scripts_config"
        scripts_cfg.write_text("#!/bin/sh\n", encoding="utf-8")
        cfg_file = self.root_dir / ".config"
        cfg_file.write_text("CONFIG_FOO=y\n", encoding="utf-8")

        sanitize_kernel_config(scripts_cfg, cfg_file)

        self.assertEqual(mock_run.call_count, 3)
        commands = [c[0][0] for c in mock_run.call_args_list]
        # Check SYSTEM_TRUSTED_KEYS
        self.assertTrue(any("SYSTEM_TRUSTED_KEYS" in cmd and "" in cmd for cmd in commands))
        # Check SYSTEM_REVOCATION_KEYS
        self.assertTrue(any("SYSTEM_REVOCATION_KEYS" in cmd and "" in cmd for cmd in commands))
        # Check MODULE_SIG_KEY undefine
        self.assertTrue(any("--undefine" in cmd and "MODULE_SIG_KEY" in cmd for cmd in commands))

    @patch("mama.builder.run_os_build_script")
    @patch("mama.machine.Machine.get_by_name")
    @patch("mama.os_mgr.Arch.is_buildable", return_value=True)
    @patch("mama.os_mgr.Os.is_buildable", return_value=True)
    def test_build_os_routes_kernel_repo_locally(
        self, mock_os_ok, mock_arch_ok, mock_mach, mock_run_script
    ):
        mock_builder = MagicMock()
        mock_builder.only_vm = False
        mock_mach.return_value = mock_builder

        build_os(
            arch="x86_64",
            os_name="leap-16.0",
            builder="worker1",
            kernel_repo="/path/to/linux.git",
            kernel_branch="v6.12",
            kernel_config="defconfig",
        )

        mock_run_script.assert_called_once_with(
            "x86_64",
            "leap-16.0",
            packages="",
            kernel_repo="/path/to/linux.git",
            kernel_branch="v6.12",
            kernel_config="defconfig",
            clean=False,
        )

    @patch("mama.builder.check_kernel_build_dependencies")
    def test_compile_invalid_repo_dir(self, mock_deps):
        target_root = self.root_dir / "target_root"
        target_root.mkdir()

        res = compile_and_install_kernel(
            str(self.root_dir / "nonexistent"),
            target_root,
            "x86_64",
        )
        self.assertIsNone(res)

    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_not_git_repo(self, mock_run, mock_deps):
        repo_dir = self.root_dir / "fake_repo"
        repo_dir.mkdir()
        target_root = self.root_dir / "target_root"
        target_root.mkdir()

        mock_run.return_value = MagicMock(returncode=1)  # rev-parse fails
        res = compile_and_install_kernel(str(repo_dir), target_root, "x86_64")
        self.assertIsNone(res)

    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_missing_makefile(self, mock_run, mock_deps):
        repo_dir = self.root_dir / "fake_repo"
        repo_dir.mkdir()
        target_root = self.root_dir / "target_root"
        target_root.mkdir()

        mock_run.return_value = MagicMock(returncode=0)  # rev-parse succeeds
        res = compile_and_install_kernel(str(repo_dir), target_root, "x86_64")
        self.assertIsNone(res)

    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_checkout_failure(self, mock_run, mock_deps):
        repo_dir = self.root_dir / "linux_repo"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")
        target_root = self.root_dir / "target_root"
        target_root.mkdir()

        # git rev-parse is-inside-work-tree succeeds (0), rev-parse HEAD returns current branch (0), git checkout fails (1)
        mock_run.side_effect = [
            MagicMock(returncode=0),
            MagicMock(returncode=0, stdout="main\n"),
            MagicMock(returncode=1, stderr="error: pathspec 'v99.0' did not match"),
        ]

        res = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
            kernel_branch="v99.0",
        )
        self.assertIsNone(res)

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_checkout_before_makefile_check(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo_no_initial_makefile"
        repo_dir.mkdir()
        # No Makefile initially! (e.g. on a templates branch)
        target_root = self.root_dir / "target_root"
        target_boot = target_root / "boot"
        target_boot.mkdir(parents=True)
        (target_boot / "config-6.4.0-default").write_text("CONFIG_XYZ=y\n", encoding="utf-8")

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if "rev-parse" in cmd_list:
                return MagicMock(returncode=0)
            if "checkout" in cmd_list:
                # Checkout brings in the Makefile!
                (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")
                return MagicMock(returncode=0)
            if "olddefconfig" in cmd_list or "defconfig" in cmd_list:
                return MagicMock(returncode=0)
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-checkout-order+\n")
            if any("-j" in str(c) for c in cmd_list):
                for c in cmd_list:
                    if str(c).startswith("O="):
                        bdir = pathlib.Path(str(c)[2:])
                        (bdir / "arch" / "x86" / "boot").mkdir(parents=True, exist_ok=True)
                        (bdir / "arch" / "x86" / "boot" / "bzImage").write_bytes(b"KERNEL_IMAGE")
                        (bdir / "System.map").write_bytes(b"SYSTEM_MAP")
                        (bdir / ".config").write_bytes(b"CONFIG")
                return MagicMock(returncode=0)
            if "modules_install" in cmd_list:
                return MagicMock(returncode=0)
            if cmd_list[0] == "cp":
                src = pathlib.Path(cmd_list[1])
                dst = pathlib.Path(cmd_list[2])
                if src.exists():
                    dst.write_bytes(src.read_bytes())
                return MagicMock(returncode=0)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
            kernel_branch="drm-misc-next",
        )

        self.assertEqual(kver, "6.12.0-checkout-order+")
        self.assertTrue((target_boot / "vmlinuz-6.12.0-checkout-order+").exists())

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_and_install_kernel_success_x86_64(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")

        target_root = self.root_dir / "target_root"
        target_boot = target_root / "boot"
        target_boot.mkdir(parents=True)
        (target_boot / "config-6.4.0-default").write_text("CONFIG_XYZ=y\n", encoding="utf-8")

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            # git rev-parse
            if "rev-parse" in cmd_list:
                return MagicMock(returncode=0)
            # git checkout
            if "checkout" in cmd_list:
                return MagicMock(returncode=0)
            # olddefconfig / defconfig
            if "olddefconfig" in cmd_list or "defconfig" in cmd_list:
                return MagicMock(returncode=0)
            # kernelrelease
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-mama+\n")
            # make -j
            if any("-j" in str(c) for c in cmd_list):
                # Simulate kernel output bzImage, System.map, .config
                # Find build_dir
                for c in cmd_list:
                    if str(c).startswith("O="):
                        bdir = pathlib.Path(str(c)[2:])
                        (bdir / "arch" / "x86" / "boot").mkdir(parents=True, exist_ok=True)
                        (bdir / "arch" / "x86" / "boot" / "bzImage").write_bytes(b"KERNEL_IMAGE")
                        (bdir / "System.map").write_bytes(b"SYSTEM_MAP")
                        (bdir / ".config").write_bytes(b"CONFIG")
                return MagicMock(returncode=0)
            # modules_install
            if "modules_install" in cmd_list:
                return MagicMock(returncode=0)
            # cp commands
            if cmd_list[0] == "cp":
                src = pathlib.Path(cmd_list[1])
                dst = pathlib.Path(cmd_list[2])
                if src.exists():
                    dst.write_bytes(src.read_bytes())
                return MagicMock(returncode=0)
            if "mkdir" in cmd_list or "rm" in cmd_list:
                return MagicMock(returncode=0)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
            kernel_branch="v6.12",
        )

        self.assertEqual(kver, "6.12.0-mama+")
        # Check files installed in target /boot
        self.assertTrue((target_boot / "vmlinuz-6.12.0-mama+").exists())
        self.assertEqual((target_boot / "vmlinuz-6.12.0-mama+").read_bytes(), b"KERNEL_IMAGE")
        self.assertTrue((target_boot / "System.map-6.12.0-mama+").exists())
        self.assertTrue((target_boot / "config-6.12.0-mama+").exists())

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_and_install_kernel_clean_recreates_build_dir(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo_clean"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")

        target_root = self.root_dir / "target_root_clean"
        target_boot = target_root / "boot"
        target_boot.mkdir(parents=True)

        ran_commands = []

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            ran_commands.append(cmd_list)
            if "rev-parse" in cmd_list or "defconfig" in cmd_list:
                return MagicMock(returncode=0)
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-clean\n")
            if any("-j" in str(c) for c in cmd_list):
                for c in cmd_list:
                    if str(c).startswith("O="):
                        bdir = pathlib.Path(str(c)[2:])
                        (bdir / "arch" / "x86" / "boot").mkdir(parents=True, exist_ok=True)
                        (bdir / "arch" / "x86" / "boot" / "bzImage").write_bytes(b"IMAGE")
                        (bdir / "System.map").write_bytes(b"MAP")
                return MagicMock(returncode=0)
            if "modules_install" in cmd_list:
                return MagicMock(returncode=0)
            if cmd_list[0] == "cp":
                src = pathlib.Path(cmd_list[1])
                dst = pathlib.Path(cmd_list[2])
                if src.exists():
                    dst.write_bytes(src.read_bytes())
                return MagicMock(returncode=0)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
            clean=True,
        )

        self.assertEqual(kver, "6.12.0-clean")
        self.assertTrue((target_boot / "vmlinuz-6.12.0-clean").exists())

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_and_install_kernel_arm64(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo_arm"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")

        target_root = self.root_dir / "target_root_arm"
        target_boot = target_root / "boot"
        target_boot.mkdir(parents=True)

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if "rev-parse" in cmd_list:
                return MagicMock(returncode=0)
            if "defconfig" in cmd_list:
                return MagicMock(returncode=0)
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-arm+\n")
            if any("-j" in str(c) for c in cmd_list):
                for c in cmd_list:
                    if str(c).startswith("O="):
                        bdir = pathlib.Path(str(c)[2:])
                        (bdir / "arch" / "arm64" / "boot").mkdir(parents=True, exist_ok=True)
                        (bdir / "arch" / "arm64" / "boot" / "Image").write_bytes(b"ARM_KERNEL_IMAGE")
                        (bdir / "System.map").write_bytes(b"SYSTEM_MAP")
                        (bdir / ".config").write_bytes(b"CONFIG")
                return MagicMock(returncode=0)
            if "modules_install" in cmd_list:
                return MagicMock(returncode=0)
            if cmd_list[0] == "cp":
                src = pathlib.Path(cmd_list[1])
                dst = pathlib.Path(cmd_list[2])
                if src.exists():
                    dst.write_bytes(src.read_bytes())
                return MagicMock(returncode=0)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "aarch64",
        )

        self.assertEqual(kver, "6.12.0-arm+")
        # Check Image-<kver> naming for aarch64
        self.assertTrue((target_boot / "Image-6.12.0-arm+").exists())
        self.assertEqual((target_boot / "Image-6.12.0-arm+").read_bytes(), b"ARM_KERNEL_IMAGE")

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_and_install_kernel_in_tree(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo_intree"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")
        (repo_dir / ".config").write_text("CONFIG_IN_TREE=y\n", encoding="utf-8")

        target_root = self.root_dir / "target_root_intree"
        target_boot = target_root / "boot"
        target_boot.mkdir(parents=True)

        ran_commands = []

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            ran_commands.append(cmd_list)
            if "rev-parse" in cmd_list:
                return MagicMock(returncode=0)
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-intree\n")
            if any("-j" in str(c) for c in cmd_list):
                (repo_dir / "arch" / "x86" / "boot").mkdir(parents=True, exist_ok=True)
                (repo_dir / "arch" / "x86" / "boot" / "bzImage").write_bytes(b"INTREE_IMAGE")
                (repo_dir / "System.map").write_bytes(b"MAP")
                return MagicMock(returncode=0)
            if "modules_install" in cmd_list:
                return MagicMock(returncode=0)
            if cmd_list[0] == "cp":
                src = pathlib.Path(cmd_list[1])
                dst = pathlib.Path(cmd_list[2])
                if src.exists():
                    dst.write_bytes(src.read_bytes())
                return MagicMock(returncode=0)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
            clean=True,
        )

        self.assertEqual(kver, "6.12.0-intree")
        # In-tree build should not contain O= parameter
        make_compile = [c for c in ran_commands if any("-j" in x for x in c)][0]
        self.assertFalse(any(x.startswith("O=") for x in make_compile))
        # clean=True should invoke make clean
        clean_calls = [c for c in ran_commands if "clean" in c]
        self.assertTrue(len(clean_calls) > 0)

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_and_install_kernel_custom_config_file(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo_custom_cfg"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")

        custom_cfg = self.root_dir / "my_custom.config"
        custom_cfg.write_text("CONFIG_CUSTOM=y\n", encoding="utf-8")

        target_root = self.root_dir / "target_root_custom_cfg"
        target_boot = target_root / "boot"
        target_boot.mkdir(parents=True)

        ran_olddefconfig = []

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if "rev-parse" in cmd_list:
                return MagicMock(returncode=0)
            if "olddefconfig" in cmd_list:
                ran_olddefconfig.append(True)
                return MagicMock(returncode=0)
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-custom-cfg\n")
            if any("-j" in str(c) for c in cmd_list):
                for c in cmd_list:
                    if str(c).startswith("O="):
                        bdir = pathlib.Path(str(c)[2:])
                        (bdir / "arch" / "x86" / "boot").mkdir(parents=True, exist_ok=True)
                        (bdir / "arch" / "x86" / "boot" / "bzImage").write_bytes(b"IMAGE")
                        (bdir / "System.map").write_bytes(b"MAP")
                return MagicMock(returncode=0)
            if "modules_install" in cmd_list:
                return MagicMock(returncode=0)
            if cmd_list[0] == "cp":
                src = pathlib.Path(cmd_list[1])
                dst = pathlib.Path(cmd_list[2])
                if src.exists():
                    dst.write_bytes(src.read_bytes())
                return MagicMock(returncode=0)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
            kernel_config=str(custom_cfg),
        )

        self.assertEqual(kver, "6.12.0-custom-cfg")
        self.assertTrue(ran_olddefconfig)

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_kernel_compile_failure(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo_fail"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")

        target_root = self.root_dir / "target_root_fail"
        target_root.mkdir()

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if "rev-parse" in cmd_list or "defconfig" in cmd_list:
                return MagicMock(returncode=0)
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-fail\n")
            if any("-j" in str(c) for c in cmd_list):
                return MagicMock(returncode=2)  # Compilation fails
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
        )
        self.assertIsNone(kver)

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.check_kernel_build_dependencies")
    @patch("mama.builder.subprocess.run")
    def test_compile_kernel_modules_failure(self, mock_run, mock_deps, mock_root):
        repo_dir = self.root_dir / "linux_repo_mod_fail"
        repo_dir.mkdir()
        (repo_dir / "Makefile").write_text("all:\n", encoding="utf-8")

        target_root = self.root_dir / "target_root_mod_fail"
        target_root.mkdir()

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if "rev-parse" in cmd_list or "defconfig" in cmd_list:
                return MagicMock(returncode=0)
            if "kernelrelease" in cmd_list:
                return MagicMock(returncode=0, stdout="6.12.0-fail\n")
            if any("-j" in str(c) for c in cmd_list):
                return MagicMock(returncode=0)
            if "modules_install" in cmd_list:
                return MagicMock(returncode=1)  # modules_install fails
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        kver = compile_and_install_kernel(
            str(repo_dir),
            target_root,
            "x86_64",
        )
        self.assertIsNone(kver)

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.compile_and_install_kernel")
    @patch("mama.builder.chroot_mounts")
    @patch("mama.builder.check_required_packagemanager")
    @patch("mama.builder.Os.lock")
    @patch("mama.builder.Util.get_directory_contents")
    @patch("mama.builder.subprocess.run")
    def test_run_os_build_script_with_kernel_repo(
        self,
        mock_run,
        mock_dir_contents,
        mock_lock,
        mock_pkgmgr,
        mock_chroot,
        mock_compile,
        mock_root,
    ):
        mock_dir_contents.side_effect = [
            ["x86_64"],              # archs
            ["x86_64/leap-16.0"],     # oses
        ]
        mock_compile.return_value = "6.12.0-custom"

        dracut_calls = []

        def run_side_effect(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if "kiwi-ng" in cmd_list:
                # Mock Kiwi rootfs preparation: create /boot with config and initrd
                tmp_dir = pathlib.Path("/dev/shm/mama-kiwi-x86_64-leap-16.0")
                boot = tmp_dir / "boot"
                boot.mkdir(parents=True, exist_ok=True)
                (boot / "config-6.4.0-default").write_text("CONFIG=y\n", encoding="utf-8")
                (boot / "config-6.12.0-custom").write_text("CONFIG=y\n", encoding="utf-8")
                (boot / "vmlinuz-6.12.0-custom").write_bytes(b"VMLINUZ")
                (boot / "initrd-6.12.0-custom").write_bytes(b"INITRD")
                return MagicMock(returncode=0)
            if "dracut" in cmd_list:
                dracut_calls.append(cmd_list)
                return MagicMock(returncode=0)
            return MagicMock(returncode=0)

        mock_run.side_effect = run_side_effect

        from mama.builder import run_os_build_script

        run_os_build_script(
            arch="x86_64",
            os_name="leap-16.0",
            kernel_repo="/path/to/linux.git",
        )

        mock_compile.assert_called_once()
        # Ensure dracut was invoked for the custom kernel
        custom_dracut = [c for c in dracut_calls if "6.12.0-custom" in c]
        self.assertTrue(len(custom_dracut) > 0)

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.compile_and_install_kernel", return_value="6.12.0-deploy-test")
    @patch("mama.builder.chroot_mounts")
    @patch("mama.builder.subprocess.run")
    def test_deploy_kernel_to_rootfs_success(self, mock_run, mock_chroot, mock_compile, mock_root):
        target_root = self.root_dir / "target_rootfs"
        boot_dir = target_root / "boot"
        boot_dir.mkdir(parents=True)
        (boot_dir / "initrd-6.12.0-deploy-test").write_bytes(b"INITRD")

        mock_run.return_value = MagicMock(returncode=0)

        kver = deploy_kernel_to_rootfs(
            repo_path_str="/path/to/linux.git",
            target_rootfs=target_root,
            arch="x86_64",
        )

        self.assertEqual(kver, "6.12.0-deploy-test")
        mock_compile.assert_called_once()
        # Verify dracut command was called in chroot
        dracut_calls = [c for c in mock_run.call_args_list if "dracut" in [str(x) for x in c[0][0]]]
        self.assertEqual(len(dracut_calls), 1)

    @patch("mama.builder.compile_and_install_kernel", return_value=None)
    def test_deploy_kernel_to_rootfs_compile_fails(self, mock_compile):
        target_root = self.root_dir / "target_rootfs"
        kver = deploy_kernel_to_rootfs(
            repo_path_str="/path/to/linux.git",
            target_rootfs=target_root,
            arch="x86_64",
        )
        self.assertIsNone(kver)

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.compile_and_install_kernel", return_value="6.12.0-test")
    @patch("mama.builder.chroot_mounts")
    @patch("mama.builder.subprocess.run")
    def test_deploy_kernel_to_rootfs_dracut_fails(self, mock_run, mock_chroot, mock_compile, mock_root):
        target_root = self.root_dir / "target_rootfs"
        mock_run.return_value = MagicMock(returncode=1)  # dracut fails

        kver = deploy_kernel_to_rootfs(
            repo_path_str="/path/to/linux.git",
            target_rootfs=target_root,
            arch="x86_64",
        )
        self.assertIsNone(kver)

    @patch("mama.cli_commands.select_machine")
    def test_cmd_install_kernel_running_fails(self, mock_select):
        from mama.cli_commands import cmd_install_kernel
        from mama.machine import Machine

        mock_mach = MagicMock(spec=Machine)
        mock_mach.name = "box1"
        mock_mach.get_state.return_value = "online"
        mock_select.return_value = mock_mach

        with self.assertRaises(SystemExit):
            cmd_install_kernel("box1", "/path/to/linux.git")

    @patch("mama.cli_commands.select_machine")
    def test_cmd_install_kernel_no_os_fails(self, mock_select):
        from mama.cli_commands import cmd_install_kernel
        from mama.machine import Machine

        mock_mach = MagicMock(spec=Machine)
        mock_mach.name = "box1"
        mock_mach.get_state.return_value = "offline"
        mock_mach.os = ""
        mock_select.return_value = mock_mach

        with self.assertRaises(SystemExit):
            cmd_install_kernel("box1", "/path/to/linux.git")

    @patch("mama.cli_commands.config.MAMA_PATH")
    @patch("mama.cli_commands.select_machine")
    def test_cmd_install_kernel_missing_rootfs_fails(self, mock_select, mock_mama_path):
        from mama.cli_commands import cmd_install_kernel
        from mama.machine import Machine

        mock_mama_path.__str__ = MagicMock(return_value=str(self.root_dir))
        mock_mach = MagicMock(spec=Machine)
        mock_mach.name = "box1"
        mock_mach.get_state.return_value = "offline"
        mock_mach.os = "x86_64/leap-16.0"
        mock_select.return_value = mock_mach

        with patch("pathlib.Path.is_dir", return_value=False):
            with self.assertRaises(SystemExit):
                cmd_install_kernel("box1", "/path/to/linux.git")

    @patch("mama.cli_commands.deploy_kernel_to_rootfs", return_value="6.12.0-install-cmd")
    @patch("mama.cli_commands.select_machine")
    def test_cmd_install_kernel_success_sets_kernel(self, mock_select, mock_deploy):
        from mama.cli_commands import cmd_install_kernel
        from mama.machine import Machine

        mock_mach = MagicMock(spec=Machine)
        mock_mach.name = "box1"
        mock_mach.get_state.return_value = "offline"
        mock_mach.os = "x86_64/leap-16.0"
        mock_mach.arch = "x86_64"
        mock_select.return_value = mock_mach

        with patch("pathlib.Path.is_dir", return_value=True):
            cmd_install_kernel("box1", "/path/to/linux.git")

        mock_deploy.assert_called_once()
        mock_mach.set.assert_called_once_with("kernel", "6.12.0-install-cmd")

    @patch("mama.cli_commands.deploy_kernel_to_rootfs", return_value="6.12.0-install-cmd")
    @patch("mama.cli_commands.select_machine")
    def test_cmd_install_kernel_no_set_default(self, mock_select, mock_deploy):
        from mama.cli_commands import cmd_install_kernel
        from mama.machine import Machine

        mock_mach = MagicMock(spec=Machine)
        mock_mach.name = "box1"
        mock_mach.get_state.return_value = "offline"
        mock_mach.os = "x86_64/leap-16.0"
        mock_mach.arch = "x86_64"
        mock_select.return_value = mock_mach

        with patch("pathlib.Path.is_dir", return_value=True):
            cmd_install_kernel("box1", "/path/to/linux.git", no_set_default=True)

        mock_deploy.assert_called_once()
        mock_mach.set.assert_not_called()

    @patch("mama.builder.subprocess.run")
    @patch("mama.machine.Machine.get_by_name")
    @patch("mama.os_mgr.Arch.is_buildable", return_value=True)
    @patch("mama.os_mgr.Os.is_buildable", return_value=True)
    def test_build_os_reports_delegated_build_result(
        self, mock_os_ok, mock_arch_ok, mock_mach, mock_run
    ):
        mock_builder = MagicMock(spec=Machine)
        mock_builder.only_vm = False
        mock_builder.name = "worker1"
        mock_mach.return_value = mock_builder

        mock_run.return_value = MagicMock(returncode=0)
        self.assertTrue(build_os(arch="x86_64", os_name="leap-16.0", builder="worker1"))

        mock_run.return_value = MagicMock(returncode=1)
        self.assertFalse(build_os(arch="x86_64", os_name="leap-16.0", builder="worker1"))

    @patch("mama.builder.Util.is_root", return_value=True)
    @patch("mama.builder.Os.lock")
    @patch("mama.builder.check_required_packagemanager")
    @patch("mama.builder.subprocess.run")
    def test_run_os_build_script_fails_and_keeps_old_os_when_kiwi_fails(
        self, mock_run, mock_pkgmgr, mock_lock, mock_is_root
    ):
        (self.root_dir / "os-descriptions" / "x86_64" / "leap-16.0").mkdir(parents=True)
        mock_run.return_value = MagicMock(returncode=1)

        with patch("mama.builder.config.MAMA_PATH", str(self.root_dir)):
            self.assertFalse(run_os_build_script("x86_64", "leap-16.0"))

        commands = [c[0][0] for c in mock_run.call_args_list]
        self.assertTrue(any("kiwi-ng" in cmd for cmd in commands))
        target = str(self.root_dir / "os" / "x86_64" / "leap-16.0")
        self.assertFalse(any(target in cmd for cmd in commands))


if __name__ == "__main__":
    unittest.main()
