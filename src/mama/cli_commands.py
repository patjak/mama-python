from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import pathlib
import re
import subprocess
import sys
import time
from typing import Any, Callable, List, Optional, Union

import questionary
from rich.console import Console
from rich.table import Table

from . import bmc
from . import config
from . import vm_mgr
from .bootinfo import bootinfo
from .builder import build_os, deploy_kernel_to_rootfs, run_os_build_script
from .cli_parser import format_duration
from .dhcp import DnsmasqManager
from .job import Job
from .job_queue import JobQueue
from .logger import Log, debug, error, fatal, out
from .machine import Machine
from .nfs import NfsManager
from .os_mgr import Arch, Os
from .repository import MachineRepository
from .util import Util


def select_machine(arg: Union[str, bool, None] = False) -> Union[Machine, bool]:
    Log.set_file(False)

    machs = Machine.get_all()
    m_found: Optional[Machine] = None

    if arg:
        arg_str = str(arg)
        for mach in machs:
            if arg_str == mach.name or arg_str == mach.mac:
                m_found = mach
                break

    if not m_found and arg:
        error(f"Machine with name/mac {arg} not found")
        return False

    if not arg:
        if not machs:
            error("No machines configured")
            return False

        choices = [
            f"{m.name} ({m.mac}) - state: {m.get_state()}, ip: {m.get_ip() or 'N/A'}"
            for m in machs
        ]
        ans = questionary.select("Select target machine:", choices=choices).ask()
        if not ans:
            return False
        target_name = ans.split(" ")[0]
        m_found = Machine.get_by_name(target_name)

    mach = Machine()
    if m_found:
        mach.fill_from_dict(m_found.to_dict())
        Log.set_file(mach.name)

    return mach


def select_os(mach: Machine) -> Os:
    path = os.path.join(config.MAMA_PATH, "machines", mach.name, "")
    oses = Util.get_directory_contents(path, 2)
    if "NONE/NONE" not in oses:
        oses.insert(0, "NONE/NONE")

    choices = [
        f"{os_item} (Skip PXE boot)" if os_item == "NONE/NONE" else os_item
        for os_item in oses
    ]
    ans = questionary.select(f"Select OS for {mach.name}:", choices=choices).ask()
    os_obj = Os()
    if ans:
        clean_os = ans.split(" ")[0]
        parts = clean_os.split("/", 1)
        os_obj.arch = parts[0]
        os_obj.os = parts[1] if len(parts) > 1 else ""
    return os_obj


def list_kernels(mach: Machine) -> None:
    kernels = mach.get_kernels()

    console = Console()
    table = Table(
        title=f"Available Kernels: {mach.name}",
        header_style="bold cyan",
        border_style="bright_blue",
    )
    table.add_column("No.", justify="right", style="dim")
    table.add_column("Kernel", style="bold white")
    table.add_column("Last Modified", style="green")

    i = 1
    for kernel, date_str in kernels.items():
        table.add_row(str(i), kernel, date_str)
        i += 1

    table.add_row(str(i), "[bold yellow]Latest[/bold yellow]", "[dim]Auto-detect newest[/dim]")
    console.print(table)


def select_kernel(mach: Machine) -> str:
    kernels = mach.get_kernels()

    latest = ""
    latest_date = ""

    for name, date_str in kernels.items():
        if date_str >= latest_date:
            latest_date = date_str
            latest = name

    choices = [
        f"{name} (Modified: {date_str})"
        for name, date_str in kernels.items()
    ]
    choices.append("Latest (Auto-detect newest)")

    ans = questionary.select(f"Select Kernel for {mach.name}:", choices=choices).ask()
    if not ans:
        return ""

    selected_kernel = ans.split(" ")[0]
    if selected_kernel.lower() == "latest":
        return latest
    return selected_kernel


def cmd_list(
    item: Union[str, bool, None] = "machines",
    target: Union[str, bool, None] = False,
    fast: bool = False,
    verbose: bool = False,
) -> None:
    """Unified listing handler for machines, OS templates, kernels, and resources."""
    if isinstance(item, bool):
        fast = item
        item = "machines"

    item_str = str(item).lower() if item else "machines"

    if item_str == "os":
        cmd_list_os(m=target)
        return

    if item_str in ("kernels", "kernel"):
        if not target:
            mach = select_machine()
            if not isinstance(mach, Machine):
                return
            target = mach.name
        cmd_list_kernel(str(target))
        return

    if item_str in ("resources", "resource", "res"):
        cmd_list_resources()
        return

    if item_str not in ("machines", "machine"):
        error(f"Unknown list target '{item}'. Choose from: machines, os, kernels, resources.")
        return

    if getattr(config, "DHCP_ENABLED", True):
        try:
            DnsmasqManager.sync_leases_to_db()
        except Exception as e:
            debug(f"Failed to sync DHCP leases: {e}")

    console = Console()
    if verbose:
        with console.status("[bold cyan]Measuring machine directory sizes...[/bold cyan]") as status:
            def on_progress(done: int, total: int) -> None:
                status.update(f"[bold cyan]Measuring machine directory sizes ({done}/{total})...[/bold cyan]")

            table = generate_machines_table(
                fast=fast, verbose=verbose, title="Configured Machines", show_size=True, on_progress=on_progress
            )
    else:
        table = generate_machines_table(fast=fast, verbose=verbose, title="Configured Machines")
    console.print(table)


def generate_machines_table(
    fast: bool = False,
    verbose: bool = False,
    title: str = "Configured Machines",
    show_size: bool = False,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Table:
    """Construct a Rich Table displaying current machine statuses, power, and active jobs."""
    table = Table(
        title=title,
        header_style="bold cyan",
        border_style="bright_blue",
        title_style="bold white",
    )
    table.add_column("No.", justify="right", style="dim")
    table.add_column("Name", style="bold white")
    if verbose:
        table.add_column("IP", style="green")
        table.add_column("MAC", style="magenta")
        table.add_column("BMC", style="cyan")
    table.add_column("State")
    table.add_column("On", justify="center")
    table.add_column("Up", justify="right")
    table.add_column("Pwr", justify="right", style="yellow")
    table.add_column("VM", justify="center")
    table.add_column("Queue", justify="right")
    table.add_column("Job", style="italic")
    if show_size:
        table.add_column("Size", justify="right", style="cyan")

    machs = Machine.get_all()
    queue_counts = JobQueue.get_queue_counts()
    bmc_links = MachineRepository.get_bmc_links() if verbose else {}

    def fetch_mach_info(mach: Machine) -> dict:
        q_count = queue_counts.get(mach.name, 0)
        queue_str = f"[bold yellow]{q_count}[/bold yellow]" if q_count > 0 else "[dim]0[/dim]"
        usage = mach.get_disk_usage() if show_size else None
        size_str = Util.format_usage(usage) if show_size else ""

        if fast:
            ip = mach.ip or "-"
            raw_state = mach.state if mach.is_started else "offline"
            if not raw_state:
                raw_state = "booting" if mach.is_started else "offline"
            state_str = Machine.format_state(raw_state)

            started_str = "[green]Yes[/green]" if mach.is_started else "[dim]-[/dim]"
            uptime = mach.get_uptime() if mach.is_started else None
            uptime_str = f"[green]{format_duration(uptime, max_units=2)}[/green]" if uptime is not None else "[dim]-[/dim]"
            vm_str = "[cyan]Yes[/cyan]" if mach.only_vm else "[dim]-[/dim]"

            job_str = mach.job or "-"
            if mach.job and mach.is_job_stale():
                job_str = f"{mach.job} [bold red][STALE][/bold red]"

            return {
                "name": mach.name,
                "ip": ip or "-",
                "mac": mach.mac,
                "state_str": state_str,
                "started_str": started_str,
                "uptime_str": uptime_str,
                "power": "-",
                "vm_str": vm_str,
                "queue_str": queue_str,
                "job_str": job_str,
                "size_str": size_str,
            "usage": usage,
            }

        ip = mach.get_ip() or "-"
        state = mach.get_state()
        state_str = Machine.format_state(state)

        started_str = "[green]Yes[/green]" if mach.is_started else "[dim]-[/dim]"
        uptime = mach.get_uptime() if mach.is_started else None
        uptime_str = f"[green]{format_duration(uptime, max_units=2)}[/green]" if uptime is not None else "[dim]-[/dim]"
        vm_str = "[cyan]Yes[/cyan]" if mach.is_vm() else "[dim]-[/dim]"

        job_str = mach.job or "-"
        if mach.job and mach.is_job_stale():
            job_str = f"{mach.job} [bold red][STALE][/bold red]"

        power = mach.get_power()

        return {
            "name": mach.name,
            "ip": ip,
            "mac": mach.mac,
            "state_str": state_str,
            "started_str": started_str,
            "uptime_str": uptime_str,
            "power": power,
            "vm_str": vm_str,
            "queue_str": queue_str,
            "job_str": job_str,
            "size_str": size_str,
            "usage": usage,
        }

    if fast and not show_size:
        results = [fetch_mach_info(m) for m in machs]
    else:
        max_workers = min(32, len(machs)) if machs else 1
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(fetch_mach_info, m) for m in machs]
            if on_progress:
                for done, _ in enumerate(as_completed(futures), start=1):
                    on_progress(done, len(futures))
            results = [f.result() for f in futures]

    for i, data in enumerate(results, start=1):
        row = [str(i), data["name"]]
        if verbose:
            row.extend([data["ip"], data["mac"], bmc_links.get(data["name"], "-")])
        row.extend([
            data["state_str"],
            data["started_str"],
            data["uptime_str"],
            data["power"],
            data["vm_str"],
            data["queue_str"],
            data["job_str"],
        ])
        if show_size:
            row.append(data["size_str"])
        table.add_row(*row)

    if show_size and results:
        usages = [d["usage"] for d in results if d["usage"] is not None]
        complete = all(c for _, c in usages)
        total_str = Util.format_usage((sum(b for b, _ in usages), complete))
        table.add_section()
        table.add_row("", "[bold]Total[/bold]", *[""] * (len(table.columns) - 3), f"[bold]{total_str}[/bold]")

    return table


def cmd_monitor(interval: float = 2.0, fast: bool = False, verbose: bool = False) -> None:
    """Run an interactive real-time live terminal dashboard."""
    import datetime
    from rich.live import Live

    console = Console()

    def make_display() -> Table:
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        title = f"MAMA Monitor | {now_str} | Host: {config.MAMA_HOST} | Refresh: {interval}s (Ctrl+C to exit)"
        return generate_machines_table(fast=fast, verbose=verbose, title=title)

    try:
        refresh_rate = max(1, min(10, int(1.0 / interval))) if interval < 1.0 else 4
        with Live(make_display(), console=console, refresh_per_second=refresh_rate, screen=False) as live:
            while True:
                time.sleep(interval)
                live.update(make_display())
    except KeyboardInterrupt:
        console.print("\n[dim]Monitor stopped.[/dim]")


def cmd_queue(arg: Union[str, bool, None] = False) -> None:
    target_mach: Optional[str] = None
    if arg:
        mach = select_machine(arg)
        if not isinstance(mach, Machine):
            return
        target_mach = mach.name

    queue_entries = JobQueue.get_queue(target_mach or "")

    console = Console()
    table = Table(
        title=f"Machine Job Queue{': ' + target_mach if target_mach else ' (All Machines)'}",
        header_style="bold cyan",
        border_style="bright_blue",
        title_style="bold white",
    )
    table.add_column("Pos", justify="right", style="dim")
    table.add_column("Machine", style="bold white")
    table.add_column("Queued Job", style="bold yellow")
    table.add_column("PID", style="cyan")
    table.add_column("Waiting Time", justify="right", style="green")
    table.add_column("Blocking Job", style="italic red")

    now = int(time.time())
    for pos, item in enumerate(queue_entries, start=1):
        mach = Machine.get_by_name(item["machine_name"])
        blocking_str = "-"
        if mach and mach.job:
            pid_str = f" (PID {mach.job_pid})" if mach.job_pid else ""
            blocking_str = f"{mach.job}{pid_str}"
        elif mach and mach.is_started:
            blocking_str = f"Machine active (state: {mach.state})"

        waiting_time = format_duration(max(0, now - item["queued_at"]))

        table.add_row(
            str(pos),
            item["machine_name"],
            item["job"],
            str(item["pid"]),
            waiting_time,
            blocking_str,
        )

    if not queue_entries:
        out(f"No jobs are currently waiting in the queue{': ' + target_mach if target_mach else ''}.")
        return

    console.print(table)


def cmd_new() -> None:
    name = ""
    while not name:
        ans = questionary.text("Name:").ask()
        if not ans:
            return
        name = ans.strip()

        machs = Machine.get_all()
        for m in machs:
            if m.name == name:
                error("Name already exists")
                name = ""
                break

    mac = ""
    while not Util.is_valid_mac(mac):
        ans = questionary.text("MAC (leave empty to auto-generate):").ask()
        if ans is None:
            return
        ans_str = ans.strip()
        if not ans_str:
            existing_macs = {m.get("mac", "") for m in MachineRepository.get_all()}
            mac = Util.generate_auto_mac(existing_macs)
            out(f"Auto-generated MAC: {mac}")
            break
        if not Util.is_valid_mac(ans_str):
            error("Invalid MAC address format (e.g. 52:54:00:12:34:56)")
        else:
            mac = ans_str

    ip = ""
    while True:
        ans = questionary.text("IP (leave empty to auto-generate):").ask()
        if ans is None:
            return
        ans_str = ans.strip()
        if not ans_str:
            existing_ips = {m.get("ip", "") for m in MachineRepository.get_all() + MachineRepository.get_bmcs()}
            try:
                ip = Util.generate_auto_ip(existing_ips)
                out(f"Auto-generated IP: {ip}")
                break
            except ValueError as e:
                error(str(e))
                return
        if not Util.is_valid_ip(ans_str):
            error("Invalid IP address format (e.g. 192.168.2.100)")
        else:
            existing_ips = {m.get("ip", "") for m in MachineRepository.get_all() + MachineRepository.get_bmcs() if m.get("ip")}
            if ans_str in existing_ips:
                error(f"IP address {ans_str} is already assigned to another machine")
            else:
                ip = ans_str
                break

    archs = Arch.get_buildable() or Arch.get_supported_archs()
    arch = questionary.select("Select Architecture:", choices=archs, default=archs[0] if archs else "x86_64").ask()
    if not arch:
        return

    out(f"Arch selected: {arch}\n")

    only_vm = bool(questionary.confirm("Is this only a virtual machine?").ask())

    m = Machine(
        name=name,
        mac=mac,
        ip=ip,
        arch=str(arch),
        only_vm=only_vm,
    )

    locks_path = pathlib.Path(config.MAMA_PATH) / "locks"
    try:
        locks_path.mkdir(parents=True, exist_ok=True)
        lock_file = locks_path / f"{name}.lock"
        lock_file.touch(mode=0o664, exist_ok=True)
        try:
            lock_file.chmod(0o664)
        except OSError:
            pass
    except OSError:
        pass

    path = pathlib.Path(config.MAMA_PATH) / "machines" / name
    if Util.is_root():
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    MachineRepository.add_machine(m)
    out(f"Machine '{name}' created in inventory.")

    if getattr(config, "DHCP_ENABLED", True):
        if Util.is_root():
            DnsmasqManager.reload_or_restart()
        else:
            out("Note: Run 'sudo mama dhcp sync' to update dnsmasq configuration and leases.")


def cmd_list_os(m: Union[str, bool, None] = False) -> None:
    console = Console()
    if m:
        mach = select_machine(m)
        if not isinstance(mach, Machine):
            return
        title = f"Installed OSes for Machine: {mach.name}"
        path = os.path.join(config.MAMA_PATH, "machines", mach.name, "")
    else:
        title = "Available OS Templates"
        path = os.path.join(config.MAMA_PATH, "os", "")

    table = Table(
        title=title,
        header_style="bold cyan",
        border_style="bright_blue",
    )
    table.add_column("No.", justify="right", style="dim")
    table.add_column("Architecture", style="bold yellow")
    table.add_column("OS Name", style="bold white")

    oses = Util.get_directory_contents(path, 2)
    for idx, os_item in enumerate(oses, start=1):
        parts = os_item.split("/", 1)
        arch = parts[0]
        os_name = parts[1] if len(parts) > 1 else ""
        table.add_row(str(idx), arch, os_name)

    console.print(table)


def cmd_list_kernel(m: str) -> None:
    mach = select_machine(m)
    if not isinstance(mach, Machine):
        sys.exit(1)

    out(f"Listing available kernels for machine: {mach.name}")
    list_kernels(mach)


def cmd_list_resources() -> None:
    machs = Machine.get_all()
    resources: dict = {}

    for mach in machs:
        m_res = mach.resources.split()
        for res in m_res:
            if not res:
                continue
            entry = f" {mach.name}" if res in resources else mach.name
            if mach.is_started:
                entry += "*"
            resources[res] = resources.get(res, "") + entry

    console = Console()
    table = Table(
        title="Resource Assignments (* = Machine Active)",
        header_style="bold cyan",
        border_style="bright_blue",
    )
    table.add_column("Resource", style="bold yellow")
    table.add_column("Assigned Machines", style="bold white")

    for res in sorted(resources.keys()):
        mach_list = resources[res].split()
        styled_machs = []
        for m in mach_list:
            if m.endswith("*"):
                styled_machs.append(f"[bold green]{m}[/bold green]")
            else:
                styled_machs.append(f"[dim]{m}[/dim]")
        table.add_row(res, ", ".join(styled_machs))

    console.print(table)


def cmd_history(
    arg: Union[str, bool, None] = False,
    clear: bool = False,
    os_name: Optional[str] = None,
) -> None:
    target_mach: Optional[str] = None
    if arg:
        mach = select_machine(arg)
        if not isinstance(mach, Machine):
            return
        target_mach = mach.name

    if clear:
        deleted = MachineRepository.clear_boot_history(target_mach, os_name=os_name)
        scope = []
        if target_mach:
            scope.append(f"machine '{target_mach}'")
        if os_name:
            scope.append(f"OS '{os_name}'")
        scope_str = " and ".join(scope) if scope else "all machines and OSes"
        out(f"Cleared {deleted} boot history record(s) for {scope_str}.")
        return

    records = MachineRepository.get_boot_history(target_mach, os_name=os_name)
    if not records:
        filters = []
        if target_mach:
            filters.append(f"machine '{target_mach}'")
        if os_name:
            filters.append(f"OS '{os_name}'")
        filter_str = " and ".join(filters)
        out(f"No boot history recorded{' for ' + filter_str if filter_str else ''}.")
        return

    console = Console()
    table = Table(
        title=f"Machine Run History{': ' + target_mach if target_mach else ' (All Machines)'}",
        header_style="bold cyan",
        border_style="bright_blue",
        title_style="bold white",
    )
    table.add_column("No.", justify="right", style="dim")
    table.add_column("Machine", style="bold white")
    table.add_column("OS", style="bold yellow")
    table.add_column("Mode", justify="center")
    table.add_column("Start Time", justify="right", style="green")
    table.add_column("Stop Time", justify="right", style="yellow")
    table.add_column("Recorded At", style="cyan")

    now = int(time.time())

    for idx, row in enumerate(records, start=1):
        mode_str = "[cyan]VM[/cyan]" if row["boot_type"] == "vm" else "[magenta]Bare Metal[/magenta]"
        start_dur = row.get("start_duration")
        if start_dur is None:
            start_dur = row.get("duration")
        start_str = f"{start_dur}s" if start_dur is not None else "[dim]-[/dim]"

        stop_dur = row.get("stop_duration")
        stop_str = f"{stop_dur}s" if stop_dur is not None else "[dim]-[/dim]"

        created_str = row.get("created_at") or "-"
        start_ts = row.get("timestamp")
        stop_ts = row.get("stop_timestamp")

        if stop_ts and start_ts:
            duration_until_stop = max(0, stop_ts - start_ts)
            recorded_str = f"{created_str} [dim]({format_duration(duration_until_stop)})[/dim]"
        elif stop_dur is None and start_ts:
            active_duration = max(0, now - start_ts)
            recorded_str = f"{created_str} [bold green](running: {format_duration(active_duration)})[/bold green]"
        else:
            recorded_str = created_str

        table.add_row(
            str(idx),
            row["machine_name"],
            row["os"] or "-",
            mode_str,
            start_str,
            stop_str,
            recorded_str,
        )

    console.print(table)


def cmd_job_prepare(
    job_name: str,
    arch: str,
    os_name: str,
    worker: str = "jobs",
    args: str = "",
    no_ssh_timeout: bool = False,
    timeout: Optional[int] = None,
) -> bool:
    job = Job(job_name, args=args, no_ssh_timeout=no_ssh_timeout, timeout=timeout)
    job.type = "prepare"
    job.arch = arch
    job.os = os_name
    job.mach = worker
    return bool(job.execute_prepare_job())


def cmd_job_run(
    job_name: str,
    machine: str,
    arch: str,
    os_name: str,
    args: str = "",
    no_ssh_timeout: bool = False,
    no_retry: bool = False,
    timeout: Optional[int] = None,
) -> bool:
    job = Job(job_name, args=args, no_ssh_timeout=no_ssh_timeout, no_retry=no_retry, timeout=timeout)
    job.type = "run"
    job.mach = machine
    job.arch = arch
    job.os = os_name
    return bool(job.execute_run_job())


def cmd_install_os(machine: str, arch: str, os_name: str, name: Optional[str] = None) -> None:
    if not name:
        name = os_name

    mach = select_machine(machine)
    if not isinstance(mach, Machine):
        fatal("Invalid machine name")

    if not Arch.is_installable(arch, mach):
        fatal("Invalid architecture")

    if not Os.is_installable(arch, os_name, mach):
        fatal("Invalid os")

    src = pathlib.Path(config.MAMA_PATH) / "os" / arch / os_name
    dst = pathlib.Path(config.MAMA_PATH) / "machines" / machine / arch / name
    sudo_prefix = [] if Util.is_root() else ["sudo"]

    with Os.lock(arch, os_name, shared=True), mach.lock():
        res = subprocess.run(sudo_prefix + ["rm", "-Rf", str(dst)])
        if res.returncode != 0:
            fatal("Failed to remove previous installation of the OS")

        res = subprocess.run(sudo_prefix + ["mkdir", "-p", str(dst.parent)])
        if res.returncode != 0:
            fatal(f"Failed to create directory {dst}")

        console = Console()
        with console.status(f"[bold cyan]Installing OS template {arch}/{os_name} to machine {machine}...[/bold cyan]"):
            res = subprocess.run(sudo_prefix + ["cp", "-r", "--reflink=auto", str(src), str(dst)])

        if res.returncode != 0:
            fatal("Failed to copy new OS to destination")

    out("OS install succeeded!")


def cmd_install_kernel(
    machine: str,
    kernel_repo: str,
    kernel_branch: Optional[str] = None,
    kernel_config: Optional[str] = None,
    no_set_default: bool = False,
    clean: bool = False,
) -> None:
    mach = select_machine(machine)
    if not isinstance(mach, Machine):
        fatal(f"Invalid machine name: {machine}")

    curr_state = mach.get_state()
    if curr_state in ("booting", "online", "power-on", "cycling"):
        fatal(f"Machine '{mach.name}' is currently running (state: {curr_state}). Stop it before installing a kernel.")

    if not mach.os or mach.os == "NONE/NONE":
        fatal(f"Machine '{mach.name}' has no OS configured! Install an OS first with 'mama install-os'.")

    target_rootfs = pathlib.Path(config.MAMA_PATH) / "machines" / mach.name / mach.os
    if not target_rootfs.is_dir():
        fatal(
            f"Installed OS path does not exist for '{mach.name}': {target_rootfs}\n"
            f"Install it with: mama install-os {mach.name} <arch> <os>"
        )

    arch = mach.os.split("/")[0] if "/" in mach.os else mach.arch
    out(f"Installing custom kernel from '{kernel_repo}' to '{mach.name}' ({mach.os})...")

    with mach.lock():
        kver = deploy_kernel_to_rootfs(
            repo_path_str=kernel_repo,
            target_rootfs=target_rootfs,
            arch=arch,
            kernel_branch=kernel_branch,
            kernel_config=kernel_config,
            clean=clean,
        )

    if not kver:
        fatal(f"Failed to compile and install custom kernel to '{mach.name}'")

    if not no_set_default:
        mach.set("kernel", kver)
        out(f"Successfully installed and set active kernel to '{kver}' on '{mach.name}'")
    else:
        out(f"Successfully installed kernel '{kver}' on '{mach.name}' (active kernel unchanged)")


def cmd_delete_os(machine: str, arch: str, os_name: str) -> None:
    mach = select_machine(machine)
    if not isinstance(mach, Machine):
        fatal("Invalid machine name")

    out(f"Deleting OS {machine}/{arch}/{os_name}")

    if not Os.is_runnable(arch, os_name, mach):
        fatal("OS isn't installed and cannot be deleted")

    target_os = f"{arch}/{os_name}"
    target = pathlib.Path(config.MAMA_PATH) / "machines" / machine / arch / os_name
    sudo_prefix = [] if Util.is_root() else ["sudo"]
    with mach.lock():
        if mach.is_started and mach.os == target_os:
            out(f"Machine '{mach.name}' is currently running '{target_os}'. Stopping machine...")
            mach.stop()

        res = subprocess.run(sudo_prefix + ["rm", "-Rf", str(target)])
        if res.returncode != 0:
            fatal(f"Failed to delete OS {machine}/{arch}/{os_name}")

        if mach.os == target_os:
            mach.os = "NONE/NONE"
            mach.kernel = ""
            MachineRepository.update_fields(mach.name, {
                "os": "NONE/NONE",
                "kernel": "",
            })
            out(f"Switched active OS on '{mach.name}' to 'NONE/NONE' because '{target_os}' was deleted.")


def cmd_copy_os(
    src_machine_name: str,
    arch: str,
    os_name: str,
    dst_machine_name: str,
    no_overwrite: bool = False,
) -> None:
    src_mach = Machine.get_by_name(src_machine_name)
    if not src_mach:
        fatal(f"Couldn't find machine with name {src_machine_name}")

    dst_mach = Machine.get_by_name(dst_machine_name)
    if not dst_mach:
        fatal(f"Couldn't find machine with name {dst_machine_name}")

    if src_mach.name == dst_mach.name:
        debug("Source and destination machines are the same. Skipping copy.")
        return

    dst_os_dir = pathlib.Path(config.MAMA_PATH) / "machines" / dst_mach.name / arch / os_name
    if no_overwrite and dst_os_dir.is_dir():
        debug("Skipping copy-os since os exists and no-overwrite was specified")
        return

    first_mach, second_mach = sorted([src_mach, dst_mach], key=lambda m: m.name)
    sudo_prefix = [] if Util.is_root() else ["sudo"]

    with first_mach.lock(), second_mach.lock():
        out(f"Copying os {arch}/{os_name} from {src_mach.name} to {dst_mach.name}")
        src_dir = pathlib.Path(config.MAMA_PATH) / "machines" / src_mach.name / arch / os_name
        dst_arch_dir = pathlib.Path(config.MAMA_PATH) / "machines" / dst_mach.name / arch / ""

        subprocess.run(sudo_prefix + ["rm", "-Rf", str(dst_os_dir)])
        subprocess.run(sudo_prefix + ["mkdir", "-p", str(dst_os_dir)])

        console = Console()
        with console.status(f"[bold cyan]Copying OS {arch}/{os_name} from {src_mach.name} to {dst_mach.name}...[/bold cyan]"):
            subprocess.run(sudo_prefix + ["cp", "-r", "--reflink=auto", str(src_dir), str(dst_arch_dir)])


def cmd_delete(arg: Union[str, bool]) -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        name = mach.name
        if not name:
            error("Machine name is NULL")
            return
        try:
            from .firewall import FirewallManager
            FirewallManager.remove_for_machine(mach)
        except Exception:
            pass
        MachineRepository.delete_machine(mach)
        path = pathlib.Path(config.MAMA_PATH) / "machines" / name
        if Util.is_root():
            subprocess.run(["rm", "-Rf", str(path)])
        else:
            error(f"You're not root! You must manually delete installed OSes at {path}")

        if getattr(config, "DHCP_ENABLED", True):
            if Util.is_root():
                DnsmasqManager.reload_or_restart()
            else:
                out("Note: Run 'sudo mama dhcp sync' to update dnsmasq configuration and leases.")


def cmd_info(arg: Union[str, bool], verbose: bool = False) -> None:
    mach = select_machine(arg)
    Log.set_file(False)
    if isinstance(mach, Machine):
        mach.print_info(verbose=verbose)


def cmd_vnc(arg: Union[str, bool]) -> None:
    """Print how to reach a VM's VNC console, which listens on 127.0.0.1 of the MAMA host."""
    mach = select_machine(arg)
    Log.set_file(False)
    if not isinstance(mach, Machine):
        return
    if not getattr(config, "VNC_ENABLED", True):
        fatal("VNC is disabled (VNC_ENABLED is false in the MAMA config).")
    if vm_mgr.has_own_vnc(mach):
        fatal(f"'{mach.name}' configures VNC itself in vm_params: {mach.vm_params}")

    display = vm_mgr.get_vnc_display(mach, assign=True)
    if display is None:
        fatal(f"Machine '{mach.name}' not found in the database.")
    port = vm_mgr.vnc_port(display)
    ssh_target = f"{Util.get_user()}@{config.MAMA_HOST}"

    print(f"VNC console of '{mach.name}': display :{display} (127.0.0.1:{port} on the MAMA host)")
    if mach.get_vm_pid() is None:
        print(f"The VM is not running; the console is available once it is started (mama start-vm {mach.name}).")
    print()
    print("From another machine, with TigerVNC:")
    print(f"  vncviewer -via {ssh_target} localhost::{port}")
    print()
    print("Or with any VNC client through an SSH tunnel:")
    print(f"  ssh -N -L {port}:localhost:{port} {ssh_target}")
    print(f"  then connect the client to localhost:{port}")


BMC_SETTABLE = ("ip", "mac", "web-port")


def _apply_bmc_changes() -> None:
    """Push BMC changes to dnsmasq (reservations) and firewalld (port forwards)."""
    if getattr(config, "DHCP_ENABLED", True):
        if Util.is_root():
            DnsmasqManager.reload_or_restart()
        else:
            out("Note: Run 'sudo mama dhcp sync' to update the BMC's DHCP reservation.")
    if not sync_firewall():
        fatal("Failed to update the BMC port forwards. Run 'sudo mama firewall sync --debug' for details.")


def _print_bmc(b: dict) -> None:
    machines = sorted(m for m, name in MachineRepository.get_bmc_links().items() if name == b["name"])
    print(f"BMC '{b['name']}' ({b['mac']}): {bmc.web_url(b)}")
    print(f"  inside the MAMA network: {bmc.local_url(b)}")
    if machines:
        print(f"  controls: {', '.join(machines)}")


def _default_bmc_ip(mac: str) -> str:
    """The IP the BMC already has a lease for, so it keeps working right away; else the next free one."""
    leases = DnsmasqManager.get_active_leases() if getattr(config, "DHCP_ENABLED", True) else {}
    used = {m.get("ip", "") for m in MachineRepository.get_all()}
    used |= {b.get("ip", "") for b in MachineRepository.get_bmcs()}
    if leases.get(mac) and leases[mac] not in used:
        return leases[mac]
    return Util.generate_auto_ip(used | set(leases.values()))


def _check_bmc_mac(mac: str, own_name: str = "") -> str:
    from .net_mgr import clean_mac

    mac = clean_mac(mac)
    if not re.match(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$", mac):
        fatal(f"Invalid MAC address '{mac}'.")
    if MachineRepository.get_by_mac(mac):
        fatal(f"MAC {mac} already belongs to machine '{MachineRepository.get_by_mac(mac)['name']}'.")
    for b in MachineRepository.get_bmcs():
        if b["mac"] == mac and b["name"] != own_name:
            fatal(f"MAC {mac} already belongs to BMC '{b['name']}'.")
    return mac


def cmd_bmc(args: Optional[List[str]] = None, ip: Optional[str] = None, web_port: Optional[int] = None) -> None:
    """Manage BMCs and show how to reach their web UI from outside the MAMA network."""
    Log.set_file(False)
    args = list(args or [])
    action = args[0] if args else "list"

    if action == "list":
        bmcs = MachineRepository.get_bmcs()
        if not bmcs:
            out("No BMCs configured. Add one with 'mama bmc add <name> <mac>'.")
            return
        links = MachineRepository.get_bmc_links()
        table = Table(title="BMCs", header_style="bold cyan", border_style="bright_blue", title_style="bold white")
        table.add_column("Name", style="bold white")
        table.add_column("MAC", style="magenta")
        table.add_column("IP", style="green")
        urls = [bmc.web_url(b) for b in bmcs]
        table.add_column("Web UI", style="bold green", no_wrap=True, min_width=max(len(u) for u in urls))
        table.add_column("Machines")
        for b, url in zip(bmcs, urls):
            machines = sorted(m for m, name in links.items() if name == b["name"])
            table.add_row(b["name"], b["mac"], b["ip"] or "-", url, ", ".join(machines) or "-")
        Console().print(table)
        return

    if action == "add":
        if len(args) != 3:
            fatal("Usage: mama bmc add <name> <mac> [--ip IP] [--web-port PORT]")
        name = args[1]
        if not re.match(r"^[a-zA-Z0-9_\-\.]+$", name):
            fatal(f"Invalid BMC name '{name}'. Use only alphanumeric characters, dashes, dots and underscores.")
        if MachineRepository.get_bmc(name) or MachineRepository.get_by_name(name):
            fatal(f"The name '{name}' is already used by a BMC or machine.")
        mac = _check_bmc_mac(args[2])
        bmc_ip = ip if ip else _default_bmc_ip(mac)
        if not Util.is_valid_ip(bmc_ip):
            fatal(f"Invalid IP address '{bmc_ip}'.")
        MachineRepository.add_bmc(name, mac, bmc_ip, int(getattr(config, "BMC_BASE_PORT", 8443)), web_port or 443)
        _apply_bmc_changes()
        _print_bmc(MachineRepository.get_bmc(name))
        print(f"Link it to a machine with: mama set <machine> bmc {name}")
        return

    if action in ("delete", "remove"):
        if len(args) != 2:
            fatal("Usage: mama bmc delete <name>")
        if not MachineRepository.delete_bmc(args[1]):
            fatal(f"BMC '{args[1]}' doesn't exist.")
        out(f"Deleted BMC '{args[1]}'.")
        _apply_bmc_changes()
        return

    if action == "set":
        if len(args) != 4 or args[2] not in BMC_SETTABLE:
            fatal(f"Usage: mama bmc set <name> {{{'|'.join(BMC_SETTABLE)}}} <value>")
        name, attr, val = args[1], args[2], args[3]
        if not MachineRepository.get_bmc(name):
            fatal(f"BMC '{name}' doesn't exist.")
        if attr == "ip":
            if not Util.is_valid_ip(val):
                fatal(f"Invalid IP address '{val}'.")
            fields = {"ip": val}
        elif attr == "mac":
            fields = {"mac": _check_bmc_mac(val, own_name=name)}
        else:
            if not val.isdigit() or not 0 < int(val) < 65536:
                fatal(f"Invalid port '{val}'.")
            fields = {"web_port": int(val)}
        MachineRepository.update_bmc_fields(name, fields)
        _apply_bmc_changes()
        _print_bmc(MachineRepository.get_bmc(name))
        return

    # A machine name shows its BMC, a BMC name shows that BMC
    if len(args) != 1:
        fatal("Usage: mama bmc [list | add <name> <mac> | delete <name> | set <name> <attr> <value> | <machine or BMC>]")
    target = args[0]
    if MachineRepository.get_by_name(target):
        b = MachineRepository.get_machine_bmc(target)
        if not b:
            fatal(f"Machine '{target}' has no BMC. Link one with 'mama set {target} bmc <name>'.")
    else:
        b = MachineRepository.get_bmc(target)
        if not b:
            fatal(f"No machine or BMC named '{target}'.")
    _print_bmc(b)


def cmd_log(
    arg: Union[str, bool, None] = False,
    vm: bool = False,
    follow: bool = False,
    clear: bool = False,
    rotate: bool = False,
    keep: int = 10,
) -> None:
    if vm:
        mach = select_machine(arg)
        if not isinstance(mach, Machine):
            return
        log_file = mach.get_vmlog_path()

        if rotate:
            if Log.rotate(log_file, keep=keep):
                out(f"Rotated VM log for '{mach.name}' (keeping up to {keep} backups)")
            return

        if clear:
            if log_file.exists():
                log_file.unlink()
                out(f"Cleared VM log for {mach.name}")
            else:
                error(f"No VM log for {mach.name} exists at {log_file}")
            return

        if not log_file.exists():
            error(f"No VM log for {mach.name} exists at {log_file}")
            return

        cmd = ["tail", "-f", str(log_file)] if follow else ["cat", str(log_file)]
        try:
            subprocess.run(cmd)
        except KeyboardInterrupt:
            pass
    else:
        arg_name = str(arg) if isinstance(arg, str) and arg else "mama-log"
        log_dir = pathlib.Path(config.MAMA_PATH) / "log"
        log_file = log_dir / arg_name

        if rotate:
            vmlog_file = log_dir / f"{arg_name}-vmlog"
            rotated = False
            if Log.rotate(log_file, keep=keep):
                rotated = True
            if vmlog_file.exists():
                Log.rotate(vmlog_file, keep=keep)
            if rotated:
                out(f"Rotated log for '{arg_name}' (keeping up to {keep} backups)")
            return

        if clear:
            vmlog_file = log_dir / f"{arg_name}-vmlog"
            cleared = False
            if log_file.exists():
                log_file.unlink()
                cleared = True
            if vmlog_file.exists():
                vmlog_file.unlink()
                cleared = True
            if cleared:
                out(f"Cleared log for {arg_name}")
            else:
                error(f"No log for {arg_name} exists")
            return

        if not log_file.exists():
            error(f"No log for {arg_name} exists at {log_file}")
            return

        cmd = ["tail", "-f", str(log_file)] if follow else ["cat", str(log_file)]
        try:
            subprocess.run(cmd)
        except KeyboardInterrupt:
            pass


def cmd_start(arg: Union[str, bool]) -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        kernel_str = f" and kernel {mach.kernel}" if mach.kernel else ""
        mach.out(f"Starting machine with OS {mach.os}{kernel_str}")
        mach.start()


def cmd_start_vm(arg: Union[str, bool]) -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        mach.start_vm()


def cmd_stop(arg: Union[str, bool]) -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        mach.stop()


def cmd_clear(arg: Union[str, bool]) -> None:
    if arg == "all":
        JobQueue.clear_machine("all")
        for m in Machine.get_all():
            cmd_clear(m.name)
        return

    mach = select_machine(arg)
    if isinstance(mach, Machine):
        JobQueue.clear_machine(mach.name)
        mach.stop(force=True)
        mach.clear_job()


def cmd_connect(arg: Union[str, bool]) -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        ip = mach.get_ip()
        if not ip:
            error(f"Cannot connect: Machine '{mach.name}' has no active IP address.")
            return

        ssh_cmd = [
            "ssh",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "StrictHostKeyChecking=no",
            f"root@{ip}",
        ]
        try:
            os.execvp("ssh", ssh_cmd)
        except OSError as e:
            fatal(f"Failed to execute ssh: {e}")


def cmd_reserve(arg: Union[str, bool]) -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        user = Util.get_user()
        success, holder = mach.reserve(user)
        if not success:
            fatal(f"Machine is already reserved by: {holder}")
        out(f"Machine '{mach.name}' reserved for {user}.")


def cmd_release(arg: Union[str, bool, None] = False, force: bool = False) -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        user = Util.get_user()
        success, err = MachineRepository.release_reservation(mach.name, user=user, force=force)
        if not success:
            if not force and "Held by" in err:
                fatal(
                    f"Failed to release machine. You do not hold the reservation ({err}). "
                    "Use `mama release <machine> --force` to force release."
                )
            fatal(err)

        mach.reservation = ""
        out(f"Released reservation for machine '{mach.name}'.")


def cmd_wait(arg: Union[str, bool], reason: str = "wait") -> None:
    mach = select_machine(arg)
    if isinstance(mach, Machine):
        mach.wait(reason=reason)


def cmd_serve() -> None:
    from . import boot
    boot.main()


def cmd_ipxe(mac: str, server_ip: str, port: Optional[Union[int, str]] = None) -> None:
    out("#!ipxe", timestamp=False)
    kernel, initrd, append = bootinfo(mac, server_ip, port)

    out(f"initrd {initrd} ||", timestamp=False)
    out(f"kernel {kernel} {append} ||", timestamp=False)
    out("boot || shell", timestamp=False)


def cmd_bootinfo(mac: str, server_ip: str, port: Optional[Union[int, str]] = None) -> None:
    kernel, initrd, append = bootinfo(mac, server_ip, port)

    out(initrd, timestamp=False)
    out(kernel, timestamp=False)
    out(append, timestamp=False)


def cmd_set(machine: Union[str, bool, None] = False, attr: Optional[str] = None, val_list: Optional[List[str]] = None) -> None:
    mach = select_machine(machine)

    if not isinstance(mach, Machine):
        return

    if not attr:
        attrs = [
            "state", "os", "kernel", "resources", "params",
            "vmparams", "startcmd", "stopcmd", "powercmd",
            "start-timeout", "stop-timeout", "only-vm", "bmc"
        ]
        attr = questionary.select("Select attribute to set:", choices=attrs).ask()
        if not attr:
            return

    val: Any = " ".join(val_list) if val_list else False

    if attr == "os":
        if val is False:
            val = select_os(mach)
        else:
            val = Os()
            val.arch = val_list[0] if val_list and len(val_list) > 0 else "NONE"
            val.os = val_list[1] if val_list and len(val_list) > 1 else "NONE"
    elif attr == "kernel" and val is False:
        val = select_kernel(mach)

    mach.set(attr, val)

    if attr in ("ip", "mac", "name") and getattr(config, "DHCP_ENABLED", True):
        if Util.is_root():
            DnsmasqManager.reload_or_restart()
        else:
            out(f"Note: Updated {attr} in database. Run 'sudo mama dhcp sync' to update dnsmasq.")


def cmd_get(machine: Union[str, bool, None] = False, attr: Optional[str] = None) -> None:
    if getattr(config, "DHCP_ENABLED", True) and (not attr or attr in ("ip", "status", "state")):
        try:
            DnsmasqManager.sync_leases_to_db()
        except Exception:
            pass

    mach = select_machine(machine)

    if not isinstance(mach, Machine):
        return

    if not attr:
        attrs = [
            "state", "status", "os", "params", "resources", "kernel", "reservation",
            "ip", "mac", "vmparams", "startcmd", "stopcmd", "powercmd", "power",
            "start-timeout", "stop-timeout", "is_started", "only_vm", "nfs-mounted", "bmc"
        ]
        attr = questionary.select("Select attribute to get:", choices=attrs).ask()
        if not attr:
            return

    out(str(mach.get(attr)))


def cmd_dhcp(dhcp_action: Optional[str], mtu: Optional[int] = None) -> None:
    if mtu is not None:
        config.DHCP_MTU = mtu

    if dhcp_action == "sync":
        if DnsmasqManager.reload_or_restart():
            DnsmasqManager.sync_leases_to_db()
            mtu_str = f" (MTU: {config.DHCP_MTU})" if getattr(config, "DHCP_MTU", None) else ""
            out(f"dnsmasq synchronized and reloaded successfully{mtu_str}.")
        else:
            fatal("Failed to sync dnsmasq.")
    elif dhcp_action == "sync-leases":
        count = DnsmasqManager.sync_leases_to_db()
        out(f"Synchronized DHCP leases: {count} machine(s) updated.")
    elif dhcp_action == "leases":
        DnsmasqManager.sync_leases_to_db()
        leases = DnsmasqManager.get_lease_details()
        if not leases:
            out("No active DHCP leases found.")
        else:
            owners = {m["mac"].lower(): f"machine [bold]{m['name']}[/bold]" for m in MachineRepository.get_all() if m.get("mac")}
            owners.update({b["mac"].lower(): f"BMC [bold]{b['name']}[/bold]" for b in MachineRepository.get_bmcs()})
            now = int(time.time())

            def ip_key(lease: dict) -> tuple:
                return tuple(int(p) if p.isdigit() else 0 for p in lease["ip"].split("."))

            console = Console()
            table = Table(
                title="Active DHCP Leases",
                header_style="bold cyan",
                border_style="bright_blue",
            )
            table.add_column("IP", style="bold green")
            table.add_column("MAC Address", style="bold yellow")
            table.add_column("Hostname")
            table.add_column("Belongs to")
            table.add_column("Expires", justify="right")
            unknown = 0
            for lease in sorted(leases, key=ip_key):
                owner = owners.get(lease["mac"])
                if not owner:
                    unknown += 1
                    owner = "[yellow]unknown[/yellow]"
                if not lease["expiry"]:
                    expires = "never"
                elif lease["expiry"] <= now:
                    expires = "[dim]expired[/dim]"
                else:
                    expires = format_duration(lease["expiry"] - now, max_units=2)
                table.add_row(lease["ip"], lease["mac"], lease["hostname"] or "[dim]-[/dim]", owner, expires)
            console.print(table)
            if unknown:
                out("Unknown devices are not in MAMA. Add a BMC with 'mama bmc add <name> <mac>'.")
    else:
        out("Unknown or missing DHCP action. See `mama dhcp --help`.")


def cmd_nfs(nfs_action: Optional[str]) -> None:
    if nfs_action == "sync":
        if NfsManager.reload_or_restart():
            out("NFS exports synchronized and nfs-server reloaded successfully.")
        else:
            fatal("Failed to sync NFS server.")
    elif nfs_action in ("status", "exports"):
        console = Console()
        active = NfsManager.is_active()
        status_str = "[bold green]Active (running)[/bold green]" if active else "[bold red]Inactive / Stopped[/bold red]"
        service_name = getattr(config, "NFS_SERVICE_NAME", "nfs-server")
        console.print(f"NFS Service ({service_name}): {status_str}")

        exports = NfsManager.get_active_exports()
        if not exports:
            out("No active NFS exports found.")
        else:
            table = Table(
                title="Active NFS Exports",
                header_style="bold cyan",
                border_style="bright_blue",
            )
            table.add_column("Export Path", style="bold yellow")
            table.add_column("Client / Network", style="bold green")
            table.add_column("Options", style="dim")
            for item in exports:
                table.add_row(
                    item.get("path", "-"),
                    item.get("client", "-"),
                    item.get("options", "-"),
                )
            console.print(table)
    else:
        out("Unknown or missing NFS action. See `mama nfs --help`.")


def sync_firewall() -> bool:
    """Apply firewall profile/assignment changes to firewalld.

    Syncs directly when firewall-cmd works without sudo (root, or the polkit
    rule from INSTALL.md); otherwise runs 'sudo mama firewall sync', which
    asks for the password.
    """
    from .firewall import FirewallManager

    if not FirewallManager.is_available():
        out("Note: firewalld is unavailable or disabled; no rules were applied.")
        return True

    if FirewallManager.has_direct_access():
        if not FirewallManager.sync():
            return False
        out("Firewalld rules synchronized.")
        return True

    out("Running 'sudo mama firewall sync' to apply the changes to firewalld...")
    cmd = ["sudo", "mama", "firewall", "sync"]
    if getattr(config, "DEBUG", False):
        cmd.append("--debug")
    return subprocess.run(cmd).returncode == 0


def cmd_firewall(
    fw_action: Optional[str] = None,
    machine: Optional[str] = None,
    os_name: Optional[str] = None,
    profile: Optional[str] = None,
    description: Optional[str] = None,
    admin_ips: Optional[str] = None,
    blocked_subnets: Optional[str] = None,
    allowed_out_ports: Optional[str] = None,
    no_dns: bool = False,
    no_mama_infra: bool = False,
) -> None:
    from .firewall import FirewallManager

    console = Console()

    def sync_after_change() -> None:
        if not sync_firewall():
            fatal("Failed to synchronize firewalld rules. Run 'sudo mama firewall sync --debug' for details.")

    if fw_action is None:
        run_firewall_tui()
        return

    if fw_action == "list":
        profiles = MachineRepository.get_firewall_profiles()
        assignments = MachineRepository.get_firewall_assignments()
        active_sources = FirewallManager.get_active_sources()

        # 1. Assignments Table
        assign_table = Table(
            title="Firewall Profile Assignments",
            header_style="bold cyan",
            border_style="bright_blue",
        )
        assign_table.add_column("Machine", style="bold yellow")
        assign_table.add_column("OS Target", style="bold white")
        assign_table.add_column("Profile", style="bold green")
        assign_table.add_column("Active Sources", style="cyan")

        if not assignments:
            assign_table.add_row("-", "-", "-", "[dim]No assignments defined (all use 'none')[/dim]")
        else:
            for a in assignments:
                p_name = a["profile_name"]
                sources = active_sources.get(p_name, [])
                sources_str = ", ".join(sources) if sources else "[dim]inactive[/dim]"
                assign_table.add_row(a["machine_name"], a["os_name"], p_name, sources_str)

        console.print(assign_table)
        console.print()

        # 2. Profiles Summary Table
        prof_table = Table(
            title="Defined Firewall Profiles",
            header_style="bold cyan",
            border_style="bright_blue",
        )
        prof_table.add_column("Profile Name", style="bold green")
        prof_table.add_column("Admin SSH IPs", style="yellow")
        prof_table.add_column("Blocked LAN/Subnets", style="red")
        prof_table.add_column("Outbound Ports", style="white")
        prof_table.add_column("DNS", justify="center")
        prof_table.add_column("MAMA Infra", justify="center")
        prof_table.add_column("Description", style="dim")

        for p in profiles:
            p_name = p["name"]
            eff_admin = p.get("admin_ips") or f"[dim]{getattr(config, 'FIREWALL_ADMIN_IPS', '192.168.2.1')} (default)[/dim]"
            eff_lan = p.get("blocked_subnets") or f"[dim]{getattr(config, 'FIREWALL_LAN_NETWORK', '192.168.1.0/24')} (default)[/dim]"
            ports = p.get("allowed_out_ports") or "[dim]-[/dim]"
            dns_str = "[green]Yes[/green]" if p.get("allow_dns", 1) else "[red]No[/red]"
            infra_str = "[green]Yes[/green]" if p.get("allow_mama_infra", 1) else "[red]No[/red]"
            prof_table.add_row(p_name, eff_admin, eff_lan, ports, dns_str, infra_str, p.get("description", ""))

        console.print(prof_table)

    elif fw_action == "assign":
        if not machine or not os_name or not profile:
            fatal("Usage: mama firewall assign <machine> <os> --profile <profile>")

        existing_prof = MachineRepository.get_firewall_profile(profile)
        if not existing_prof:
            fatal(f"Firewall profile '{profile}' does not exist. Use `mama firewall list` to see available profiles.")

        # A mistyped name would silently leave the real machine unfiltered
        target_mach = None
        if machine != "*":
            target_mach = Machine.get_by_name(machine)
            if not target_mach:
                fatal(f"Machine '{machine}' does not exist.")
        if os_name != "*":
            known_oses = set(Util.get_directory_contents(str(pathlib.Path(config.MAMA_PATH) / "os"), 2))
            for m in [target_mach] if target_mach else Machine.get_all():
                known_oses.update(m.get_installed_oses())
            if os_name not in known_oses:
                fatal(f"OS '{os_name}' not found. Use '<arch>/<os>' (e.g. x86_64/tumbleweed) or '*'.")

        MachineRepository.upsert_firewall_assignment(machine, os_name, profile)
        out(f"Assigned firewall profile '{profile}' to machine '{machine}' (OS: '{os_name}').")
        sync_after_change()

    elif fw_action == "unassign":
        if not machine or not os_name:
            fatal("Usage: mama firewall unassign <machine> <os>")

        deleted = MachineRepository.delete_firewall_assignment(machine, os_name)
        if not deleted:
            fatal(f"No assignment found for machine '{machine}' and OS '{os_name}'.")
        out(f"Removed firewall assignment for machine '{machine}' (OS: '{os_name}').")
        sync_after_change()

    elif fw_action == "profile-create":
        p_name = profile or machine
        if not p_name:
            fatal("Usage: mama firewall profile-create <name> [--description ...] [--admin-ips ...] [--blocked-subnets ...]")
        p_name = p_name.strip()
        if not re.match(r"^[a-zA-Z0-9_\-]+$", p_name):
            fatal("Profile name must be alphanumeric with dashes or underscores.")
        if MachineRepository.get_firewall_profile(p_name):
            fatal(f"Firewall profile '{p_name}' already exists. Delete it first with 'mama firewall profile-delete {p_name}'.")

        data = {
            "name": p_name,
            "description": description or "",
            "admin_ips": admin_ips or "",
            "blocked_subnets": blocked_subnets or "",
            "allowed_out_ports": allowed_out_ports or "",
            "allow_dns": not no_dns,
            "allow_mama_infra": not no_mama_infra,
        }
        MachineRepository.upsert_firewall_profile(data)
        out(f"Created firewall profile '{p_name}'.")
        sync_after_change()

    elif fw_action == "profile-delete":
        p_name = profile or machine
        if not p_name:
            fatal("Usage: mama firewall profile-delete <name>")

        success, msg = MachineRepository.delete_firewall_profile(p_name)
        if not success:
            fatal(msg)
        out(f"Deleted firewall profile '{p_name}'.")
        sync_after_change()

    elif fw_action == "sync":
        if not FirewallManager.is_available():
            fatal("firewall-cmd is not available or FIREWALL_ENABLED is disabled in config.")
        sync_after_change()

    elif fw_action == "status":
        is_avail = FirewallManager.is_available()
        status_str = "[bold green]Active (firewalld detected)[/bold green]" if is_avail else "[bold yellow]Unavailable / Disabled[/bold yellow]"
        console.print(f"Firewall Engine: {status_str}")
        console.print(f"Default Admin IPs: [yellow]{getattr(config, 'FIREWALL_ADMIN_IPS', '192.168.2.1')}[/yellow]")
        console.print(f"Default Blocked LAN: [red]{getattr(config, 'FIREWALL_LAN_NETWORK', '192.168.1.0/24')}[/red]")

        active_sources = FirewallManager.get_active_sources()
        if not active_sources:
            out("No machine IPs currently bound to active firewall zones.")
        else:
            table = Table(title="Active Firewall Zone Bindings", header_style="bold cyan")
            table.add_column("Zone / Profile", style="bold green")
            table.add_column("Bound Machine IPs", style="bold yellow")
            for z, srcs in active_sources.items():
                table.add_row(z, ", ".join(srcs))
            console.print(table)
    else:
        out("Unknown or missing firewall action. See `mama firewall --help`.")


def run_firewall_tui() -> None:
    from .firewall import FirewallManager

    console = Console()

    def run_action(*args: Any, **kwargs: Any) -> None:
        # cmd_firewall exits on failure; the error is already shown, keep the TUI running
        try:
            cmd_firewall(*args, **kwargs)
        except SystemExit:
            pass

    def prompt_profile_fields(base: dict) -> Optional[dict]:
        """Ask for all profile settings, pre-filled from `base`. Returns None if cancelled (Ctrl-C)."""
        p_name = base["name"]
        desc = questionary.text("Description:", default=base.get("description") or "").ask()
        if desc is None:
            return None

        default_admin = getattr(config, "FIREWALL_ADMIN_IPS", "192.168.2.1")
        admin_ips = questionary.text(
            f"Admin SSH IPs, '*' for open access (comma-separated, empty for '{default_admin}'):",
            default=base.get("admin_ips") or "",
        ).ask()
        if admin_ips is None:
            return None

        default_lan = getattr(config, "FIREWALL_LAN_NETWORK", "192.168.1.0/24")
        blocked_lan = questionary.text(
            f"LAN/Subnets to block (comma-separated, empty for '{default_lan}'):",
            default=base.get("blocked_subnets") or "",
        ).ask()
        if blocked_lan is None:
            return None

        allowed_ports = questionary.text(
            "Allowed Outbound Ports (e.g. '80/tcp,443/tcp', '*' for all, empty for none):",
            default=base.get("allowed_out_ports") or "",
        ).ask()
        if allowed_ports is None:
            return None

        allow_dns = questionary.confirm("Allow Outbound DNS?", default=bool(base.get("allow_dns", True))).ask()
        if allow_dns is None:
            return None
        allow_infra = questionary.confirm(
            "Allow MAMA host infrastructure access (DHCP, TFTP, HTTP boot, NFS)?",
            default=bool(base.get("allow_mama_infra", True)),
        ).ask()
        if allow_infra is None:
            return None

        new_prof = {
            "name": p_name,
            "description": desc.strip(),
            "admin_ips": admin_ips.strip(),
            "blocked_subnets": blocked_lan.strip(),
            "allowed_out_ports": allowed_ports.strip(),
            "allow_dns": allow_dns,
            "allow_mama_infra": allow_infra,
        }

        console.print()
        console.print(FirewallManager.format_profile_rules_table(new_prof))
        console.print()

        if not questionary.confirm(f"Save profile '{p_name}'?").ask():
            return None
        return new_prof

    def save_profile(prof: dict, verb: str) -> None:
        MachineRepository.upsert_firewall_profile(prof)
        out(f"Profile '{prof['name']}' {verb} successfully.")
        if not sync_firewall():
            error("Failed to synchronize firewalld rules. Run 'sudo mama firewall sync --debug' for details.")

    while True:
        choices = [
            "View Profiles & Assignments",
            "Assign Profile to Machine + OS",
            "Create New Firewall Profile",
            "Edit Firewall Profile",
            "Inspect Profile Rules Breakdown",
            "Delete Firewall Profile",
            "Unassign Profile",
            "Sync with Firewalld",
            "Exit",
        ]
        ans = questionary.select("Firewall & Sandboxing Management:", choices=choices).ask()
        if not ans or ans == "Exit":
            break

        if ans == "View Profiles & Assignments":
            cmd_firewall("list")
            questionary.press_any_key_to_continue().ask()

        elif ans == "Inspect Profile Rules Breakdown":
            profiles = MachineRepository.get_firewall_profiles()
            p_choices = [p["name"] for p in profiles]
            chosen = questionary.select("Select profile to inspect:", choices=p_choices).ask()
            if chosen:
                prof = MachineRepository.get_firewall_profile(chosen)
                if prof:
                    table = FirewallManager.format_profile_rules_table(prof)
                    console.print(table)
                    console.print()
            questionary.press_any_key_to_continue().ask()

        elif ans == "Assign Profile to Machine + OS":
            machs = Machine.get_all()
            mach_choices = ["* (All Machines)"] + [m.name for m in machs]
            selected_mach = questionary.select("Select Machine:", choices=mach_choices).ask()
            if not selected_mach:
                continue
            clean_mach = "*" if selected_mach.startswith("*") else selected_mach

            # Gather available OSes
            os_choices = ["* (All OSes)"]
            if clean_mach != "*":
                mach_obj = select_machine(clean_mach)
                if isinstance(mach_obj, Machine) and mach_obj.os:
                    os_choices.append(mach_obj.os)
            os_path = pathlib.Path(config.MAMA_PATH) / "os"
            for os_item in Util.get_directory_contents(str(os_path), 2):
                if os_item not in os_choices:
                    os_choices.append(os_item)

            selected_os = questionary.select("Select Target OS:", choices=os_choices).ask()
            if not selected_os:
                continue
            clean_os = "*" if selected_os.startswith("*") else selected_os

            profiles = MachineRepository.get_firewall_profiles()
            p_choices = [p["name"] for p in profiles]
            selected_prof = questionary.select("Select Firewall Profile to assign:", choices=p_choices).ask()
            if not selected_prof:
                continue

            confirm = questionary.confirm(
                f"Assign profile '{selected_prof}' to machine '{clean_mach}' with OS '{clean_os}'?"
            ).ask()
            if confirm:
                run_action("assign", machine=clean_mach, os_name=clean_os, profile=selected_prof)
            questionary.press_any_key_to_continue().ask()

        elif ans == "Create New Firewall Profile":
            p_name = ""
            while not p_name:
                raw_name = questionary.text("Profile Name:").ask()
                if raw_name is None:
                    break
                raw_name = raw_name.strip()
                if not re.match(r"^[a-zA-Z0-9_\-]+$", raw_name):
                    error("Profile name must be alphanumeric with dashes or underscores.")
                    continue
                if MachineRepository.get_firewall_profile(raw_name):
                    error("Profile already exists.")
                    continue
                p_name = raw_name

            if not p_name:
                continue

            new_prof = prompt_profile_fields({"name": p_name, "allowed_out_ports": "80/tcp,443/tcp"})
            if new_prof:
                save_profile(new_prof, "created")
            questionary.press_any_key_to_continue().ask()

        elif ans == "Edit Firewall Profile":
            profiles = MachineRepository.get_firewall_profiles()
            editable = [p["name"] for p in profiles if p["name"] != "none"]
            if not editable:
                out("No profiles available to edit.")
            else:
                p_edit = questionary.select("Select profile to edit:", choices=editable).ask()
                prof = MachineRepository.get_firewall_profile(p_edit) if p_edit else None
                if prof:
                    if prof.get("is_builtin"):
                        out(f"Note: '{p_edit}' is a built-in profile; your changes replace its default rules.")
                    console.print(FirewallManager.format_profile_rules_table(prof))
                    console.print()
                    new_prof = prompt_profile_fields(prof)
                    if new_prof:
                        save_profile(new_prof, "updated")
            questionary.press_any_key_to_continue().ask()

        elif ans == "Delete Firewall Profile":
            profiles = MachineRepository.get_firewall_profiles()
            deletable = [p["name"] for p in profiles if not p.get("is_builtin")]
            if not deletable:
                out("No user-created profiles available to delete.")
            else:
                p_del = questionary.select("Select profile to delete:", choices=deletable).ask()
                if p_del:
                    confirm = questionary.confirm(f"Are you sure you want to delete profile '{p_del}'?").ask()
                    if confirm:
                        run_action("profile-delete", profile=p_del)
            questionary.press_any_key_to_continue().ask()

        elif ans == "Unassign Profile":
            assignments = MachineRepository.get_firewall_assignments()
            if not assignments:
                out("No assignments currently defined.")
            else:
                assign_choices = [
                    f"{a['machine_name']} | {a['os_name']} -> {a['profile_name']}"
                    for a in assignments
                ]
                chosen = questionary.select("Select assignment to remove:", choices=assign_choices).ask()
                if chosen:
                    parts = [p.strip() for p in chosen.split("|")]
                    mach_part = parts[0]
                    os_part = parts[1].split("->")[0].strip()
                    confirm = questionary.confirm(
                        f"Remove assignment for machine '{mach_part}' and OS '{os_part}'?"
                    ).ask()
                    if confirm:
                        run_action("unassign", machine=mach_part, os_name=os_part)
            questionary.press_any_key_to_continue().ask()

        elif ans == "Sync with Firewalld":
            run_action("sync")
            questionary.press_any_key_to_continue().ask()


def cmd_new_os_desc(
    arch: Optional[str] = None,
    distro: Optional[str] = None,
    version: Optional[str] = None,
    kernel: Optional[str] = None,
    name: Optional[str] = None,
    profiles: Optional[List[str]] = None,
) -> None:
    from . import desc_generator

    # 1. Target Architecture
    if not arch:
        choices = Arch.get_supported_archs()
        ans = questionary.select(
            "Select Target Architecture:",
            choices=choices,
            default=choices[0] if choices else "x86_64",
        ).ask()
        if not ans:
            return
        arch = str(ans).strip()

    # 2. Distribution Family
    if not distro:
        ans = questionary.select(
            "Select Distribution Family:",
            choices=["openSUSE", "Fedora"],
        ).ask()
        if not ans:
            return
        distro = str(ans).strip().lower()
    else:
        distro = distro.strip().lower()

    # 3. Release Version
    if not version:
        if distro == "opensuse":
            console = Console()
            with console.status("[bold cyan]Probing download.opensuse.org for releases...[/bold cyan]"):
                leap_versions = desc_generator.probe_opensuse_leap_versions()

            choices = [f"Leap {v}" for v in leap_versions] + ["Tumbleweed (Rolling)", "Slowroll"]
            ans = questionary.select("Select openSUSE Release:", choices=choices).ask()
            if not ans:
                return
            if "Tumbleweed" in ans:
                version = "tumbleweed"
            elif "Slowroll" in ans:
                version = "slowroll"
            else:
                version = ans.replace("Leap", "").strip()
        elif distro == "fedora":
            choices = desc_generator.FEDORA_VERSIONS
            ans = questionary.select("Select Fedora Release:", choices=choices).ask()
            if not ans:
                return
            version = str(ans).strip()
        else:
            ans = questionary.text("Enter version:").ask()
            if not ans:
                return
            version = ans.strip()

    # 4. Kernel Flavor
    custom_kernel_url = ""
    if not kernel:
        if distro == "opensuse":
            k_choices = [
                "Stock (Distribution default)",
                "KOTD (Kernel of the Day from openSUSE Kernel service)",
                "DRM Backport (drm-backport kernel)",
                "Custom OBS URL",
            ]
            ans = questionary.select("Select Kernel Flavor:", choices=k_choices).ask()
            if not ans:
                return
            if "KOTD" in ans:
                kernel = "kotd"
            elif "DRM" in ans:
                kernel = "drm-backport"
            elif "Custom" in ans:
                kernel = "custom"
                c_url = questionary.text("Enter custom repository URL:").ask()
                if not c_url:
                    return
                custom_kernel_url = c_url.strip()
            else:
                kernel = "stock"
        else:
            kernel = "stock"

    # 5. OS Description Name
    suggested_name = ""
    if distro == "opensuse":
        if version.lower() in ("tumbleweed", "slowroll"):
            suggested_name = version.lower() + ("-kotd" if kernel == "kotd" else "")
        else:
            suffix = f"-{kernel}" if kernel not in ("stock", "custom") else ""
            suggested_name = f"leap-{version}{suffix}"
    elif distro == "fedora":
        suggested_name = f"fedora-{version}.0" if version != "rawhide" else "fedora-rawhide"
    else:
        suggested_name = f"{distro}-{version}"

    if not name:
        while True:
            ans = questionary.text("OS Description Name:", default=suggested_name).ask()
            if not ans:
                return
            cand_name = ans.strip()
            existing_dir = pathlib.Path(config.MAMA_PATH) / "os-descriptions" / arch / cand_name
            if existing_dir.exists():
                error(f"OS description '{arch}/{cand_name}' already exists.")
            else:
                name = cand_name
                break

    # 6. Extra package profiles
    if profiles is None:
        p_choices = [
            questionary.Choice("Baseline Services (SSH, NFS client, NetworkManager, Chrony)", checked=True, value="baseline"),
            questionary.Choice("IGT GPU Tools Dependencies (meson, libdrm-devel, etc.)", checked=False, value="igt"),
            questionary.Choice("ROCm Compute Stack (rocm-runtime, hipcc, rocminfo, etc.)", checked=False, value="rocm"),
        ]
        ans = questionary.checkbox("Select Package Profiles to Include:", choices=p_choices).ask()
        if ans is None:
            return
        profiles = list(ans)

    # 7. Generate OS description
    try:
        desc_path = desc_generator.create_os_description(
            arch=arch,
            name=name,
            distro_family=distro,
            version=version,
            kernel_flavor=kernel or "stock",
            custom_kernel_url=custom_kernel_url,
            extra_profiles=profiles,
        )
        out(f"\n[bold green]Successfully generated OS description:[/bold green] {arch}/{name}")
        out(f"Path: {desc_path}")
        out("\nTo build this OS template rootfs:")
        out(f"  mama build-os {arch} {name}")
    except Exception as e:
        error(f"Failed to create OS description: {e}")