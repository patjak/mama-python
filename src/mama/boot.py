#!/usr/bin/env python3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import pathlib
import shutil
import sys
import urllib.parse

from . import config
from . import net_mgr
from .bootinfo import bootinfo, generate_ipxe_menu
from .dhcp import DnsmasqManager
from .machine import Machine
from .nfs import NfsManager
from .os_mgr import Os
from .repository import MachineRepository


class iPXEHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        url_path = parsed_url.path

        mama_base = pathlib.Path(config.MAMA_PATH).resolve()

        clean_path = url_path
        if clean_path.startswith("/mama/"):
            clean_path = clean_path[len("/mama/") :]
        elif clean_path.startswith("/"):
            clean_path = clean_path[1:]

        target_file = (mama_base / clean_path).resolve()

        is_safe = False
        try:
            target_file.relative_to(mama_base)
            is_safe = True
        except ValueError:
            is_safe = False

        # Exclude /boot.py so dynamic iPXE script handling is never bypassed
        if clean_path != "boot.py" and is_safe and target_file.exists() and target_file.is_file():
            mach_name = ""
            client_mac = ""
            fname = target_file.name
            try:
                parts = pathlib.Path(clean_path).parts
                if len(parts) >= 2 and parts[0] == "machines":
                    mach_name = parts[1]
                    if fname.startswith("initrd"):
                        Machine.set_state_by_name(mach_name, "initrd")
                    elif fname.startswith(("vmlinuz", "Image", "vmlinux")):
                        Machine.set_state_by_name(mach_name, "kernel")
                    else:
                        Machine.set_state_by_name(mach_name, fname)
                else:
                    client_ip = self.client_address[0]
                    client_mac = net_mgr.clean_mac(net_mgr.get_mac_from_ip(client_ip))
                    if client_mac:
                        if fname.startswith("initrd"):
                            Machine.set_state_by_mac(client_mac, "initrd")
                        elif fname.startswith(("vmlinuz", "Image", "vmlinux")):
                            Machine.set_state_by_mac(client_mac, "kernel")
                        else:
                            Machine.set_state_by_mac(client_mac, fname)
            except Exception as e:
                sys.stderr.write(f"[boot.py] Error updating state for static file transfer: {e}\n")

            transferred = self._send_file(target_file)

            # Transition state to 'booting' once kernel / initrd file transfer finishes
            if transferred and fname.startswith(("initrd", "vmlinuz", "Image", "vmlinux")):
                try:
                    if mach_name:
                        Machine.set_state_by_name(mach_name, "booting")
                    elif client_mac:
                        Machine.set_state_by_mac(client_mac, "booting")
                except Exception as e:
                    sys.stderr.write(f"[boot.py] Error updating state to booting: {e}\n")

            return

        params = urllib.parse.parse_qs(parsed_url.query)

        host_header = self.headers.get("Host", "")
        server_ip = host_header.split(":")[0] if host_header else config.MAMA_HOST

        if host_header and ":" in host_header:
            try:
                server_port = int(host_header.split(":")[1])
            except ValueError:
                server_port = getattr(self.server, "server_port", int(os.environ.get("PORT", 8080)))
        else:
            server_port = getattr(self.server, "server_port", int(os.environ.get("PORT", 8080)))

        client_ip = self.client_address[0]

        mac_param = params.get("MAC") or params.get("mac")
        if mac_param and mac_param[0]:
            mac = net_mgr.clean_mac(mac_param[0])
        else:
            mac = net_mgr.clean_mac(net_mgr.get_mac_from_ip(client_ip))

        if not mac:
            response = "#!ipxe\necho No MAC specified\nshell\n"
            self._send_response(200, response)
            return

        try:
            Machine.set_state_by_mac(mac, "ipxe")
            if getattr(config, "DHCP_ENABLED", True):
                DnsmasqManager.sync_leases_to_db()
        except Exception as e:
            sys.stderr.write(f"[boot.py] Error setting state for MAC {mac}: {e}\n")

        MachineRepository.load()
        mach = Machine.find_by_mac(mac)

        menu_param = params.get("menu", ["1"])[0].lower()
        skip_menu = menu_param in ("0", "false", "no")
        os_param = params.get("os", [None])[0]

        # 1. If an OS was explicitly requested (e.g. from iPXE menu selection):
        if mach and os_param:
            chosen_os = os_param.strip()
            if chosen_os and chosen_os != mach.os:
                parts = chosen_os.split("/", 1)
                arch = parts[0]
                os_name = parts[1] if len(parts) > 1 else ""
                if chosen_os == "NONE/NONE" or Os.is_runnable(arch, os_name, mach):
                    mach.set("os", chosen_os)

        # The machine has a lease by now, so (re)bind it to its profile for the OS it is booting.
        # At 'mama start' the IP may still be unknown, which would leave it unfiltered.
        if mach and getattr(config, "FIREWALL_ENABLED", True):
            try:
                from .firewall import FirewallManager
                FirewallManager.apply_for_machine(mach)
            except Exception as fe:
                sys.stderr.write(f"[boot.py] Error applying firewall for {mach.name}: {fe}\n")

        # 2. Check if we should display the interactive iPXE boot menu
        menu_timeout = getattr(config, "BOOT_MENU_TIMEOUT", 3)
        menu_enabled = getattr(config, "BOOT_MENU_ENABLED", True)
        menu_single_os = getattr(config, "BOOT_MENU_SINGLE_OS", False)

        if mach and mach.os != "NONE/NONE" and menu_enabled and menu_timeout > 0 and not skip_menu:
            installed = mach.get_installed_oses()
            if len(installed) > 1 or (len(installed) == 1 and menu_single_os):
                response = generate_ipxe_menu(mach, server_ip, server_port, timeout_secs=menu_timeout)
                self._send_response(200, response)
                return

        # 3. Direct boot
        try:
            kernel, initrd, append = bootinfo(mac, server_ip, server_port)
            response = f"#!ipxe\ninitrd {initrd} ||\nkernel {kernel} {append} ||\nboot || shell\n"
        except SystemExit:
            response = "#!ipxe\necho Machine not configured or skipping iPXE\nexit 1\n"
        except Exception as e:
            response = f"#!ipxe\necho Error generating boot config: {e}\nshell\n"

        self._send_response(200, response)

    def _send_file(self, file_path: pathlib.Path) -> bool:
        try:
            file_size = file_path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(file_size))
            self.end_headers()

            with open(file_path, "rb") as f:
                shutil.copyfileobj(f, self.wfile)
            return True
        except (BrokenPipeError, ConnectionResetError):
            sys.stderr.write(f"[boot.py] Client {self.address_string()} disconnected during {file_path.name}\n")
            return False
        except Exception as e:
            try:
                self.send_error(500, f"Error reading file: {e}")
            except Exception:
                pass
            return False

    def _send_response(self, status_code: int, body: str) -> None:
        try:
            encoded = body.encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            sys.stderr.write(f"[boot.py] Error sending response: {e}\n")

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write(f"[boot.py] {self.address_string()} - {format % args}\n")


def main() -> None:
    port = int(os.environ.get("PORT", 8080))
    bind_addr = os.environ.get("BIND_ADDR", config.MAMA_HOST)

    MachineRepository.load()

    if getattr(config, "DHCP_ENABLED", True):
        sys.stderr.write("[boot.py] Synchronizing dnsmasq DHCP/TFTP server...\n")
        DnsmasqManager.reload_or_restart()
        DnsmasqManager.sync_leases_to_db()
    else:
        DnsmasqManager.generate_autoexec_ipxe()

    if getattr(config, "NFS_ENABLED", True):
        sys.stderr.write("[boot.py] Synchronizing NFS server exports...\n")
        NfsManager.reload_or_restart()

    if getattr(config, "FIREWALL_ENABLED", True):
        from .firewall import FirewallManager
        if FirewallManager.is_available():
            sys.stderr.write("[boot.py] Synchronizing firewalld profiles and active machine rules...\n")
            FirewallManager.sync()

    print(f"Starting MAMA iPXE Server on http://{bind_addr}:{port}...")
    server = ThreadingHTTPServer((bind_addr, port), iPXEHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
        server.server_close()


if __name__ == "__main__":
    main()