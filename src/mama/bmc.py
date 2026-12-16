from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import config
from . import net_mgr

# Outside ports from BMC_BASE_PORT up to this many above it belong to MAMA; forwards there are managed
BMC_PORT_SPAN = 1000


def public_host() -> str:
    """Outside address of the MAMA host that BMC web UIs are forwarded from."""
    host = getattr(config, "BMC_PUBLIC_HOST", "")
    if host:
        return host
    _, src = net_mgr.get_default_route()
    return src or ""


def _url(host: str, port: int, web_port: int) -> str:
    scheme = "http" if web_port == 80 else "https"
    default = 80 if scheme == "http" else 443
    return f"{scheme}://{host}" if port == default else f"{scheme}://{host}:{port}"


def web_url(bmc: Dict[str, Any]) -> str:
    """Address to open the BMC's web UI from outside the MAMA network."""
    host = public_host() or "<mama-host>"
    return _url(host, int(bmc["port"]), int(bmc.get("web_port") or 443))


def local_url(bmc: Dict[str, Any]) -> str:
    """Address of the BMC's web UI inside the MAMA network."""
    web_port = int(bmc.get("web_port") or 443)
    return _url(bmc.get("ip") or "-", web_port, web_port)


def is_managed_port(port: int) -> bool:
    base = int(getattr(config, "BMC_BASE_PORT", 8443))
    return base <= port < base + BMC_PORT_SPAN


def forward_ports(bmcs: List[Dict[str, Any]]) -> List[str]:
    """firewalld forward-port entries for the BMCs that have an IP."""
    return [
        f"port={b['port']}:proto=tcp:toport={b.get('web_port') or 443}:toaddr={b['ip']}"
        for b in bmcs
        if b.get("ip")
    ]


def parse_forward_port(entry: str) -> Optional[Dict[str, str]]:
    """Split 'port=..:proto=..:toport=..:toaddr=..' into its fields."""
    fields = dict(part.partition("=")[::2] for part in entry.split(":"))
    return fields if "port" in fields and "proto" in fields else None
