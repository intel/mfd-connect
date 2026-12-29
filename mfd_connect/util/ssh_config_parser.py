# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: MIT
"""Utility for parsing ~/.ssh/config and resolving Host mnemonics."""

import getpass
import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

import paramiko


@dataclass
class SSHHostConfig:
    """Resolved SSH config for a single Host mnemonic."""

    hostname: str
    user: str
    port: int = 22
    identity_file: list[str] = field(default_factory=list)
    strict_host_key_checking: bool = True
    proxy_jump: str | None = None
    proxy_chain: list["SSHHostConfig"] = field(default_factory=list)


def parse_ssh_config(config_path: str | Path | None = None) -> paramiko.SSHConfig:
    """Parse an SSH config file.

    :param config_path: Path to SSH config file. Defaults to ~/.ssh/config.
    :return: Parsed paramiko SSHConfig object.
    :raises FileNotFoundError: If config file does not exist.
    """
    if config_path is None:
        config_path = Path.home() / ".ssh" / "config"
    config_path = Path(config_path)
    if not config_path.exists():
        raise FileNotFoundError(f"SSH config not found: {config_path}")
    ssh_config = paramiko.SSHConfig()
    with open(config_path) as f:
        ssh_config.parse(f)
    return ssh_config


def _parse_proxy_jump_hop(hop_spec: str) -> tuple[str, str | None, int | None]:
    """Parse a single ProxyJump hop specification.

    Handles formats like ``host``, ``user@host``, ``host:port``,
    and ``user@host:port`` as allowed by OpenSSH. An IPv6 address may be
    bare or written as ``[address]`` / ``[address]:port``. A hop may also be an
    ``ssh://`` URI.

    :param hop_spec: Single hop string from a ProxyJump value.
    :return: Tuple of (mnemonic_or_host, user_override, port_override).
    """
    user_override: str | None = None
    port_override: int | None = None
    spec = hop_spec.strip()
    if spec.startswith("ssh://"):
        spec = spec.removeprefix("ssh://").removesuffix("/")
    if "@" in spec:
        user_override, spec = spec.rsplit("@", 1)
    # A bare IPv6 address has several colons and does not match, so it stays whole.
    match = re.fullmatch(r"(?:\[(?P<address>.+)\]|(?P<name>[^:]+))(?::(?P<port>\d+))?", spec)
    if match:
        spec = match["address"] or match["name"]
        if match["port"]:
            port_override = int(match["port"])
    return spec, user_override, port_override


def resolve_host(
    mnemonic: str,
    ssh_config: paramiko.SSHConfig,
    _visited: set[str] | None = None,
) -> SSHHostConfig:
    """Recursively resolve a Host mnemonic from SSH config.

    Resolves hostname, user, port, identity files, StrictHostKeyChecking
    and ProxyJump chains from the parsed SSH config.

    :param mnemonic: Host alias from ~/.ssh/config, or the host of a ProxyJump hop.
    :param ssh_config: Parsed paramiko SSHConfig.
    :param _visited: Internal set for circular ProxyJump detection.
    :return: Fully resolved SSHHostConfig with proxy chain.
    :raises ValueError: If the requested mnemonic is not found or circular ProxyJump detected.
    """
    is_hop = _visited is not None
    if _visited is None:
        _visited = set()
    if mnemonic in _visited:
        raise ValueError(f"Circular ProxyJump detected: {mnemonic}")
    _visited.add(mnemonic)

    lookup = ssh_config.lookup(mnemonic)
    hostname = lookup.get("hostname", mnemonic)

    # OpenSSH connects to a ProxyJump hop that has no Host block, so only the
    # requested mnemonic must be known. A bare "*" block does not make it known.
    patterns = ssh_config.get_hostnames() - {"*"}
    known = mnemonic in patterns or any(fnmatch(mnemonic, pattern) for pattern in patterns)
    if not is_hop and hostname == mnemonic and not known:
        raise ValueError(f"Host mnemonic '{mnemonic}' not found in SSH config")

    user = lookup.get("user", getpass.getuser())
    port = int(lookup.get("port", 22))
    identity_file = lookup.get("identityfile", [])
    strict = lookup.get("stricthostkeychecking", "yes") != "no"
    proxy_jump_raw = lookup.get("proxyjump")
    if proxy_jump_raw and proxy_jump_raw.lower() == "none":
        proxy_jump_raw = None

    host_config = SSHHostConfig(
        hostname=hostname,
        user=user,
        port=port,
        identity_file=identity_file,
        strict_host_key_checking=strict,
        proxy_jump=proxy_jump_raw,
    )

    if proxy_jump_raw:
        hops = [h.strip() for h in proxy_jump_raw.split(",")]
        chain: list[SSHHostConfig] = []
        for hop_spec in reversed(hops):
            mnemonic, user_override, port_override = _parse_proxy_jump_hop(hop_spec)
            if not mnemonic:
                raise ValueError(f"Empty ProxyJump hop in '{proxy_jump_raw}'")
            hop_config = resolve_host(mnemonic, ssh_config, set(_visited))
            if user_override:
                hop_config.user = user_override
            if port_override is not None:
                hop_config.port = port_override
            chain.append(hop_config)
            chain.extend(hop_config.proxy_chain)
        host_config.proxy_chain = chain

    return host_config
