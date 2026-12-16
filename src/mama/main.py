from __future__ import annotations

import logging
import sys

from .bootinfo import bootinfo
from . import builder
from . import cli_commands
from .cli_commands import (
    list_kernels,
    select_kernel,
    select_machine,
    select_os,
)
from .cli_parser import HAS_ARGCOMPLETE, setup_cli_parser
from . import config
from .logger import Log, fatal
from .repository import MachineRepository

__all__ = [
    "main",
    "select_machine",
    "select_os",
    "select_kernel",
    "list_kernels",
    "bootinfo",
]


def main() -> None:
    parser = setup_cli_parser()

    if HAS_ARGCOMPLETE:
        import argcomplete
        argcomplete.autocomplete(parser)

    args = parser.parse_args()

    # Configure global debug flags
    if getattr(args, "debug", False):
        config.DEBUG = True
        Log.set_level(logging.DEBUG)
    if getattr(args, "debug_lock", False):
        config.DEBUG_LOCK = True
    if getattr(args, "debug_pid", False):
        config.DEBUG_PID = True

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Initialize machine repository data
    db_path = getattr(config, "DB_FILE", f"{getattr(config, 'MAMA_PATH', '/usr/share/mama')}/mama.db")
    try:
        if MachineRepository.load() is False:
            fatal(f"Failed to initialize database: {db_path}\n")
    except Exception:
        pass

    # Command Dispatch Routing
    if args.command == "list":
        cli_commands.cmd_list(
            item=args.item,
            target=args.target,
            fast=args.fast,
            verbose=getattr(args, "verbose", False),
        )

    elif args.command == "monitor":
        cli_commands.cmd_monitor(
            interval=args.interval,
            fast=args.fast,
            verbose=args.verbose,
        )

    elif args.command == "queue":
        cli_commands.cmd_queue(arg=args.machine)

    elif args.command == "log":
        cli_commands.cmd_log(
            arg=args.machine,
            vm=args.vm,
            follow=args.follow,
            clear=args.clear,
            rotate=getattr(args, "rotate", False),
            keep=getattr(args, "keep", 10),
        )

    elif args.command == "history":
        cli_commands.cmd_history(
            arg=args.machine,
            clear=getattr(args, "clear", False),
            os_name=getattr(args, "os_name", None),
        )

    elif args.command == "job":
        if args.job_action == "prepare":
            if not cli_commands.cmd_job_prepare(
                job_name=args.job_name,
                arch=args.arch,
                os_name=args.os,
                worker=args.worker,
                args=args.args,
                no_ssh_timeout=args.no_ssh_timeout,
                timeout=getattr(args, "timeout", None),
            ):
                sys.exit(1)
        elif args.job_action == "run":
            if not cli_commands.cmd_job_run(
                job_name=args.job_name,
                machine=args.machine,
                arch=args.arch,
                os_name=args.os,
                args=args.args,
                no_ssh_timeout=args.no_ssh_timeout,
                no_retry=args.no_retry,
                timeout=getattr(args, "timeout", None),
            ):
                sys.exit(1)
        else:
            parser.parse_args(["job", "--help"])

    elif args.command == "build-os":
        if not builder.build_os(
            arch=args.arch,
            os_name=args.os,
            builder=args.builder,
            packages=args.packages,
            kernel_repo=getattr(args, "kernel_repo", None),
            kernel_branch=getattr(args, "kernel_branch", None),
            kernel_config=getattr(args, "kernel_config", None),
            clean=getattr(args, "clean", False),
            optional_packages=getattr(args, "optional_packages", ""),
        ):
            sys.exit(1)

    elif args.command == "run-os-build-script":
        if not builder.run_os_build_script(
            arch=args.arch,
            os_name=args.os,
            packages=args.packages,
            kernel_repo=getattr(args, "kernel_repo", None),
            kernel_branch=getattr(args, "kernel_branch", None),
            kernel_config=getattr(args, "kernel_config", None),
            clean=getattr(args, "clean", False),
            optional_packages=getattr(args, "optional_packages", ""),
        ):
            sys.exit(1)

    elif args.command == "install-os":
        cli_commands.cmd_install_os(
            machine=args.machine,
            arch=args.arch,
            os_name=args.os,
            name=args.name,
        )

    elif args.command == "install-kernel":
        cli_commands.cmd_install_kernel(
            machine=args.machine,
            kernel_repo=args.kernel_repo,
            kernel_branch=getattr(args, "kernel_branch", None),
            kernel_config=getattr(args, "kernel_config", None),
            no_set_default=getattr(args, "no_set_default", False),
            clean=getattr(args, "clean", False),
        )

    elif args.command == "delete-os":
        cli_commands.cmd_delete_os(
            machine=args.machine,
            arch=args.arch,
            os_name=args.os,
        )

    elif args.command == "copy-os":
        cli_commands.cmd_copy_os(
            src_machine_name=args.src_mach,
            arch=args.arch,
            os_name=args.os,
            dst_machine_name=args.dst_mach,
            no_overwrite=args.no_overwrite,
        )

    elif args.command == "new":
        cli_commands.cmd_new()

    elif args.command == "new-os-desc":
        cli_commands.cmd_new_os_desc(
            arch=getattr(args, "arch", None),
            distro=getattr(args, "distro", None),
            version=getattr(args, "version", None),
            kernel=getattr(args, "kernel", None),
            name=getattr(args, "name", None),
        )

    elif args.command == "delete":
        cli_commands.cmd_delete(arg=args.machine)

    elif args.command == "info":
        cli_commands.cmd_info(arg=args.machine, verbose=getattr(args, "verbose", False))

    elif args.command == "start":
        cli_commands.cmd_start(arg=args.machine)

    elif args.command == "start-vm":
        cli_commands.cmd_start_vm(arg=args.machine)

    elif args.command == "vnc":
        cli_commands.cmd_vnc(arg=args.machine)

    elif args.command == "bmc":
        cli_commands.cmd_bmc(
            args=args.bmc_args,
            ip=getattr(args, "ip", None),
            web_port=getattr(args, "web_port", None),
        )

    elif args.command == "stop":
        cli_commands.cmd_stop(arg=args.machine)

    elif args.command == "clear":
        cli_commands.cmd_clear(arg=args.machine)

    elif args.command == "connect":
        cli_commands.cmd_connect(arg=args.machine)

    elif args.command == "set":
        cli_commands.cmd_set(
            machine=args.machine,
            attr=args.attr,
            val_list=args.val,
        )

    elif args.command == "get":
        cli_commands.cmd_get(
            machine=args.machine,
            attr=args.attr,
        )

    elif args.command == "reserve":
        cli_commands.cmd_reserve(arg=args.machine)

    elif args.command == "release":
        cli_commands.cmd_release(
            arg=args.machine,
            force=args.force,
        )

    elif args.command == "wait":
        cli_commands.cmd_wait(
            arg=args.machine,
            reason=args.reason,
        )

    elif args.command == "serve":
        cli_commands.cmd_serve()

    elif args.command == "ipxe":
        cli_commands.cmd_ipxe(
            mac=args.mac,
            server_ip=args.server_ip,
            port=args.port,
        )

    elif args.command == "bootinfo":
        cli_commands.cmd_bootinfo(
            mac=args.mac,
            server_ip=args.server_ip,
            port=args.port,
        )

    elif args.command == "dhcp":
        cli_commands.cmd_dhcp(
            dhcp_action=args.dhcp_action,
            mtu=getattr(args, "mtu", None),
        )

    elif args.command == "nfs":
        cli_commands.cmd_nfs(nfs_action=args.nfs_action)

    elif args.command in ("firewall", "fw"):
        cli_commands.cmd_firewall(
            fw_action=getattr(args, "fw_action", None),
            machine=getattr(args, "machine", None),
            os_name=getattr(args, "os", None),
            profile=getattr(args, "profile", getattr(args, "name", None)),
            description=getattr(args, "description", None),
            admin_ips=getattr(args, "admin_ips", None),
            blocked_subnets=getattr(args, "blocked_subnets", None),
            allowed_out_ports=getattr(args, "allowed_out_ports", None),
            no_dns=getattr(args, "no_dns", False),
            no_mama_infra=getattr(args, "no_mama_infra", False),
        )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
