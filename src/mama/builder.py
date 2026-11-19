from __future__ import annotations

import contextlib
import hashlib
import os
import pathlib
import shutil
import socket
import subprocess
import tempfile
import time
from typing import Optional, Union
import xml.etree.ElementTree as ET

from rich.console import Console

from . import config
from .logger import debug, error, fatal, out
from .machine import Machine
from .os_mgr import Arch, Os
from .util import Util


@contextlib.contextmanager
def chroot_mounts(root_dir: pathlib.Path):
    """Safely mount procfs and sysfs inside a chroot rootfs and guarantee unmounting on block exit."""
    sudo_prefix = [] if Util.is_root() else ["sudo"]
    proc_dir = root_dir / "proc"
    sys_dir = root_dir / "sys"
    proc_dir.mkdir(parents=True, exist_ok=True)
    sys_dir.mkdir(parents=True, exist_ok=True)

    mounted: list[pathlib.Path] = []
    try:
        res = subprocess.run(sudo_prefix + ["mount", "-t", "proc", "/proc", str(proc_dir)])
        if res.returncode != 0:
            error(f"Failed to mount procfs to {proc_dir}")
            return
        mounted.append(proc_dir)

        res = subprocess.run(sudo_prefix + ["mount", "-t", "sysfs", "sysfs", str(sys_dir)])
        if res.returncode != 0:
            error(f"Failed to mount sysfs to {sys_dir}")
            return
        mounted.append(sys_dir)

        yield
    finally:
        for m in reversed(mounted):
            try:
                res = subprocess.run(sudo_prefix + ["umount", str(m)])
                if res.returncode != 0:
                    error(f"Failed to umount {m}")
            except Exception:
                pass


def build_os(
    arch: str,
    os_name: str,
    builder: Union[Machine, str] = "os-builder",
    packages: str = "",
    kernel_repo: Optional[str] = None,
    kernel_branch: Optional[str] = None,
    kernel_config: Optional[str] = None,
    clean: bool = False,
    optional_packages: str = "",
) -> bool:
    """
    Build a deployable OS locally or delegate to a designated worker/builder
    machine. Optional packages are only installed if a repository of the OS
    provides them. Returns True if the OS was built.
    """
    if not Arch.is_buildable(arch):
        fatal(f"Invalid architecture: {arch}")

    if not Os.is_buildable(arch, os_name):
        fatal(f"Invalid os: {arch}/{os_name}")

    # Checked here so builds delegated to a builder machine get the result
    merged = add_optional_packages(arch, os_name, packages, optional_packages)
    if merged is None:
        return False
    packages = merged

    if kernel_repo:
        # Custom kernel repository must be built locally on the MAMA server
        out(f"Building OS '{arch}/{os_name}' with custom kernel from '{kernel_repo}' on MAMA server...")
        return run_os_build_script(
            arch,
            os_name,
            packages=packages,
            kernel_repo=kernel_repo,
            kernel_branch=kernel_branch,
            kernel_config=kernel_config,
            clean=clean,
        )

    if isinstance(builder, Machine):
        builder_mach = builder
    else:
        builder_mach = Machine.get_by_name(str(builder)) or Machine.find_by_mac(str(builder))

    if not isinstance(builder_mach, Machine):
        fatal(f"Invalid builder machine: {builder}")

    mama_arch = subprocess.check_output(["uname", "-p"], text=True).strip()
    sudo_prefix = [] if Util.is_root() else ["sudo"]

    if mama_arch == arch and builder_mach.only_vm:
        return run_os_build_script(arch, os_name, packages=packages, clean=clean)

    cmd = sudo_prefix + ["mama", "job", "os-builder", "run", builder_mach.name, arch, os_name]
    if packages:
        cmd.extend(["--args", packages])
    if subprocess.run(cmd).returncode != 0:
        error(f"Failed to build os {arch}/{os_name} on {builder_mach.name}")
        return False
    return True


def is_proxy_available(host: str, port: int, timeout: float = 0.5) -> bool:
    """Quick socket check to verify if a package proxy daemon is listening."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_kiwi_proxy_args() -> list[str]:
    """Return kiwi --setenv arguments for the package proxy if enabled and reachable."""
    if not getattr(config, "PACKAGE_PROXY_ENABLED", False):
        return []

    proxy_host = getattr(config, "PACKAGE_PROXY_HOST", config.MAMA_HOST)
    proxy_port = getattr(config, "PACKAGE_PROXY_PORT", 3142)
    proxy_url = f"http://{proxy_host}:{proxy_port}"

    if not is_proxy_available(proxy_host, proxy_port):
        out(f"Notice: Package cache proxy at {proxy_url} is unreachable. Proceeding with direct download.")
        return []

    return [
        f"--setenv=http_proxy={proxy_url}",
        f"--setenv=https_proxy={proxy_url}",
        f"--setenv=HTTP_PROXY={proxy_url}",
        f"--setenv=HTTPS_PROXY={proxy_url}",
    ]


def find_description_file(desc: pathlib.Path) -> Optional[pathlib.Path]:
    """Return the kiwi XML file of an OS description, if it has one."""
    for cand in ("appliance.kiwi", "config.xml"):
        p = desc / cand
        if p.exists():
            return p
    return None


def get_packagemanager(xml_file: pathlib.Path) -> str:
    """Return the package manager a kiwi description uses (zypper if not set)."""
    pm_el = ET.parse(xml_file).getroot().find(".//packagemanager")
    if pm_el is not None and pm_el.text:
        return pm_el.text.strip().lower()
    return "zypper"


def check_required_packagemanager(desc: pathlib.Path) -> None:
    """Verify that the host has the required package manager installed before spawning Kiwi."""
    xml_file = find_description_file(desc)
    if not xml_file:
        return

    try:
        pm_name = get_packagemanager(xml_file)
    except Exception:
        return

    binary_map = {
        "zypper": ["zypper"],
        "dnf5": ["dnf5"],
        "dnf4": ["dnf", "dnf4"],
        "dnf": ["dnf", "dnf5"],
        "apt": ["apt-get", "apt"],
        "pacman": ["pacman"],
        "apk": ["apk"],
        "microdnf": ["microdnf"],
    }
    candidates = binary_map.get(pm_name, [pm_name])
    if not any(shutil.which(cmd) for cmd in candidates):
        pkg_suggestion = "dnf5" if pm_name == "dnf5" else ("dnf" if "dnf" in pm_name else pm_name)
        fatal(
            f"Package manager '{pm_name}' is required by {desc.name} but was not found on this host.\n"
            f"Install it on the host with: sudo zypper install {pkg_suggestion}"
        )



# Repository metadata cache shared with kiwi, which bind mounts /var/cache/kiwi
# into the image root while building. Using it for the optional package check
# means the metadata kiwi needs is usually already fresh.
KIWI_ZYPPER_CACHE = pathlib.Path("/var/cache/kiwi/zypper")
# zypper's exit code when a search finds nothing
ZYPPER_EXIT_INF_CAP_NOT_FOUND = 104


def get_description_repositories(xml_file: pathlib.Path) -> list[tuple[str, str]]:
    """
    Return (alias, url) for each repository of a kiwi description, with
    kiwi's own URI schemes such as obs:// translated the way kiwi does it.
    """
    from kiwi.system.uri import Uri

    repos = []
    for repo in ET.parse(xml_file).getroot().iter("repository"):
        source = repo.find("source")
        if source is None or not source.get("path"):
            continue
        url = Uri(source.get("path"), repo.get("type", "rpm-md")).translate(check_build_environment=False)
        if url.startswith("/"):
            url = f"dir://{url}"
        alias = repo.get("alias") or f"mama-{hashlib.sha1(url.encode()).hexdigest()[:8]}"
        repos.append((alias, url))
    return repos


def find_optional_packages(arch: str, os_name: str, packages: list[str]) -> Optional[list[str]]:
    """
    Return the packages that a repository of the OS description provides,
    by package name or capability like kiwi resolves them. Returns None if
    the repositories could not be checked.
    """
    desc = pathlib.Path(config.MAMA_PATH) / "os-descriptions" / arch / os_name
    xml_file = find_description_file(desc)
    if not xml_file:
        error(f"No kiwi description found in {desc}")
        return None

    try:
        pm_name = get_packagemanager(xml_file)
        repos = get_description_repositories(xml_file)
    except Exception as e:
        error(f"Failed to read the repositories of {arch}/{os_name}: {e}")
        return None

    if pm_name != "zypper":
        error(f"Optional packages are only supported for zypper based OSes, {arch}/{os_name} uses {pm_name}")
        return None

    sudo_prefix = [] if Util.is_root() else ["sudo"]
    root = pathlib.Path(tempfile.mkdtemp(prefix=f"mama-optional-{arch}-{os_name}-"))
    try:
        # Search the packages of the OS's architecture, not the host's
        zypp_conf = root / "zypp.conf"
        zypp_conf.write_text(f"[main]\narch = {arch}\n")
        zypper = sudo_prefix + [
            "zypper", "--non-interactive", "--gpg-auto-import-keys",
            "--root", str(root),
            "--config", str(zypp_conf),
            "--reposd-dir", str(root / "repos.d"),
            "--cache-dir", str(KIWI_ZYPPER_CACHE),
            "--raw-cache-dir", str(KIWI_ZYPPER_CACHE / "raw"),
            "--solv-cache-dir", str(KIWI_ZYPPER_CACHE / "solv"),
        ]

        for alias, url in repos:
            res = subprocess.run(zypper + ["addrepo", "--no-check", "--no-gpgcheck", url, alias], capture_output=True, text=True)
            if res.returncode != 0:
                error(f"Failed to add repository {alias} ({url}): {res.stderr.strip()}")
                return None

        out(f"Refreshing repositories of {arch}/{os_name} to check optional packages")
        res = subprocess.run(zypper + ["refresh"], capture_output=True, text=True)
        if res.returncode != 0:
            error(f"Failed to refresh repositories of {arch}/{os_name}: {res.stderr.strip()}")
            return None

        found = []
        for pkg in packages:
            res = subprocess.run(
                zypper + ["--no-refresh", "--disable-system-resolvables", "search", "--provides", "--match-exact", "-t", "package", pkg],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                found.append(pkg)
            elif res.returncode == ZYPPER_EXIT_INF_CAP_NOT_FOUND:
                out(f"Skipping optional package {pkg}: not found in any repository of {arch}/{os_name}")
            else:
                error(f"Failed to search for optional package {pkg}: {res.stderr.strip()}")
                return None
        return found
    finally:
        subprocess.run(sudo_prefix + ["rm", "-Rf", str(root)])


def add_optional_packages(arch: str, os_name: str, packages: str, optional_packages: str) -> Optional[str]:
    """
    Return packages extended with the optional packages that are available
    for the OS, or None if that could not be checked.
    """
    if not optional_packages.split():
        return packages
    found = find_optional_packages(arch, os_name, optional_packages.split())
    if found is None:
        return None
    return " ".join(packages.split() + found)

KERNEL_ARCH_MAP = {
    "x86_64": "x86_64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "ppc64le": "powerpc",
    "riscv64": "riscv",
}


def check_kernel_build_dependencies() -> None:
    """Verify that essential host tools for compiling the Linux kernel are present."""
    missing = []
    for tool in ["make", "gcc", "flex", "bison", "bc"]:
        if not shutil.which(tool):
            missing.append(tool)
    if missing:
        fatal(
            f"Missing host tools required to compile Linux kernel: {', '.join(missing)}\n"
            f"Please install build tools on the host (e.g. sudo zypper install {' '.join(missing)} libelf-devel openssl-devel)"
        )


def sanitize_kernel_config(scripts_cfg: pathlib.Path, cfg_file: pathlib.Path) -> None:
    """Clear distro-specific keys and certs from .config so compilation succeeds on local host."""
    if not scripts_cfg.is_file() or not cfg_file.is_file():
        return
    subprocess.run(["sh", str(scripts_cfg), "--file", str(cfg_file), "--set-str", "SYSTEM_TRUSTED_KEYS", ""], capture_output=True)
    subprocess.run(["sh", str(scripts_cfg), "--file", str(cfg_file), "--set-str", "SYSTEM_REVOCATION_KEYS", ""], capture_output=True)
    subprocess.run(["sh", str(scripts_cfg), "--file", str(cfg_file), "--undefine", "MODULE_SIG_KEY"], capture_output=True)


def compile_and_install_kernel(
    repo_path_str: str,
    target_rootfs: pathlib.Path,
    arch: str,
    kernel_branch: Optional[str] = None,
    kernel_config: Optional[str] = None,
    clean: bool = False,
) -> Optional[str]:
    """Compile Linux kernel from git repository and install modules and boot files into target_rootfs."""
    check_kernel_build_dependencies()

    repo_path = pathlib.Path(repo_path_str).resolve()
    if not repo_path.is_dir():
        error(f"Kernel repository path does not exist or is not a directory: {repo_path}")
        return None

    # Verify that it is a git repository
    git_check = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if git_check.returncode != 0:
        error(f"'{repo_path}' is not a valid git repository")
        return None

    if kernel_branch:
        cur_branch = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if cur_branch != kernel_branch:
            out(f"Checking out '{kernel_branch}' in {repo_path}...")
            co = subprocess.run(
                ["git", "-C", str(repo_path), "checkout", kernel_branch],
                capture_output=True,
                text=True,
            )
            if co.returncode != 0:
                error(f"Failed to checkout ref '{kernel_branch}' in {repo_path}:\n{co.stderr.strip()}")
                return None

    if not (repo_path / "Makefile").is_file():
        error(f"'{repo_path}' does not contain a Linux kernel Makefile")
        return None

    is_in_tree = (repo_path / ".config").exists() or (repo_path / "include" / "config").exists()
    karch = KERNEL_ARCH_MAP.get(arch, arch)

    if is_in_tree:
        build_dir = repo_path
        make_cmd = ["make", f"-C{repo_path}", f"ARCH={karch}"]
        if clean:
            out(f"Cleaning in-tree build directory: {build_dir}")
            subprocess.run(make_cmd + ["clean"])
    else:
        kbuild_root = pathlib.Path(config.MAMA_PATH) / "storage" / "kbuild"
        repo_hash = hashlib.sha256(str(repo_path).encode("utf-8")).hexdigest()[:8]
        dir_name = f"{repo_path.name}-{repo_hash}-{arch}"
        try:
            kbuild_root.mkdir(parents=True, exist_ok=True)
            build_dir = kbuild_root / dir_name
        except OSError:
            build_dir = pathlib.Path(f"/tmp/mama-kbuild-{dir_name}")

        if clean and build_dir.exists():
            out(f"Cleaning build directory: {build_dir}")
            shutil.rmtree(build_dir, ignore_errors=True)

        build_dir.mkdir(parents=True, exist_ok=True)
        make_cmd = ["make", f"-C{repo_path}", f"O={build_dir}", f"ARCH={karch}"]

    console = Console()
    sudo_prefix = [] if Util.is_root() else ["sudo"]

    try:
        # Step 1: Configure the kernel
        cfg_file = build_dir / ".config"
        scripts_cfg = repo_path / "scripts" / "config"

        if kernel_config:
            kcfg_path = pathlib.Path(kernel_config)
            if kcfg_path.is_file():
                out(f"Using custom kernel config file: {kcfg_path}")
                shutil.copy(kcfg_path, cfg_file)
                sanitize_kernel_config(scripts_cfg, cfg_file)
                res = subprocess.run(make_cmd + ["olddefconfig"])
            else:
                out(f"Configuring kernel with target '{kernel_config}'...")
                res = subprocess.run(make_cmd + [kernel_config])
                sanitize_kernel_config(scripts_cfg, cfg_file)
            if res.returncode != 0:
                error(f"Failed to configure kernel with config '{kernel_config}'")
                return None
        elif not cfg_file.exists():
            stock_configs = list((target_rootfs / "boot").glob("config-*"))
            if stock_configs:
                out(f"Reusing stock OS kernel config: {stock_configs[0].name}")
                shutil.copy(stock_configs[0], cfg_file)
                sanitize_kernel_config(scripts_cfg, cfg_file)
                res = subprocess.run(make_cmd + ["olddefconfig"])
            else:
                out("No config specified or found; running defconfig...")
                res = subprocess.run(make_cmd + ["defconfig"])
                sanitize_kernel_config(scripts_cfg, cfg_file)
            if res.returncode != 0:
                error("Failed to generate kernel configuration")
                return None
        else:
            if clean:
                sanitize_kernel_config(scripts_cfg, cfg_file)
                subprocess.run(make_cmd + ["olddefconfig"])

        # Step 2: Determine kernel release string
        res = subprocess.run(make_cmd + ["-s", "kernelrelease"], capture_output=True, text=True)
        custom_kver = res.stdout.strip()
        if res.returncode != 0 or not custom_kver:
            error(f"Failed to determine kernel release version: {res.stderr.strip()}")
            return None

        # Step 3: Compile kernel and modules
        nproc = str(os.cpu_count() or 4)
        out(f"Compiling custom Linux kernel {custom_kver} ({nproc} cores)...")
        res = subprocess.run(make_cmd + [f"-j{nproc}"])
        if res.returncode != 0:
            error("Failed to compile custom kernel")
            return None

        # Step 4: Install modules into target rootfs
        out(f"Installing kernel modules for {custom_kver}...")
        res = subprocess.run(
            sudo_prefix + make_cmd + [f"INSTALL_MOD_PATH={target_rootfs}", "modules_install"]
        )
        if res.returncode != 0:
            error("Failed to install kernel modules into rootfs")
            return None

        # Step 5: Install kernel image, System.map, and config into target rootfs /boot
        boot_dir = target_rootfs / "boot"
        subprocess.run(sudo_prefix + ["mkdir", "-p", str(boot_dir)], check=True)

        if arch in ("aarch64", "arm64"):
            img_candidate = build_dir / "arch" / "arm64" / "boot" / "Image"
            target_img_name = f"Image-{custom_kver}"
        elif arch == "ppc64le":
            img_candidate = build_dir / "vmlinux"
            target_img_name = f"vmlinux-{custom_kver}"
        else:
            img_candidate = build_dir / "arch" / "x86" / "boot" / "bzImage"
            target_img_name = f"vmlinuz-{custom_kver}"

        if not img_candidate.is_file():
            fallbacks = [
                build_dir / "arch" / "x86" / "boot" / "bzImage",
                build_dir / "arch" / "arm64" / "boot" / "Image",
                build_dir / "vmlinux",
            ]
            for fb in fallbacks:
                if fb.is_file():
                    img_candidate = fb
                    break

        if not img_candidate.is_file():
            error(f"Compiled kernel image not found in {build_dir}")
            return None

        out(f"Installing {img_candidate.name} as {target_img_name}...")
        res = subprocess.run(sudo_prefix + ["cp", str(img_candidate), str(boot_dir / target_img_name)])
        if res.returncode != 0:
            error("Failed to copy kernel image to target /boot")
            return None

        sys_map = build_dir / "System.map"
        if sys_map.is_file():
            subprocess.run(sudo_prefix + ["cp", str(sys_map), str(boot_dir / f"System.map-{custom_kver}")])

        if cfg_file.is_file():
            subprocess.run(sudo_prefix + ["cp", str(cfg_file), str(boot_dir / f"config-{custom_kver}")])

        return custom_kver

    except Exception:
        raise


def deploy_kernel_to_rootfs(
    repo_path_str: str,
    target_rootfs: pathlib.Path,
    arch: str,
    kernel_branch: Optional[str] = None,
    kernel_config: Optional[str] = None,
    clean: bool = False,
) -> Optional[str]:
    """Compile and install custom kernel into target_rootfs, generate initramfs with dracut, and set permissions."""
    custom_kver = compile_and_install_kernel(
        repo_path_str=repo_path_str,
        target_rootfs=target_rootfs,
        arch=arch,
        kernel_branch=kernel_branch,
        kernel_config=kernel_config,
        clean=clean,
    )
    if not custom_kver:
        return None

    console = Console()
    sudo_prefix = [] if Util.is_root() else ["sudo"]

    with console.status("[bold cyan]Mounting procfs and sysfs...[/bold cyan]"):
        pass

    with chroot_mounts(target_rootfs):
        with console.status(f"[bold cyan]Generating initramfs with dracut for custom kernel {custom_kver}...[/bold cyan]"):
            res = subprocess.run(
                sudo_prefix + ["chroot", str(target_rootfs), "dracut", "-f", f"/boot/initrd-{custom_kver}", "--kver", custom_kver]
            )

        if res.returncode != 0:
            error(f"Failed to run dracut -f for custom kernel {custom_kver} inside chroot")
            return None

        custom_initrd = target_rootfs / "boot" / f"initrd-{custom_kver}"
        if custom_initrd.exists():
            try:
                t = time.time() + 5
                os.utime(custom_initrd, (t, t))
            except OSError:
                subprocess.run(sudo_prefix + ["touch", str(custom_initrd)])

    boot_dir = target_rootfs / "boot"
    if boot_dir.is_dir():
        boot_files = [f for f in boot_dir.iterdir() if f.is_file()]
        if boot_files:
            chmod_args = [str(f) for f in boot_files]
            subprocess.run(sudo_prefix + ["chmod", "644"] + chmod_args)

    return custom_kver


def run_os_build_script(
    arch: str,
    os_name: str,
    packages: str = "",
    kernel_repo: Optional[str] = None,
    kernel_branch: Optional[str] = None,
    kernel_config: Optional[str] = None,
    clean: bool = False,
    optional_packages: str = "",
) -> bool:
    """
    Execute local Kiwi-ng build, mount proc/sys, chroot dracut initramfs
    generation, and install authorized_keys. Optional packages are only
    installed if a repository of the OS provides them. Returns True if the
    OS was built.
    """

    desc_path = os.path.join(config.MAMA_PATH, "os-descriptions", "")
    archs = Util.get_directory_contents(desc_path, 1)
    oses = Util.get_directory_contents(desc_path, 2)

    if arch not in archs:
        fatal(f"Invalid architecture: {arch}")

    if f"{arch}/{os_name}" not in oses:
        fatal(f"Invalid os: {arch}/{os_name}")

    merged = add_optional_packages(arch, os_name, packages, optional_packages)
    if merged is None:
        return False
    packages_list = [f"--add-package={p}" for p in merged.split()]

    target = pathlib.Path(config.MAMA_PATH) / "os" / arch / os_name
    desc = pathlib.Path(config.MAMA_PATH) / "os-descriptions" / arch / os_name
    check_required_packagemanager(desc)

    tmp_dir = pathlib.Path(f"/dev/shm/mama-kiwi-{arch}-{os_name}")
    sudo_prefix = [] if Util.is_root() else ["sudo"]

    with Os.lock(arch, os_name, shared=False):
        subprocess.run(sudo_prefix + ["rm", "-Rf", str(tmp_dir)])

        kiwi_cmd = (
            sudo_prefix
            + ["kiwi-ng"]
            + get_kiwi_proxy_args()
            + [
                "--debug",
                "system",
                "prepare",
                "--description",
                str(desc),
                "--root",
                str(tmp_dir),
            ]
            + packages_list
        )

        console = Console()
        with console.status(f"[bold cyan]Building OS template {arch}/{os_name} with kiwi-ng...[/bold cyan]"):
            out(" ".join(kiwi_cmd))
            res = subprocess.run(kiwi_cmd)

        if res.returncode != 0:
            error("Failed to build os with kiwi")
            subprocess.run(sudo_prefix + ["rm", "-Rf", str(tmp_dir)])
            return False

        with console.status("[bold cyan]Mounting procfs and sysfs...[/bold cyan]"):
            pass

        with chroot_mounts(tmp_dir):
            config_files = list((tmp_dir / "boot").glob("config-*"))
            if not config_files and not kernel_repo:
                error("Failed to find /boot/config-*")
                subprocess.run(sudo_prefix + ["rm", "-Rf", str(tmp_dir)])
                return False

            for cfg in sorted(config_files):
                kver = cfg.name.split("config-", 1)[1]
                with console.status(f"[bold cyan]Generating initramfs with dracut (kernel {kver})...[/bold cyan]"):
                    res = subprocess.run(sudo_prefix + ["chroot", str(tmp_dir), "dracut", "-f", f"/boot/initrd-{kver}", "--kver", kver])

                if res.returncode != 0:
                    error(f"Failed to run dracut -f for {kver} inside chroot")
                    subprocess.run(sudo_prefix + ["rm", "-Rf", str(tmp_dir)])
                    return False

        if kernel_repo:
            custom_kver = deploy_kernel_to_rootfs(
                repo_path_str=kernel_repo,
                target_rootfs=tmp_dir,
                arch=arch,
                kernel_branch=kernel_branch,
                kernel_config=kernel_config,
                clean=clean,
            )
            if not custom_kver:
                error("Custom kernel build failed. Aborting OS build.")
                subprocess.run(sudo_prefix + ["rm", "-Rf", str(tmp_dir)])
                return False

        res = subprocess.run(sudo_prefix + ["rm", "-Rf", str(target)])
        if res.returncode != 0:
            fatal(f"Failed to remove old version of os: {target}")

        res = subprocess.run(sudo_prefix + ["mkdir", "-p", str(pathlib.Path(config.MAMA_PATH) / "os" / arch)])
        if res.returncode != 0:
            fatal("Failed to create target directory")

        out("Moving OS into place")
        res = subprocess.run(sudo_prefix + ["mv", str(tmp_dir), str(target)])
        if res.returncode != 0:
            error("Failed to store new os build")
            subprocess.run(sudo_prefix + ["rm", "-Rf", str(tmp_dir)])
            return False

        if (target / "boot").is_dir():
            boot_files = [f for f in (target / "boot").iterdir() if f.is_file()]
            if boot_files:
                chmod_args = [str(f) for f in boot_files]
                res = subprocess.run(sudo_prefix + ["chmod", "644"] + chmod_args)
                if res.returncode != 0:
                    fatal("Failed to change permission on boot files")

        auth_keys = pathlib.Path(config.MAMA_PATH) / "authorized_keys"
        res = subprocess.run(sudo_prefix + ["mkdir", "-p", str(target / "root" / ".ssh")])
        if res.returncode == 0 and auth_keys.exists():
            res = subprocess.run(sudo_prefix + ["cp", str(auth_keys), str(target / "root" / ".ssh/")])
            if res.returncode != 0:
                fatal("Failed to copy authorized_keys")

    out("OS build completed")
    return True
