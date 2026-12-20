# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Validate explicitly configured proxy peers without assuming a hosting provider."""
from __future__ import annotations

import ipaddress
import re


DEFAULT_LOGIN_RATE_MODE = "global"


def validated_login_rate_mode(value: str | None) -> str:
    """An omitted mode selects one service-wide bucket, never inferred IP trust."""
    if value is None:
        return DEFAULT_LOGIN_RATE_MODE
    if value not in ("global", "verified-peer"):
        raise ValueError("Login rate mode must be global or verified-peer")
    return value


def login_proxy_configuration(mode: str | None, proxy_value: str | None) -> tuple[str, list[str]]:
    """Validate the shared runner/preflight contract without assuming provider trust."""
    mode = validated_login_rate_mode(mode)
    trusted = trusted_proxy_networks(proxy_value)
    if mode == "global" and trusted:
        raise ValueError("Global login rate mode requires trusted proxies to be unset or blank")
    if mode == "verified-peer" and not trusted:
        raise ValueError("Verified-peer login rate mode requires explicit verified proxy IPs/CIDRs")
    return mode, trusted


def trusted_proxy_networks(value: str | None) -> list[str]:
    """Return canonical IP/CIDR entries for Uvicorn, or no trust when unset.

    Configuration is comma-separated with optional surrounding ASCII spaces.
    CIDRs must be explicit network addresses: host bits are never silently masked.
    This validates syntax and rejects universal trust; operators must separately
    verify that every listed peer/network is their actual trusted reverse proxy.
    """
    if value is None:
        return []
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("Trusted proxies must be a comma-separated string of IP addresses or CIDRs")
    if re.search(r"[^0-9a-fA-F.:/, ]", value):
        raise ValueError("Trusted proxies accept IP/CIDR values only, without controls, wildcards, hostnames or zones")
    if not value.strip(" "):
        return []

    result: list[str] = []
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in value.split(","):
        entry = raw.strip(" ")
        if not entry:
            raise ValueError("Trusted proxy configuration contains an empty entry")
        try:
            if "/" in entry:
                address, prefix = entry.split("/")
                if not address or not re.fullmatch(r"[0-9]{1,3}", prefix):
                    raise ValueError("Use a numeric CIDR prefix")
                network = ipaddress.ip_network(entry, strict=True)
                if network.prefixlen == 0:
                    raise ValueError("Universal proxy trust is not permitted")
                normalized = str(network)
            else:
                host = ipaddress.ip_address(entry)
                network = ipaddress.ip_network(f"{host}/{host.max_prefixlen}")
                normalized = str(host)
        except ValueError as error:
            raise ValueError("Trusted proxies require explicit valid IP addresses or strict CIDRs; universal trust is not permitted") from error
        networks.append(network)
        if normalized not in result:
            result.append(normalized)

    # Splitting a default route into multiple CIDRs must not enable trust-all.
    for version in (4, 6):
        entries = [network for network in networks if network.version == version]
        if any(network.prefixlen == 0 for network in ipaddress.collapse_addresses(entries)):
            raise ValueError("Combined trusted proxy ranges must not cover every address")
    return result
