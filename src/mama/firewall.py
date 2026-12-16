from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from rich.table import Table

from . import bmc
from . import config
from . import net_mgr
from .logger import debug, error, out
from .repository import MachineRepository
from .util import Util

if TYPE_CHECKING:
    from .machine import Machine

ZONE_PREFIX = "mama-"
POLICY_OUT_PREFIX = "mamao-"
POLICY_IN_PREFIX = "mamai-"
PROFILE_ID_MAX_LEN = 11
# Run before user-defined policies (default priority -1) so they can't bypass the sandbox
POLICY_PRIORITY = "-100"
ALL_VALUES = ("*", "all", "any")


class FirewallManager:
    """Manages system-level firewall policies and per-machine runtime sandboxing using firewalld."""

    _direct_access: Optional[bool] = None

    @classmethod
    def is_available(cls) -> bool:
        """Check if firewall-cmd is installed and executable."""
        if not getattr(config, "FIREWALL_ENABLED", True):
            return False
        return shutil.which("firewall-cmd") is not None

    @classmethod
    def has_direct_access(cls) -> bool:
        """True if firewall-cmd works without sudo: as root, or via a polkit rule (see INSTALL.md)."""
        if Util.is_root():
            return True
        if cls._direct_access is None:
            try:
                # Reading the permanent config needs the same polkit grant as changing it
                res = subprocess.run(["firewall-cmd", "--permanent", "--get-zones"], capture_output=True, text=True)
                cls._direct_access = res.returncode == 0
            except OSError:
                cls._direct_access = False
        return cls._direct_access

    @classmethod
    def run_cmd(cls, args: List[str]) -> Tuple[int, str, str]:
        """Execute a firewall-cmd command, prepending sudo if it can't be run directly."""
        base_cmd = ["firewall-cmd"] + args
        if cls.has_direct_access():
            cmd = base_cmd
        else:
            cmd = ["sudo", "-n"] + base_cmd

        try:
            res = subprocess.run(cmd, capture_output=True, text=True)
            return res.returncode, res.stdout.strip(), res.stderr.strip()
        except OSError as e:
            return 1, "", str(e)

    @classmethod
    def _profile_id(cls, profile_name: str) -> str:
        """Short, firewalld-safe identifier for a profile.

        firewalld limits zone names to 17 and policy names to 18 characters, so
        long names are truncated and suffixed with a hash to stay unique.
        """
        clean_name = re.sub(r"[^a-zA-Z0-9_\-]", "_", profile_name.strip().lower())
        if len(clean_name) > PROFILE_ID_MAX_LEN:
            digest = hashlib.sha1(profile_name.strip().encode()).hexdigest()[:4]
            clean_name = f"{clean_name[:PROFILE_ID_MAX_LEN - 5]}-{digest}"
        return clean_name

    @classmethod
    def get_zone_name(cls, profile_name: str) -> str:
        """Zone holding the profile's machine IPs; filters traffic from machines to the MAMA host."""
        return f"{ZONE_PREFIX}{cls._profile_id(profile_name)}"

    @classmethod
    def get_policy_names(cls, profile_name: str) -> Tuple[str, str]:
        """Policies filtering forwarded traffic (out of, into) the profile's machines."""
        pid = cls._profile_id(profile_name)
        return f"{POLICY_OUT_PREFIX}{pid}", f"{POLICY_IN_PREFIX}{pid}"

    @classmethod
    def parse_admin_ips(cls, raw: str) -> List[str]:
        """Parse comma- or whitespace-separated admin IPs."""
        if not raw:
            raw = getattr(config, "FIREWALL_ADMIN_IPS", "192.168.2.1")
        if raw.strip().lower() in ALL_VALUES:
            return ["*"]
        ips = [ip.strip() for ip in re.split(r"[,;\s]+", raw) if ip.strip()]
        return ips

    @classmethod
    def parse_blocked_subnets(cls, raw: str) -> List[str]:
        """Parse comma- or whitespace-separated blocked subnets."""
        if not raw:
            raw = getattr(config, "FIREWALL_LAN_NETWORK", "192.168.1.0/24")
        subnets = [s.strip() for s in re.split(r"[,;\s]+", raw) if s.strip()]
        return subnets

    @classmethod
    def parse_ports(cls, raw: str) -> List[Tuple[str, str]]:
        """Parse ports in the format 'port/proto' (e.g. '80/tcp', '443/tcp', '53/udp')."""
        ports: List[Tuple[str, str]] = []
        if not raw or raw.strip().lower() in ALL_VALUES:
            return ports
        for item in re.split(r"[,;\s]+", raw):
            item = item.strip()
            if not item:
                continue
            if "/" in item:
                p, proto = item.split("/", 1)
                ports.append((p.strip(), proto.strip().lower()))
            else:
                ports.append((item, "tcp"))
        return ports

    @classmethod
    def get_existing_zones(cls, permanent: bool = False) -> List[str]:
        """Return list of existing firewalld zones."""
        code, stdout, _ = cls.run_cmd((["--permanent"] if permanent else []) + ["--get-zones"])
        if code == 0 and stdout:
            return stdout.split()
        return []

    @classmethod
    def get_existing_policies(cls, permanent: bool = False) -> List[str]:
        """Return list of existing firewalld policies."""
        code, stdout, _ = cls.run_cmd((["--permanent"] if permanent else []) + ["--get-policies"])
        if code == 0 and stdout:
            return stdout.split()
        return []

    @classmethod
    def _reconcile(cls, scope: str, what: str, desired: List[str]) -> Tuple[bool, bool]:
        """Make the permanent list `what` (e.g. 'services', 'rich-rules') of a zone/policy match `desired`.

        Entries that are no longer desired are removed, so editing a profile never
        leaves stale rules behind. Returns (ok, changed).
        """
        code, stdout, stderr = cls.run_cmd(["--permanent", scope, f"--list-{what}"])
        if code != 0:
            debug(f"[Firewall] Could not list {what} of {scope}: {stderr}")
            return False, False
        current = stdout.splitlines() if what == "rich-rules" else stdout.split()
        current = [c.strip() for c in current if c.strip()]
        singular = what[:-1]

        ok = True
        changed = False
        for item in current:
            if item not in desired:
                code, _, stderr = cls.run_cmd(["--permanent", scope, f"--remove-{singular}={item}"])
                ok = ok and code == 0
                changed = True
        for item in desired:
            if item not in current:
                code, _, stderr = cls.run_cmd(["--permanent", scope, f"--add-{singular}={item}"])
                if code != 0:
                    debug(f"[Firewall] Could not add {singular} '{item}' to {scope}: {stderr}")
                    ok = False
                changed = True
        return ok, changed

    @classmethod
    def _set_value(cls, scope: str, what: str, value: str) -> Tuple[bool, bool]:
        """Set a single-valued permanent setting (e.g. 'target', 'priority'). Returns (ok, changed)."""
        code, stdout, _ = cls.run_cmd(["--permanent", scope, f"--get-{what}"])
        if code == 0 and stdout.strip() == value:
            return True, False
        code, _, stderr = cls.run_cmd(["--permanent", scope, f"--set-{what}={value}"])
        if code != 0:
            debug(f"[Firewall] Could not set {what}={value} on {scope}: {stderr}")
        return code == 0, True

    @classmethod
    def _infra_ports(cls) -> List[str]:
        ports = [f"{os.environ.get('PORT', 8080)}/tcp"]
        if getattr(config, "PACKAGE_PROXY_ENABLED", False) and getattr(config, "PACKAGE_PROXY_HOST", "") == config.MAMA_HOST:
            ports.append(f"{getattr(config, 'PACKAGE_PROXY_PORT', 3142)}/tcp")
        return ports

    @classmethod
    def _configure_profile(cls, profile: Dict[str, Any]) -> Tuple[bool, bool]:
        """Write the permanent zone and policies for a profile. Returns (ok, changed); needs a reload to take effect.

        The MAMA host is the machines' router, so:
          - the zone (sources = machine IPs) filters traffic from machines to the MAMA host itself,
          - the 'out' policy filters traffic routed from the machines (Internet, LAN),
          - the 'in' policy filters traffic routed to the machines (e.g. SSH from the LAN).
        Traffic between hosts on the same bridge is never routed and can't be filtered here.
        """
        p_name = profile.get("name", "").strip()
        zone = cls.get_zone_name(p_name)
        pol_out, pol_in = cls.get_policy_names(p_name)
        changed = False

        if zone not in cls.get_existing_zones(permanent=True):
            code, _, stderr = cls.run_cmd(["--permanent", f"--new-zone={zone}"])
            if code != 0 and "NAME_CONFLICT" not in stderr:
                debug(f"[Firewall] Could not create zone '{zone}': {stderr}")
                return False, changed
            changed = True

        existing_policies = cls.get_existing_policies(permanent=True)
        for pol in (pol_out, pol_in):
            if pol not in existing_policies:
                code, _, stderr = cls.run_cmd(["--permanent", f"--new-policy={pol}"])
                if code != 0 and "NAME_CONFLICT" not in stderr:
                    debug(f"[Firewall] Could not create policy '{pol}': {stderr}")
                    return False, changed
                changed = True

        results: List[Tuple[bool, bool]] = []

        # 1. Zone: what machines may reach on the MAMA host itself
        services: List[str] = []
        ports: List[str] = []
        if profile.get("allow_mama_infra", True):
            services += ["dhcp", "tftp", "nfs", "dns"]
            ports += cls._infra_ports()
        if profile.get("allow_dns", True) and "dns" not in services:
            services.append("dns")
        z_scope = f"--zone={zone}"
        results.append(cls._set_value(z_scope, "target", "default"))
        results.append(cls._reconcile(z_scope, "services", services))
        results.append(cls._reconcile(z_scope, "ports", ports))
        results.append(cls._reconcile(z_scope, "rich-rules", []))

        # 2. Outbound policy: machines -> anywhere routed (Internet, LAN)
        out_rules: List[str] = []
        for subnet in cls.parse_blocked_subnets(profile.get("blocked_subnets", "")):
            out_rules.append(f'rule priority="-10" family="ipv4" destination address="{subnet}" drop')
        if profile.get("allow_dns", True):
            for proto in ("udp", "tcp"):
                out_rules.append(f'rule family="ipv4" port port="53" protocol="{proto}" accept')
        raw_out_ports = str(profile.get("allowed_out_ports", "")).strip().lower()
        out_open = raw_out_ports in ALL_VALUES
        if not out_open:
            for port, proto in cls.parse_ports(raw_out_ports):
                out_rules.append(f'rule family="ipv4" port port="{port}" protocol="{proto}" accept')
        o_scope = f"--policy={pol_out}"
        results.append(cls._set_value(o_scope, "priority", POLICY_PRIORITY))
        results.append(cls._set_value(o_scope, "target", "ACCEPT" if out_open else "REJECT"))
        results.append(cls._reconcile(o_scope, "ingress-zones", [zone]))
        results.append(cls._reconcile(o_scope, "egress-zones", ["ANY"]))
        results.append(cls._reconcile(o_scope, "rich-rules", list(dict.fromkeys(out_rules))))

        # 3. Inbound policy: anywhere routed -> machines (admin SSH)
        admin_ips = cls.parse_admin_ips(profile.get("admin_ips", ""))
        in_open = admin_ips == ["*"]
        in_rules: List[str] = []
        if not in_open:
            for a_ip in admin_ips:
                in_rules.append(f'rule family="ipv4" source address="{a_ip}" port port="22" protocol="tcp" accept')
        i_scope = f"--policy={pol_in}"
        results.append(cls._set_value(i_scope, "priority", POLICY_PRIORITY))
        results.append(cls._set_value(i_scope, "target", "ACCEPT" if in_open else "REJECT"))
        results.append(cls._reconcile(i_scope, "ingress-zones", ["ANY"]))
        results.append(cls._reconcile(i_scope, "egress-zones", [zone]))
        results.append(cls._reconcile(i_scope, "rich-rules", list(dict.fromkeys(in_rules))))

        ok = all(r[0] for r in results)
        changed = changed or any(r[1] for r in results)
        return ok, changed

    @classmethod
    def reload(cls) -> bool:
        """Activate permanent configuration. MAMA source bindings are permanent, so they survive this."""
        code, _, stderr = cls.run_cmd(["--reload"])
        if code != 0:
            debug(f"[Firewall] Reload failed: {stderr}")
        return code == 0

    @classmethod
    def ensure_profile_zone(cls, profile: Dict[str, Any]) -> bool:
        """Create or update the firewalld zone and policies for the given profile and activate them."""
        p_name = profile.get("name", "").strip()
        if not p_name or p_name == "none":
            return True

        ok, changed = cls._configure_profile(profile)
        if changed:
            ok = cls.reload() and ok
        debug(f"[Firewall] Synchronized firewalld zone '{cls.get_zone_name(p_name)}' for profile '{p_name}'")
        return ok

    @classmethod
    def remove_profile_zone(cls, profile_name: str) -> bool:
        """Remove the firewalld zone and policies for a profile."""
        if not profile_name or profile_name == "none":
            return True
        pol_out, pol_in = cls.get_policy_names(profile_name)
        for pol in (pol_out, pol_in):
            cls.run_cmd(["--permanent", f"--delete-policy={pol}"])
        cls.run_cmd(["--permanent", f"--delete-zone={cls.get_zone_name(profile_name)}"])
        return cls.reload()

    @classmethod
    def _bind_ip(cls, ip: str, zone: str) -> bool:
        """Bind an IP to a zone, both at runtime and permanently so reloads and reboots keep it."""
        ok = True
        for perm in ([], ["--permanent"]):
            code, _, stderr = cls.run_cmd(perm + [f"--zone={zone}", f"--add-source={ip}"])
            if code != 0 and "ALREADY_ENABLED" not in stderr:
                debug(f"[Firewall] Failed to add source {ip} to zone {zone}{' (permanent)' if perm else ''}: {stderr}")
                ok = False
        return ok

    @classmethod
    def _unbind_ip(cls, ip: str, keep_zone: Optional[str] = None) -> None:
        """Remove an IP from whichever MAMA zone it is bound to (runtime and permanent)."""
        for perm in ([], ["--permanent"]):
            code, zone, _ = cls.run_cmd(perm + [f"--get-zone-of-source={ip}"])
            zone = zone.strip()
            if code == 0 and zone.startswith(ZONE_PREFIX) and zone != keep_zone:
                cls.run_cmd(perm + [f"--zone={zone}", f"--remove-source={ip}"])

    @classmethod
    def apply_for_machine(cls, mach: Machine) -> bool:
        """Bind a machine's IP to the zone of its assigned firewall profile."""
        if not cls.is_available():
            return True

        ip = mach.get_ip()
        if not ip:
            debug(f"[Firewall] Cannot apply firewall rule for '{mach.name}': machine has no IP address")
            return False

        prof = MachineRepository.get_firewall_profile_for_machine(mach.name, getattr(mach, "os", ""))
        p_name = prof.get("name", "none")

        if p_name == "none":
            cls._unbind_ip(ip)
            debug(f"[Firewall] Machine '{mach.name}' uses profile 'none'; no filtering applied")
            return True

        zone = cls.get_zone_name(p_name)
        pol_out, pol_in = cls.get_policy_names(p_name)
        policies = cls.get_existing_policies()
        if zone not in cls.get_existing_zones() or pol_out not in policies or pol_in not in policies:
            if not cls.ensure_profile_zone(prof):
                error(f"[Firewall] Failed to set up firewall profile '{p_name}' for {mach.name}")
                return False

        cls._unbind_ip(ip, keep_zone=zone)
        if cls._bind_ip(ip, zone):
            debug(f"[Firewall] Applied profile '{p_name}' (zone {zone}) to {mach.name} ({ip})")
            return True
        error(f"[Firewall] Failed to apply firewall profile '{p_name}' to {mach.name} ({ip})")
        return False

    @classmethod
    def remove_for_machine(cls, mach: Machine) -> bool:
        """Remove machine IP from all MAMA firewall zones upon shutdown."""
        if not cls.is_available():
            return True

        ip = mach.get_ip()
        if not ip:
            return True

        cls._unbind_ip(ip)
        debug(f"[Firewall] Cleared active firewall sources for {mach.name} ({ip})")
        return True

    @classmethod
    def get_active_sources(cls) -> Dict[str, List[str]]:
        """Return a mapping of mama zones to active IP sources."""
        result: Dict[str, List[str]] = {}
        if not cls.is_available():
            return result

        profiles = MachineRepository.get_firewall_profiles()
        for p in profiles:
            p_name = p.get("name", "")
            if not p_name or p_name == "none":
                continue
            zone = cls.get_zone_name(p_name)
            code, stdout, _ = cls.run_cmd([f"--zone={zone}", "--list-sources"])
            if code == 0 and stdout:
                sources = stdout.split()
                if sources:
                    result[p_name] = sources
        return result

    @classmethod
    def get_outside_zone(cls) -> Optional[str]:
        """Zone of the interface carrying the default route, where outside traffic arrives."""
        dev, _ = net_mgr.get_default_route()
        if dev:
            code, stdout, _ = cls.run_cmd([f"--get-zone-of-interface={dev}"])
            if code == 0 and stdout.strip():
                return stdout.strip()
        code, stdout, _ = cls.run_cmd(["--get-default-zone"])
        return stdout.strip() if code == 0 and stdout.strip() else None

    @classmethod
    def _sync_bmc_forwards(cls) -> Tuple[bool, bool]:
        """Forward each BMC's outside port to its web UI. Returns (ok, changed); needs a reload.

        Only forwards on ports in the BMC port range are touched, so forwards set up
        by hand elsewhere are kept.
        """
        zone = cls.get_outside_zone()
        desired = bmc.forward_ports(MachineRepository.get_bmcs())
        if not zone:
            if desired:
                error("[Firewall] Could not find the firewalld zone of the default route interface; BMCs are not forwarded")
                return False, False
            return True, False

        scope = f"--zone={zone}"
        code, stdout, stderr = cls.run_cmd(["--permanent", scope, "--list-forward-ports"])
        if code != 0:
            debug(f"[Firewall] Could not list forward ports of {zone}: {stderr}")
            return False, False

        ok = True
        changed = False
        for entry in stdout.split():
            fields = bmc.parse_forward_port(entry)
            if not fields or not fields["port"].isdigit() or not bmc.is_managed_port(int(fields["port"])):
                continue
            if entry not in desired:
                code, _, stderr = cls.run_cmd(["--permanent", scope, f"--remove-forward-port={entry}"])
                ok = ok and code == 0
                changed = True
        current = stdout.split()
        for entry in desired:
            if entry not in current:
                code, _, stderr = cls.run_cmd(["--permanent", scope, f"--add-forward-port={entry}"])
                if code != 0:
                    error(f"[Firewall] Could not add BMC forward '{entry}' to zone {zone}: {stderr}")
                    ok = False
                changed = True
        return ok, changed

    @classmethod
    def sync(cls) -> bool:
        """Reconcile firewalld zones, policies and IP bindings with the database and running machines."""
        if not cls.is_available():
            return False

        ok = True
        changed = False
        wanted_zones: List[str] = []
        wanted_policies: List[str] = []
        for p in MachineRepository.get_firewall_profiles():
            p_name = p.get("name", "")
            if not p_name or p_name == "none":
                continue
            wanted_zones.append(cls.get_zone_name(p_name))
            wanted_policies.extend(cls.get_policy_names(p_name))
            p_ok, p_changed = cls._configure_profile(p)
            if not p_ok:
                error(f"[Firewall] Failed to configure firewall profile '{p_name}'")
            ok = ok and p_ok
            changed = changed or p_changed

        # Drop zones/policies of deleted or renamed profiles (and their stale bindings)
        for pol in cls.get_existing_policies(permanent=True):
            if pol.startswith((POLICY_OUT_PREFIX, POLICY_IN_PREFIX)) and pol not in wanted_policies:
                cls.run_cmd(["--permanent", f"--delete-policy={pol}"])
                changed = True
        for zone in cls.get_existing_zones(permanent=True):
            if zone.startswith(ZONE_PREFIX) and zone not in wanted_zones:
                cls.run_cmd(["--permanent", f"--delete-zone={zone}"])
                changed = True

        bmc_ok, bmc_changed = cls._sync_bmc_forwards()
        ok = ok and bmc_ok
        changed = changed or bmc_changed

        if changed and not cls.reload():
            return False

        from .machine import Machine
        desired: Dict[str, str] = {}
        for mach in Machine.get_all():
            # Machines booted outside of 'mama start' still report state via iPXE
            if not (mach.is_started or mach.state not in ("offline", "")):
                continue
            ip = mach.get_ip()
            if not ip:
                continue
            prof = MachineRepository.get_firewall_profile_for_machine(mach.name, getattr(mach, "os", ""))
            if prof.get("name", "none") != "none":
                desired[ip] = cls.get_zone_name(prof["name"])

        for zone in wanted_zones:
            for perm in ([], ["--permanent"]):
                code, stdout, _ = cls.run_cmd(perm + [f"--zone={zone}", "--list-sources"])
                if code != 0:
                    continue
                for ip in stdout.split():
                    if desired.get(ip) != zone:
                        cls.run_cmd(perm + [f"--zone={zone}", f"--remove-source={ip}"])

        for ip, zone in desired.items():
            cls._unbind_ip(ip, keep_zone=zone)
            ok = cls._bind_ip(ip, zone) and ok

        return ok

    @classmethod
    def format_profile_rules_table(cls, profile: Dict[str, Any]) -> Table:
        """Format a rich Table representing the rules in the profile matching the user's dashboard layout."""
        p_name = profile.get("name", "none")
        desc = profile.get("description", "")
        table = Table(
            title=f"Firewall Profile: {p_name} ({desc})",
            header_style="bold cyan",
            border_style="bright_blue",
        )
        table.add_column("Dir", style="bold", justify="center")
        table.add_column("Action", style="bold", justify="center")
        table.add_column("Protocol", style="dim", justify="center")
        table.add_column("Source", style="yellow")
        table.add_column("Destination", style="cyan")
        table.add_column("Port", style="green")
        table.add_column("Comment", style="italic")

        if p_name == "none":
            table.add_row("ANY", "[green]ACCEPT[/green]", "all", "*", "*", "*", "Pass-through (no firewall filtering)")
            return table

        # 1. Inbound access
        admin_ips = cls.parse_admin_ips(profile.get("admin_ips", ""))
        if admin_ips == ["*"]:
            table.add_row("IN", "[green]ACCEPT[/green]", "all", "*", "*", "*", "Fully accessible from the outside")
        else:
            for ip in admin_ips:
                label = "MAMA server" if ip == getattr(config, "MAMA_HOST", "192.168.2.1") else "Admin device"
                table.add_row("IN", "[green]ACCEPT[/green]", "tcp", ip, "*", "22 (SSH)", f"Allow SSH from {label}")
            table.add_row("IN", "[red]DROP[/red]", "all", "*", "*", "*", "Reject everything else coming IN")

        # 2. Access to the MAMA host itself
        mama_ip = getattr(config, "MAMA_HOST", "192.168.2.1")
        if profile.get("allow_mama_infra", True):
            infra_ports = ", ".join(["67", "69", "2049", "53"] + [p.split("/")[0] for p in cls._infra_ports()])
            table.add_row("OUT", "[green]ACCEPT[/green]", "udp/tcp", "*", mama_ip, infra_ports, "MAMA core (DHCP, TFTP, NFS, DNS, HTTP boot)")
        elif profile.get("allow_dns", True):
            table.add_row("OUT", "[green]ACCEPT[/green]", "udp/tcp", "*", mama_ip, "53", "MAMA DNS")
        table.add_row("OUT", "[red]REJECT[/red]", "all", "*", mama_ip, "*", "Everything else to the MAMA host")

        # 3. Outbound blocked subnets (internal network isolation), evaluated before any accept
        blocked_subnets = cls.parse_blocked_subnets(profile.get("blocked_subnets", ""))
        for subnet in blocked_subnets:
            table.add_row("OUT", "[red]DROP[/red]", "all", "*", subnet, "*", f"Block access to internal network ({subnet})")

        # 4. Outbound DNS
        if profile.get("allow_dns", True):
            table.add_row("OUT", "[green]ACCEPT[/green]", "udp/tcp", "*", "*", "53 (DNS)", "Allow DNS resolution")

        # 5. Outbound allowed ports / Internet
        raw_out_ports = str(profile.get("allowed_out_ports", "")).strip().lower()
        if raw_out_ports in ALL_VALUES:
            table.add_row("OUT", "[green]ACCEPT[/green]", "all", "*", "Internet (WAN)", "*", "Allow outbound Internet access")
        else:
            allowed_ports = cls.parse_ports(profile.get("allowed_out_ports", ""))
            for port, proto in allowed_ports:
                comment = "Allow Web / Packages" if port in ("80", "443") else f"Allow port {port}"
                table.add_row("OUT", "[green]ACCEPT[/green]", proto, "*", "*", port, comment)
            table.add_row("OUT", "[red]REJECT[/red]", "all", "*", "*", "*", "Reject everything else going OUT")

        return table
