"""Health-check probe: exits 0 if /healthz responds 200, 1 otherwise.

Probes the liveness endpoint (/healthz), not the readiness endpoint (/readyz).
This ensures that a powered-off printer or disconnected camera (which are normal
operational states) does not mark the container unhealthy.  The container is only
flagged unhealthy when the process itself is broken (e.g. watcher task dead).

The probe targets BIND_HOST when it is a specific address (e.g. a LAN IP):
nothing listens on localhost in that case, so probing localhost would report
the container unhealthy while it works normally.  Wildcard (0.0.0.0 / ::) and
loopback bind addresses are probed via localhost.

Usage (from Dockerfile / compose healthcheck):
    python -m sentinel.healthcheck
"""

from __future__ import annotations

import ipaddress
import os
import sys
import urllib.request


def probe_host() -> str:
    """Return the host to probe, derived from BIND_HOST."""
    host = os.getenv("BIND_HOST", "0.0.0.0").strip()
    if not host or host.lower() == "localhost":
        return "localhost"
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        addr = ipaddress.ip_address(bare)
    except ValueError:
        # A hostname rather than an IP literal: probe it as configured.
        return host
    if addr.is_unspecified or addr.is_loopback:
        return "localhost"
    return f"[{addr}]" if addr.version == 6 else str(addr)


def main() -> None:
    try:
        port = os.getenv("BIND_PORT", "8000")
        url = f"http://{probe_host()}:{port}/healthz"
        with urllib.request.urlopen(url, timeout=5) as resp:
            sys.exit(0 if resp.status == 200 else 1)
    except Exception:
        sys.exit(1)


if __name__ == "__main__":
    main()
