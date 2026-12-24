"""Cloud-internal addresses that look public.

Kept outside :mod:`omnigent.inner.egress`, whose import loads ``cryptography`` and
``httpx``: the git SSH and TCP egress brokers need this list in every helper.
"""

from __future__ import annotations

import ipaddress

# S2 (security): CSP-internal endpoints that present as globally
# routable IPs but actually reach inside the cloud tenant. These slip
# past every RFC-based "block private IP" check because the IANA
# / RFC1918 / RFC6598 / link-local classifications don't cover them
# — the cloud vendor just picked a public-looking IP and routes it
# only inside their own network.
#
# Stealing creds from these endpoints is the canonical SSRF-to-cloud
# escalation pattern (see "Capital One AWS metadata breach" for the
# 169.254.169.254 prior art that's now industry-standard to block).
# We block them by default alongside the broad ``not is_global``
# check so agents can't reach them via DNS rebinding even when the
# rule layer permits a wildcard.
#
# Each entry is a ``IPv4Network`` / ``IPv6Network`` so a future
# range-shaped trap (e.g. a /24) can be added without restructuring
# the check.
CLOUD_TRAP_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    # Azure WireServer / IaaS guest agent / virtual public IP. A
    # public-looking IPv4 that Azure routes only inside the Azure
    # network — used for boot-time guest agent communication, host
    # DNS, health probes, and as the legacy IaaS metadata anchor.
    # See: https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16
    ipaddress.ip_network("168.63.129.16/32"),
)
