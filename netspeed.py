#!/usr/bin/env python3
"""Measure link speed and real TCP and UDP file-transfer throughput.

The controller copies this file to each target and starts ``serve``.
Run ``python3 netspeed.py --help`` for examples, the config file, and the
expected-speed table.
"""

from __future__ import annotations

import argparse
import configparser
import http.server
import socketserver
import ctypes
import gc
import glob
import hmac
import html as html_module
import json
import os
from datetime import datetime
import platform
import webbrowser
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PORT = 18732
DEFAULT_SIZE = 256_000_000
DEFAULT_BANDWIDTH = 1_000_000_000
MCAST_DEFAULT_ADDR = "232.168.1.1"
MCAST_DEFAULT_PORT = 9900
MCAST_DEFAULT_INTERFACE = "br0"
MCAST_DEFAULT_BITRATE = "800m"
MCAST_DEFAULT_BLOCKSIZE = 1456
MCAST_RECEIVER_WAIT = 3
MCAST_START_TIMEOUT = 15
UDP_MIN_DATAGRAM = 1472
UDP_MAX_DATAGRAM = 8192
UDP_TARGET_PPS = 20_000
UDP_MAX_PPS = 34_000
UDP_PACE_FRACTION = 0.90
UDP_GRACE = 0.35
TCP_CHUNK = 65536
CONNECT_TIMEOUT = 15
TRANSFER_TIMEOUT = 180
UDP_MAGIC = b"NSP1"
UDP_HDR = struct.Struct("!4sBBIQH")
VIRT_DRIVERS = {
    "virtio_net",
    "vmxnet3",
    "e1000",
    "e1000e",
    "hv_netvsc",
    "xen_netfront",
    "vif",
}
SIZE_SUFFIX = {
    "": 1,
    "B": 1,
    "K": 1_000,
    "KB": 1_000,
    "M": 1_000_000,
    "MB": 1_000_000,
    "G": 1_000_000_000,
    "GB": 1_000_000_000,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
}
BIT_SUFFIX = {
    "": 1,
    "K": 1_000,
    "KBPS": 1_000,
    "M": 1_000_000,
    "MBPS": 1_000_000,
    "G": 1_000_000_000,
    "GBPS": 1_000_000_000,
}


@dataclass(frozen=True)
class SpeedRow:
    mbps: int
    name: str
    link: str
    wire: str
    should: str
    typical: str
    typical_low: float


EXPECTED = (
    SpeedRow(100, "Fast Ethernet", "100 Mbps", "12.5 MB/s", "~95 Mbps", "11–12 MB/s", 11),
    SpeedRow(1000, "Gigabit", "1 Gbps", "125 MB/s", "~940 Mbps", "112–118 MB/s", 112),
    SpeedRow(2500, "2.5 Gigabit", "2.5 Gbps", "312.5 MB/s", "~2.35 Gbps", "280–295 MB/s", 280),
    SpeedRow(5000, "5 Gigabit", "5 Gbps", "625 MB/s", "~4.7 Gbps", "560–590 MB/s", 560),
    SpeedRow(10000, "10 Gigabit", "10 Gbps", "1.25 GB/s", "~9.4 Gbps", "1.10–1.18 GB/s", 1100),
)


class TransferError(Exception):
    """A remote copy, connection, or transfer failed."""


@dataclass(frozen=True)
class McastSettings:
    """udpcast parameters aligned with UCF udp_pushcourse (distinct port base by default)."""

    addr: str = MCAST_DEFAULT_ADDR
    port: int = MCAST_DEFAULT_PORT
    interface: str = MCAST_DEFAULT_INTERFACE
    max_bitrate: str = MCAST_DEFAULT_BITRATE
    blocksize: int = MCAST_DEFAULT_BLOCKSIZE
    ttl: int = 1
    max_wait: int = 60
    receiver_buf: int = 33_554_432
    sender_buf: int = 16_777_216
    full_duplex: bool = True


@dataclass
class Settings:
    user: str = "root"
    key: str | None = None
    strict_host_keys: bool = False
    port: int = DEFAULT_PORT
    size: int = DEFAULT_SIZE
    seconds: float = 0
    proto: str = "both"
    direction: str = "both"
    bandwidth: int | None = None
    hosts: list[str] | None = None
    connect_timeout: float = CONNECT_TIMEOUT
    config_path: str | None = None
    output: str | None = None
    mcast: bool = False
    http_port: int | None = None
    http_bind: str = "0.0.0.0"

    def __post_init__(self) -> None:
        if self.hosts is None:
            self.hosts = []


def die(message: str, code: int = 2) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def row_for(mbps: int | None) -> SpeedRow | None:
    if not mbps:
        return None
    for row in EXPECTED:
        if row.mbps == int(mbps):
            return row
    return None


def format_bitrate(bps: float) -> str:
    if bps >= 1_000_000_000:
        return f"{bps / 1_000_000_000:.2f} Gbps"
    if bps >= 1_000_000:
        mbps = bps / 1_000_000
        if mbps >= 100:
            return f"{mbps:.0f} Mbps"
        return f"{mbps:.1f} Mbps"
    return f"{bps / 1_000:.0f} Kbps"


def format_byterate(byte_rate: float) -> str:
    if byte_rate >= 1_000_000_000:
        return f"{byte_rate / 1_000_000_000:.2f} GB/s"
    if byte_rate >= 1_000_000:
        mb = byte_rate / 1_000_000
        if mb >= 100:
            return f"{mb:.0f} MB/s"
        return f"{mb:.1f} MB/s"
    if byte_rate >= 1_000:
        return f"{byte_rate / 1_000:.0f} KB/s"
    return f"{byte_rate:.0f} B/s"


def format_bytes(nbytes: float) -> str:
    if nbytes >= 1_000_000_000:
        text = f"{nbytes / 1_000_000_000:.2f}".rstrip("0").rstrip(".")
        return f"{text} GB"
    if nbytes >= 1_000_000:
        if nbytes % 1_000_000 == 0:
            return f"{int(nbytes / 1_000_000)} MB"
        return f"{nbytes / 1_000_000:.2f} MB"
    if nbytes >= 1_000:
        if nbytes % 1_000 == 0:
            return f"{int(nbytes / 1_000)} KB"
        return f"{nbytes / 1_000:.2f} KB"
    return f"{int(nbytes)} B"


def format_link_mbps(mbps: int) -> str:
    if mbps >= 1000:
        gbps = mbps / 1000
        if gbps == int(gbps):
            text = str(int(gbps))
        else:
            text = f"{gbps:.2f}".rstrip("0").rstrip(".")
        return f"{text} Gbps"
    return f"{mbps} Mbps"


def format_link(info: dict) -> str:
    iface = info.get("iface") or "?"
    detail = (info.get("detail") or "").strip()
    mbps = info.get("mbps")
    if mbps:
        speed = format_link_mbps(int(mbps))
        if detail:
            return f"{iface}  {speed} ({detail})"
        return f"{iface}  {speed}"
    if detail:
        return f"{iface}  {detail}"
    return f"{iface}  unknown"


def format_result(result: dict) -> str:
    loss = float(result.get("loss_pct") or 0)
    # A few percent of UDP loss is still a usable result. Reserve the
    # incomplete marker for a transfer that dropped a large share of the file.
    short = bool(result.get("incomplete")) and (result["proto"] == "tcp" or loss >= 10)
    incomplete = " (incomplete file)" if short else ""
    if result["proto"] == "tcp":
        seconds = float(result["seconds"])
        byte_rate = (result["bytes"] / seconds) if seconds > 0 else 0
        return (
            f"TCP {result['direction']}:  {format_bitrate(byte_rate * 8)}    "
            f"{format_byterate(byte_rate)}    {format_bytes(result['bytes'])} "
            f"in {seconds:.2f} s{incomplete}"
        )
    sent_seconds = float(result.get("sent_seconds") or 0)
    recv_seconds = float(result.get("seconds") or 0)
    if recv_seconds < 0.001:
        recv_seconds = sent_seconds
    sent_rate = (result["sent_bytes"] / sent_seconds) if sent_seconds > 0 else 0
    recv_rate = (result["bytes"] / recv_seconds) if recv_seconds > 0 else 0
    loss = float(result.get("loss_pct") or 0)
    return (
        f"UDP {result['direction']}:  sent {format_bitrate(sent_rate * 8)}, "
        f"received {format_bitrate(recv_rate * 8)} ({format_byterate(recv_rate)}), "
        f"loss {loss:.1f}%{incomplete}"
    )


def expected_hint(mbps: int | None) -> str | None:
    row = row_for(mbps)
    if row is None:
        return None
    return f"about {row.typical} for {row.name}"


def slow_note(mbps: int | None, result: dict) -> str | None:
    row = row_for(mbps)
    seconds = float(result.get("seconds") or 0)
    if row is None or seconds <= 0:
        return None
    byte_rate = result["bytes"] / seconds
    if byte_rate >= 0.5 * row.typical_low * 1_000_000:
        return None
    return (
        f"{result['proto'].upper()} {result['direction']} is well under the "
        f"{row.typical} typical for {row.name}"
    )


def bottleneck_mbps(local: dict, remote: dict) -> int | None:
    speeds = [value for value in (local.get("mbps"), remote.get("mbps")) if value]
    if not speeds:
        return None
    return int(min(speeds))


def loss_pct(sent: int, received: int) -> float:
    if sent <= 0:
        return 0.0
    missing = max(0, sent - received)
    return 100.0 * missing / sent


def transfer_limits(settings: Settings) -> tuple[int, float]:
    """Return (bytes, seconds). A positive duration overrides size."""
    if settings.seconds > 0:
        return 0, settings.seconds
    return settings.size, 0


def _parse_number(text: str, suffixes: dict[str, int], label: str) -> int:
    raw = str(text).strip().replace("_", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([A-Za-z]+)?", raw)
    if not match:
        raise ValueError(f"invalid {label}: {text}")
    suffix = (match.group(2) or "").upper()
    if suffix not in suffixes:
        raise ValueError(f"invalid {label}: {text}")
    value = int(float(match.group(1)) * suffixes[suffix])
    if value <= 0:
        raise ValueError(f"invalid {label}: {text}")
    return value


def parse_size(text: str) -> int:
    """Decimal byte count. 256M is 256,000,000 bytes."""
    return _parse_number(text, SIZE_SUFFIX, "size")


def parse_bandwidth(text: str) -> int:
    """Decimal bit rate. 1G is 1,000,000,000 bits/s."""
    return _parse_number(text, BIT_SUFFIX, "bandwidth")


def parse_bool(value: str, name: str) -> bool:
    text = str(value).strip().lower()
    if text in {"1", "yes", "true", "on"}:
        return True
    if text in {"0", "no", "false", "off"}:
        return False
    raise ValueError(f"invalid {name}: {value} (use yes or no)")


def check_choice(value: str, choices: tuple[str, ...], name: str) -> str:
    text = str(value).strip().lower()
    if text not in choices:
        joined = ", ".join(choices)
        raise ValueError(f"invalid {name}: {value} (use {joined})")
    return text


def expand_key(value: str, home: Path) -> str:
    text = value.strip()
    if text.startswith("~/"):
        return str(Path(home) / text[2:])
    return str(Path(text).expanduser())


def split_hosts(text: str) -> list[str]:
    return [part for part in text.replace(",", " ").split() if part]


def interpret_speed(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower().startswith("unknown"):
        return None
    try:
        value = int(float(text))
    except ValueError:
        return None
    if value <= 0 or value >= 65535:
        return None
    return value


def parse_ethtool_speed(text: str) -> int | None:
    match = re.search(r"Speed:\s*(\d+)\s*Mb/s", text)
    if not match:
        return None
    return interpret_speed(match.group(1))


def _speeds_in(text: str) -> list[int]:
    speeds = []
    for token in re.findall(r"(?i)\d+(?:\.\d+)?\s*g?base[-a-z0-9]*", text):
        mbps = media_to_mbps(token)
        if mbps:
            speeds.append(mbps)
    return speeds


def _ethtool_section(text: str, header: str) -> list[int]:
    speeds: list[int] = []
    capture = False
    for line in text.splitlines():
        if header in line:
            capture = True
            speeds.extend(_speeds_in(line.split(":", 1)[-1]))
            continue
        if not capture:
            continue
        if ":" in line:
            break
        speeds.extend(_speeds_in(line))
    return speeds


def parse_ethtool_link(text: str) -> dict:
    """Negotiated speed, the NIC's fastest mode, and the far end's fastest mode."""
    supported = _ethtool_section(text, "Supported link modes:")
    partner = _ethtool_section(text, "Link partner advertised link modes:")
    return {
        "mbps": parse_ethtool_speed(text),
        "nic_mbps": max(supported) if supported else None,
        "partner_mbps": max(partner) if partner else None,
    }


def parse_supported_media(text: str) -> int | None:
    """Fastest speed in a macOS ``ifconfig -m`` supported-media list."""
    speeds: list[int] = []
    capture = False
    for raw in text.splitlines():
        if "supported media:" in raw:
            capture = True
            continue
        if not capture:
            continue
        if "media" not in raw:
            break
        mbps = media_to_mbps(raw)
        if mbps:
            speeds.append(mbps)
    return max(speeds) if speeds else None


def parse_route_dev(text: str) -> str | None:
    match = re.search(r"\bdev\s+(\S+)", text)
    if not match:
        return None
    return match.group(1)


def resolve_ipv4(peer: str) -> str | None:
    """Turn a hostname into an IPv4 address for ``ip route get``."""
    peer = peer.strip()
    if not peer:
        return None
    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", peer):
        return peer
    try:
        return socket.getaddrinfo(peer, None, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except (socket.gaierror, IndexError, OSError):
        return None


def tool_binary(name: str) -> str | None:
    """Prefer /usr/sbin on RHEL foundations where PATH omits sbin for scripts."""
    for candidate in (f"/usr/sbin/{name}", f"/sbin/{name}"):
        if Path(candidate).is_file():
            return candidate
    return shutil.which(name)


def route_lookup_target(peer: str | None) -> str:
    if not peer:
        return "1.1.1.1"
    return resolve_ipv4(peer) or peer.strip()


def route_outgoing_iface(peer: str | None) -> tuple[str | None, str]:
    """Return (interface, ip route get stdout) for traffic toward peer."""
    ip = tool_binary("ip")
    if not ip:
        return None, ""
    target = route_lookup_target(peer)
    text = _run_text([ip, "-o", "route", "get", target])
    iface = parse_route_dev(text)
    if iface or not peer:
        return iface, text
    # Classroom foundations usually reach other Fx via br0; retry with an explicit source.
    if Path("/sys/class/net/br0").is_dir():
        addrs = _run_text([ip, "-o", "-4", "addr", "show", "dev", "br0"])
        for match in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", addrs):
            src = match.group(1)
            retry = _run_text([ip, "-o", "route", "get", target, "from", src])
            iface = parse_route_dev(retry)
            if iface:
                return iface, retry
        if not iface and target.startswith("172.25."):
            return "br0", text
    return iface, text


def parse_darwin_iface(text: str) -> str | None:
    for line in text.splitlines():
        if "interface:" in line:
            name = line.split(":", 1)[1].strip()
            return name or None
    return None


def media_to_mbps(text: str) -> int | None:
    gbase = re.search(r"(?i)(\d+(?:\.\d+)?)\s*gbase", text)
    if gbase:
        return int(float(gbase.group(1)) * 1000)
    base = re.search(r"(?i)(\d+(?:\.\d+)?)\s*base", text)
    if base:
        return int(float(base.group(1)))
    return None


def parse_ifconfig_media(text: str) -> tuple[int | None, str | None]:
    line = ""
    for raw in text.splitlines():
        if "media:" in raw:
            line = raw.strip()
            break
    if not line:
        return None, None
    paren = re.search(r"\(([^)]+)\)", line)
    blob = paren.group(1) if paren else line
    mbps = media_to_mbps(blob)
    token_match = re.search(r"(?i)(\d+(?:\.\d+)?\s*(?:g)?base[-a-z0-9]*)", blob)
    token = token_match.group(1).replace(" ", "") if token_match else None
    return mbps, token


def resolve_speed(own: int | None, slaves: list[tuple[str, int]]) -> tuple[int | None, str | None]:
    if own:
        return own, None
    known = [(name, speed) for name, speed in slaves if speed]
    if not known:
        return None, None
    slowest = min(speed for _, speed in known)
    names = ",".join(name for name, _ in known)
    return slowest, f"bridge via {names}"


def _linux_bridge_slaves(iface: str) -> list[str]:
    brif = Path(f"/sys/class/net/{iface}/brif")
    if not brif.is_dir():
        return []
    return sorted(entry.name for entry in brif.iterdir())


def _is_bridge_iface(iface: str) -> bool:
    return Path(f"/sys/class/net/{iface}/bridge").exists() or bool(_linux_bridge_slaves(iface))


def _slave_is_virtual(slave: str) -> bool:
    if slave.startswith(("vnet", "virbr", "tap", "tun", "veth", "docker")):
        return True
    return _driver_name(slave) in VIRT_DRIVERS


def _negotiated_mbps_slave(slave: str, ethtool_bin: str | None) -> int | None:
    speed = interpret_speed(_read_text(Path(f"/sys/class/net/{slave}/speed")))
    if speed:
        return speed
    if not ethtool_bin:
        return None
    eth = parse_ethtool_link(_run_text([ethtool_bin, slave]))
    return eth.get("mbps")


def unknown_detail(driver: str | None, iface: str | None) -> str:
    name = iface or ""
    if driver in VIRT_DRIVERS or name.startswith(("vnet", "virbr", "tap", "tun", "veth")):
        return "unknown (virtual NIC)"
    return "unknown"


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _driver_name(iface: str) -> str | None:
    link = Path(f"/sys/class/net/{iface}/device/driver")
    try:
        return link.resolve().name
    except OSError:
        return None


def _run_text(argv: list[str]) -> str:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout or ""


def detect_linux(peer: str | None) -> dict:
    iface, _route_text = route_outgoing_iface(peer)
    if not iface:
        return {"iface": None, "mbps": None, "detail": "unknown", "nic_mbps": None, "partner_mbps": None}
    ethtool_bin = tool_binary("ethtool")
    bridge = _is_bridge_iface(iface)
    ethtool = parse_ethtool_link(_run_text([ethtool_bin, iface]) if ethtool_bin else "")
    nic_mbps = ethtool["nic_mbps"]
    partner_mbps = ethtool["partner_mbps"]
    own: int | None = None
    slaves: list[tuple[str, int]] = []
    if bridge:
        # br0 has no real PHY; sysfs/ethtool on the bridge often lie (e.g. 10 Gbps).
        nic_caps: list[int] = []
        partner_caps: list[int] = []
        for slave in _linux_bridge_slaves(iface):
            if _slave_is_virtual(slave):
                continue
            speed = _negotiated_mbps_slave(slave, ethtool_bin)
            if speed:
                slaves.append((slave, speed))
            if ethtool_bin:
                slave_eth = parse_ethtool_link(_run_text([ethtool_bin, slave]))
                if slave_eth.get("nic_mbps"):
                    nic_caps.append(int(slave_eth["nic_mbps"]))
                if slave_eth.get("partner_mbps"):
                    partner_caps.append(int(slave_eth["partner_mbps"]))
        mbps, bridge_detail = resolve_speed(None, slaves)
        if nic_caps:
            nic_mbps = max(nic_caps)
        if partner_caps:
            partner_mbps = max(partner_caps)
    else:
        own = interpret_speed(_read_text(Path(f"/sys/class/net/{iface}/speed")))
        if own is None:
            own = ethtool["mbps"]
        mbps, bridge_detail = resolve_speed(own, slaves)
    if mbps:
        detail = bridge_detail or ""
    else:
        detail = unknown_detail(_driver_name(iface), iface)
    if _read_text(Path(f"/sys/class/net/{iface}/operstate")) == "down":
        detail = f"{detail}, link down" if detail else "link down"
    return {
        "iface": iface,
        "mbps": mbps,
        "detail": detail,
        "nic_mbps": nic_mbps,
        "partner_mbps": partner_mbps,
    }


def detect_darwin(peer: str | None) -> dict:
    target = peer if peer else "default"
    iface = parse_darwin_iface(_run_text(["route", "-n", "get", target]))
    if not iface:
        return {"iface": None, "mbps": None, "detail": "unknown", "nic_mbps": None, "partner_mbps": None}
    text = _run_text(["ifconfig", "-m", iface])
    if "supported media:" not in text:
        text = _run_text(["ifconfig", iface])
    mbps, token = parse_ifconfig_media(text)
    return {
        "iface": iface,
        "mbps": mbps,
        "detail": token or ("" if mbps else "unknown"),
        "nic_mbps": parse_supported_media(text),
        "partner_mbps": None,
    }


def detect_link(peer: str | None = None) -> dict:
    system = platform.system()
    try:
        if system == "Linux":
            return detect_linux(peer)
        if system == "Darwin":
            return detect_darwin(peer)
    except Exception:
        return {"iface": None, "mbps": None, "detail": "unknown"}
    return {"iface": None, "mbps": None, "detail": "unknown"}


def choose_bandwidth(local: dict, remote: dict, override: int | None) -> int:
    if override:
        return int(override)
    mbps = bottleneck_mbps(local, remote)
    if not mbps:
        return DEFAULT_BANDWIDTH
    return int(mbps) * 1_000_000


def expected_table() -> str:
    headers = ("NIC", "Link speed", "Wire capacity", "Should see", "Typical file transfer")
    rows = [(row.name, row.link, row.wire, row.should, row.typical) for row in EXPECTED]
    widths = [len(cell) for cell in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def fmt(row: tuple[str, ...]) -> str:
        return "  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()

    lines = [fmt(headers), fmt(tuple("-" * width for width in widths))]
    lines.extend(fmt(row) for row in rows)
    return "\n".join(lines)


def help_epilog() -> str:
    table = expected_table()
    return f"""
examples:
  python3 netspeed.py workstation servera
  python3 netspeed.py --user root --key ~/.ssh/lab_ed25519 172.25.250.10
  python3 netspeed.py --proto tcp --direction push --size 1G workstation
  python3 netspeed.py --proto udp --time 10 --bandwidth 1G workstation
  python3 netspeed.py --output ~/netspeed-reports workstation
  python3 netspeed.py view netspeed-20261219-120000.html
  python3 netspeed.py --mcast foundation5 --http 8080
  python3 netspeed.py http ~/netspeed-reports --port 8080 --bind 0.0.0.0
  python3 netspeed.py

Reports: each run writes netspeed-YYYYMMDD-HHMMSS.txt and a color-coded .html viewer.
--http serves the report directory after the run (same as python3 -m http.server).
config file (~/.config/network-tester/config or /etc/network-tester/config):
  [ssh]
  user = root
  key = ~/.ssh/lab_ed25519
  strict_host_keys = no

  [test]
  port = 18732
  size = 256M
  proto = both
  direction = both
  # output = ~/netspeed-reports

Flags override the config file. strict_host_keys defaults to no, so rebuilt
student VMs still connect: SSH does not read, write, or update host keys.
Set strict_host_keys = yes for normal known_hosts checking.
--strict-host-keys and --no-strict-host-keys override the file for one run.

The SSH key must log in without a password prompt. If the key has a
passphrase, load it into the agent first. With no key set, OpenSSH uses
its default keys and agent. In the interactive prompt, Tab completes the
key path and a leading ~ is expanded.

Each run writes a report file. The default name is netspeed-YYYYMMDD-HHMMSS.txt
in the current directory. --output sets the file, or a directory that
receives that timestamped name. The file lists what each NIC can do, the
speed the link negotiated, and whether the transfers match that link. The
screen prints the file path. The file does not.

expected speeds:
{table}

MB/s and GB/s are decimal: 1 MB/s = 1,000,000 bytes/s, and 1 Gbps of raw
bits is 125 MB/s. Wire capacity is the link rate divided by 8. "Should see"
is about 94.9% of the link rate, the TCP payload ceiling on a 1500-byte MTU.
A quiet LAN with a large file lands near that line. A virtual NIC, a slow
disk, or a busy CPU lands under the typical range. UDP is paced at about
90% of the slower link so fragment headers fit on the wire, and each
datagram grows up to 8192 bytes so one Python process can read the stream.
On a 1500-byte path those datagrams are fragmented. A few percent loss can
remain. Loss of most of the file means the receiver could not keep up.

Size suffixes are decimal bytes (256M = 256,000,000 bytes). Bandwidth
suffixes are decimal bits (1G = 1 Gbps). --time overrides --size.
Targets are Linux. The controller runs on Linux or macOS.

Multicast (udp_pushcourse blind spot) — two different spellings:

  --mcast   Option (leading dashes). Same as normal netspeed, plus one udpcast
            push to every host after each host's TCP/UDP tests finish.

    python3 netspeed.py --mcast foundation1 foundation2

  mcast     Subcommand (no dashes). Multicast only; skips per-host TCP/UDP. Extra
            flags: --mcast-port, --mcast-bitrate, --mcast-interface, etc.

    python3 netspeed.py mcast foundation1 foundation2 --size 64M

  Do not pass "mcast" as a hostname (netspeed.py foundation1 mcast is wrong).
  Run from foundation0 on br0 with udpcast installed. Portbase {MCAST_DEFAULT_PORT}
  by default (pushcourse uses 9000).
"""


class WideFormatter(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog: str) -> None:
        super().__init__(prog, max_help_position=42, width=100)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="netspeed.py",
        description="Measure link speed and real TCP and UDP file-transfer throughput.",
        epilog=help_epilog(),
        formatter_class=WideFormatter,
    )
    parser.add_argument("hosts", nargs="*", help="Target hosts or addresses")
    parser.add_argument("--user", help="SSH user (default: root, or the config file)")
    parser.add_argument("--key", help="SSH private key")
    parser.add_argument("--config", help="Config file path")
    parser.add_argument("--port", type=int, help=f"TCP and UDP port (default: {DEFAULT_PORT})")
    parser.add_argument(
        "--size",
        help="Transfer size in decimal bytes (default: 256M). Ignored when --time is set",
    )
    parser.add_argument("--time", type=float, help="Seconds to transfer. Overrides --size")
    parser.add_argument("--proto", choices=("tcp", "udp", "both"), help="Default: both")
    parser.add_argument(
        "--direction",
        choices=("push", "pull", "both"),
        help="push sends to the target, pull sends back. Default: both",
    )
    parser.add_argument(
        "--bandwidth",
        help="UDP send rate in bits/s, for example 1G. Default: detected link speed, else 1 Gbps",
    )
    parser.add_argument(
        "--strict-host-keys",
        action="store_const",
        const=True,
        dest="strict_host_keys",
        help="Use normal known_hosts checking for this run",
    )
    parser.add_argument(
        "--no-strict-host-keys",
        action="store_const",
        const=False,
        dest="strict_host_keys",
        help="Do not pin host keys for this run",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        help=f"Seconds to wait for SSH and the listener (default: {CONNECT_TIMEOUT})",
    )
    parser.add_argument(
        "--output",
        help="Report file, or a directory for netspeed-YYYYMMDD-HHMMSS.txt",
    )
    parser.add_argument(
        "--http",
        nargs="?",
        const=8080,
        type=int,
        metavar="PORT",
        help="after the run, serve the report directory over HTTP (default port 8080)",
    )
    parser.add_argument(
        "--http-bind",
        default="0.0.0.0",
        help="listen address for --http (default 0.0.0.0)",
    )
    parser.add_argument(
        "--mcast",
        action="store_true",
        help="after TCP/UDP on each host, run udpcast once to all hosts (not the same "
        "as the mcast subcommand — see --help epilog)",
    )
    parser.set_defaults(strict_host_keys=None)
    return parser


def build_mcast_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="netspeed.py mcast",
        description="Multicast imaging test via udpcast (udp_pushcourse traffic shape).",
        epilog=(
            "This subcommand is spelled 'mcast' with no leading dashes. To run unicast "
            "tests and then multicast, use the main command instead:\n"
            "  python3 netspeed.py --mcast HOST ...\n\n"
            "Defaults mirror udp_pushcourse except port base "
            f"{MCAST_DEFAULT_PORT} (pushcourse uses 9000). Run on foundation0 with "
            "udpcast installed. Requires udp-sender locally and udp-receiver on targets."
        ),
        formatter_class=WideFormatter,
    )
    parser.add_argument("hosts", nargs="+", help="All receiver hosts (tested together)")
    parser.add_argument("--user", help="SSH user (default: root, or the config file)")
    parser.add_argument("--key", help="SSH private key")
    parser.add_argument("--config", help="Config file path")
    parser.add_argument(
        "--size",
        help=f"Transfer size in decimal bytes (default: {format_bytes(DEFAULT_SIZE).replace(' ', '')})",
    )
    parser.add_argument("--mcast-addr", default=MCAST_DEFAULT_ADDR, help="Multicast rendezvous group")
    parser.add_argument(
        "--mcast-port",
        type=int,
        default=MCAST_DEFAULT_PORT,
        help="udpcast --portbase (default avoids pushcourse port 9000)",
    )
    parser.add_argument(
        "--mcast-interface",
        default=MCAST_DEFAULT_INTERFACE,
        help="Sender --interface (classroom bridge, usually br0)",
    )
    parser.add_argument(
        "--mcast-bitrate",
        default=MCAST_DEFAULT_BITRATE,
        help="udp-sender --max-bitrate (default 800m, same as udp_pushcourse)",
    )
    parser.add_argument(
        "--mcast-blocksize",
        type=int,
        default=MCAST_DEFAULT_BLOCKSIZE,
        help="udp-sender -b / blocksize (default 1456)",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        help=f"SSH timeout in seconds (default: {CONNECT_TIMEOUT})",
    )
    parser.add_argument(
        "--output",
        help="Report file, or a directory for netspeed-YYYYMMDD-HHMMSS.txt",
    )
    parser.add_argument(
        "--http",
        nargs="?",
        const=8080,
        type=int,
        metavar="PORT",
        help="after the run, serve the report directory over HTTP (default port 8080)",
    )
    parser.add_argument(
        "--http-bind",
        default="0.0.0.0",
        help="listen address for --http (default 0.0.0.0)",
    )
    parser.add_argument(
        "--strict-host-keys",
        action="store_const",
        const=True,
        dest="strict_host_keys",
        help="Use normal known_hosts checking for this run",
    )
    parser.add_argument(
        "--no-strict-host-keys",
        action="store_const",
        const=False,
        dest="strict_host_keys",
        help="Do not pin host keys for this run",
    )
    parser.set_defaults(strict_host_keys=None)
    return parser


def find_config(explicit: str | None, home: Path, etc_dir: Path) -> Path | None:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ValueError(f"config file not found: {path}")
        return path
    candidates = (
        Path(home) / ".config" / "network-tester" / "config",
        Path(etc_dir) / "network-tester" / "config",
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def parse_config(path: Path, home: Path) -> dict:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding="utf-8")
    data: dict = {}
    if parser.has_option("ssh", "user"):
        data["user"] = parser.get("ssh", "user").strip()
    if parser.has_option("ssh", "key"):
        key = parser.get("ssh", "key").strip()
        data["key"] = expand_key(key, home) if key else None
    if parser.has_option("ssh", "strict_host_keys"):
        data["strict_host_keys"] = parse_bool(
            parser.get("ssh", "strict_host_keys"),
            "strict_host_keys",
        )
    if parser.has_option("test", "port"):
        try:
            data["port"] = int(parser.get("test", "port").strip())
        except ValueError as exc:
            raise ValueError(f"invalid port in {path}") from exc
    if parser.has_option("test", "size"):
        data["size"] = parse_size(parser.get("test", "size"))
    if parser.has_option("test", "proto"):
        data["proto"] = check_choice(parser.get("test", "proto"), ("tcp", "udp", "both"), "proto")
    if parser.has_option("test", "direction"):
        data["direction"] = check_choice(
            parser.get("test", "direction"),
            ("push", "pull", "both"),
            "direction",
        )
    if parser.has_option("test", "bandwidth"):
        data["bandwidth"] = parse_bandwidth(parser.get("test", "bandwidth"))
    if parser.has_option("test", "output"):
        output = parser.get("test", "output").strip()
        data["output"] = str(Path(output).expanduser()) if output else None
    return data


def _pick(cli_value, config: dict, key: str, default):
    if cli_value is not None:
        return cli_value
    if key in config:
        return config[key]
    return default


def load_settings(argv: list[str], home: Path | None = None, etc_dir: Path | None = None) -> Settings:
    args = build_parser().parse_args(argv)
    home_path = Path(home) if home is not None else Path.home()
    etc_path = Path(etc_dir) if etc_dir is not None else Path("/etc")
    try:
        config_path = find_config(args.config, home_path, etc_path)
        config = parse_config(config_path, home_path) if config_path else {}
        if args.time is not None and args.time < 0:
            raise ValueError("--time must be >= 0")
        key = _pick(expand_key(args.key, home_path) if args.key else None, config, "key", None)
        settings = Settings(
            user=_pick(args.user, config, "user", "root"),
            key=key or None,
            strict_host_keys=bool(_pick(args.strict_host_keys, config, "strict_host_keys", False)),
            port=int(_pick(args.port, config, "port", DEFAULT_PORT)),
            size=int(_pick(parse_size(args.size) if args.size else None, config, "size", DEFAULT_SIZE)),
            seconds=float(args.time if args.time is not None else 0),
            proto=_pick(args.proto, config, "proto", "both"),
            direction=_pick(args.direction, config, "direction", "both"),
            bandwidth=_pick(
                parse_bandwidth(args.bandwidth) if args.bandwidth else None,
                config,
                "bandwidth",
                None,
            ),
            hosts=list(args.hosts),
            connect_timeout=float(
                args.connect_timeout if args.connect_timeout is not None else CONNECT_TIMEOUT
            ),
            config_path=str(config_path) if config_path else None,
            output=_pick(
                str(Path(args.output).expanduser()) if args.output else None,
                config,
                "output",
                None,
            ),
            mcast=bool(getattr(args, "mcast", False)),
            http_port=args.http,
            http_bind=str(getattr(args, "http_bind", "0.0.0.0") or "0.0.0.0"),
        )
    except ValueError as exc:
        die(str(exc))
    if settings.port < 1 or settings.port > 65535:
        die(f"invalid port: {settings.port}")
    if settings.connect_timeout <= 0:
        die("--connect-timeout must be > 0")
    if settings.http_port is not None and not (1 <= settings.http_port <= 65535):
        die(f"invalid --http port: {settings.http_port}")
    return settings


def load_mcast_settings(argv: list[str], home: Path | None = None, etc_dir: Path | None = None):
    args = build_mcast_parser().parse_args(argv)
    home_path = Path(home) if home is not None else Path.home()
    etc_path = Path(etc_dir) if etc_dir is not None else Path("/etc")
    try:
        config_path = find_config(args.config, home_path, etc_path)
        config = parse_config(config_path, home_path) if config_path else {}
        key = _pick(expand_key(args.key, home_path) if args.key else None, config, "key", None)
        size_default = config.get("size", DEFAULT_SIZE)
        size = int(_pick(parse_size(args.size) if args.size else None, config, "size", size_default))
        settings = Settings(
            user=_pick(args.user, config, "user", "root"),
            key=key or None,
            strict_host_keys=bool(_pick(args.strict_host_keys, config, "strict_host_keys", False)),
            size=size,
            hosts=list(args.hosts),
            connect_timeout=float(
                args.connect_timeout if args.connect_timeout is not None else CONNECT_TIMEOUT
            ),
            config_path=str(config_path) if config_path else None,
            output=_pick(
                str(Path(args.output).expanduser()) if args.output else None,
                config,
                "output",
                None,
            ),
            http_port=args.http,
            http_bind=str(getattr(args, "http_bind", "0.0.0.0") or "0.0.0.0"),
        )
        mcast = McastSettings(
            addr=args.mcast_addr.strip(),
            port=int(args.mcast_port),
            interface=args.mcast_interface.strip(),
            max_bitrate=args.mcast_bitrate.strip(),
            blocksize=int(args.mcast_blocksize),
        )
    except ValueError as exc:
        die(str(exc))
    if mcast.port < 1 or mcast.port > 65530:
        die(f"invalid --mcast-port: {mcast.port}")
    if settings.connect_timeout <= 0:
        die("--connect-timeout must be > 0")
    if settings.http_port is not None and not (1 <= settings.http_port <= 65535):
        die(f"invalid --http port: {settings.http_port}")
    return settings, mcast


def ensure_key(settings: Settings) -> None:
    if not settings.key:
        return
    settings.key = str(Path(settings.key).expanduser())
    if not Path(settings.key).is_file():
        die(f"SSH key not found: {settings.key}")


def reject_mcast_as_hostname(settings: Settings) -> None:
    """Catch 'netspeed.py foundation1 mcast' and similar mistakes."""
    for host in settings.hosts or []:
        if str(host).strip().lower() == "mcast":
            die(
                "'mcast' is the multicast subcommand, not a hostname.\n"
                "  Multicast only:          netspeed.py mcast HOST [HOST ...]\n"
                "  Unicast, then multicast:   netspeed.py --mcast HOST [HOST ...]"
            )


def path_matches(text: str) -> list[str]:
    """File-path completions for the interactive key prompt.

    A typed ``~`` is kept in the result so the line still reads like a shell path.
    """
    typed = text or ""
    expanded = os.path.expanduser(typed) if typed else ""
    pattern = (glob.escape(expanded) if expanded else "") + "*"
    home = os.path.expanduser("~")
    matches: list[str] = []
    for match in glob.glob(pattern):
        display = match
        if typed.startswith("~") and (match == home or match.startswith(home + os.sep)):
            display = "~" + match[len(home) :]
        if os.path.isdir(match) and not display.endswith(os.sep):
            display += "/"
        matches.append(display)
    return sorted(set(matches))


_complete_cache: dict = {"text": None, "matches": []}


def complete_path(text: str, state: int) -> str | None:
    if state == 0 or _complete_cache["text"] != text:
        _complete_cache["text"] = text
        _complete_cache["matches"] = path_matches(text)
    matches = _complete_cache["matches"]
    if state < len(matches):
        return matches[state]
    return None


def enable_path_completion():
    try:
        import readline
    except ImportError:
        return None
    try:
        previous = (readline.get_completer(), readline.get_completer_delims())
        readline.set_completer(complete_path)
        readline.set_completer_delims("\n")
        backend = getattr(readline, "backend", "")
        if backend == "libedit" or "libedit" in (readline.__doc__ or ""):
            readline.parse_and_bind("bind ^I rl_complete")
        else:
            readline.parse_and_bind("tab: complete")
    except (OSError, AttributeError):
        return None
    return previous


def restore_completion(previous) -> None:
    if previous is None:
        return
    import readline

    completer, delims = previous
    readline.set_completer(completer)
    readline.set_completer_delims(delims)


def prompt_line(input_func, label: str, default: str) -> str:
    suffix = f" [{default}]" if default != "" else ""
    try:
        raw = input_func(f"{label}{suffix}: ")
    except EOFError:
        die("input closed")
    if raw is None:
        return default
    text = str(raw).strip()
    return default if text == "" else text


def prompt_key(default: str = "", input_func=input) -> str | None:
    use_completion = input_func is input
    previous = enable_path_completion() if use_completion else None
    try:
        raw = prompt_line(
            input_func,
            "SSH key path (Tab completes, empty for default keys)",
            default,
        )
    finally:
        if use_completion:
            restore_completion(previous)
    if not raw:
        return None
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        raw = raw[1:-1].strip()
    if not raw:
        return None
    return str(Path(raw).expanduser())


def fill_interactive(settings: Settings, input_func) -> Settings:
    hosts = prompt_line(input_func, "Hosts", "")
    settings.hosts = split_hosts(hosts)
    if not settings.hosts:
        die("at least one host is required")
    settings.user = prompt_line(input_func, "SSH user", settings.user)
    settings.key = prompt_key(settings.key or "", input_func)
    while True:
        strict_default = "yes" if settings.strict_host_keys else "no"
        raw = prompt_line(input_func, "Strict host keys (yes/no)", strict_default)
        try:
            settings.strict_host_keys = parse_bool(raw, "strict_host_keys")
            break
        except ValueError as exc:
            print(exc, file=sys.stderr)
    while True:
        raw = prompt_line(input_func, "Protocol (tcp, udp, or both)", settings.proto)
        try:
            settings.proto = check_choice(raw, ("tcp", "udp", "both"), "proto")
            break
        except ValueError as exc:
            print(exc, file=sys.stderr)
    while True:
        raw = prompt_line(input_func, "Direction (push, pull, or both)", settings.direction)
        try:
            settings.direction = check_choice(raw, ("push", "pull", "both"), "direction")
            break
        except ValueError as exc:
            print(exc, file=sys.stderr)
    while True:
        raw = prompt_line(input_func, "Size (for example 256M)", format_bytes(settings.size).replace(" ", ""))
        try:
            settings.size = parse_size(raw)
            break
        except ValueError as exc:
            print(exc, file=sys.stderr)
    return settings


def ssh_options(settings: Settings) -> list[str]:
    options = [
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
    ]
    if settings.strict_host_keys:
        options += ["-o", "StrictHostKeyChecking=yes"]
    else:
        options += [
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "UpdateHostKeys=no",
            "-o",
            "LogLevel=ERROR",
        ]
    if settings.key:
        options += ["-o", "IdentitiesOnly=yes", "-i", settings.key]
    return options


def ssh_command(settings: Settings, host: str, remote_command: str) -> list[str]:
    return ["ssh", *ssh_options(settings), "-l", settings.user, host, remote_command]


def scp_target(settings: Settings, host: str, path: str) -> str:
    host_part = f"[{host}]" if ":" in host else host
    return f"{settings.user}@{host_part}:{path}"


def _check_token(token: str) -> str:
    if not re.fullmatch(r"[0-9a-f]+", token or ""):
        raise TransferError("invalid token")
    return token


def remote_paths(token: str) -> tuple[str, str, str]:
    safe = _check_token(token)
    return (
        f"/tmp/netspeed-{safe}.py",
        f"/tmp/netspeed-{safe}.log",
        f"/tmp/netspeed-{safe}.pid",
    )


def remote_start_command(token: str, port: int) -> str:
    script, log, pidfile = remote_paths(token)
    return (
        "if command -v python3 >/dev/null 2>&1; then PY=python3; else PY=python; fi; "
        f"nohup \"$PY\" {shlex.quote(script)} serve --port {int(port)} "
        f"--token {shlex.quote(token)} </dev/null >{shlex.quote(log)} 2>&1 & "
        f"echo $! > {shlex.quote(pidfile)}"
    )


def remote_cleanup_command(token: str) -> str:
    script, log, pidfile = remote_paths(token)
    quoted_pid = shlex.quote(pidfile)
    return (
        f"if [ -f {quoted_pid} ]; then "
        f"nspid=$(cat {quoted_pid}); kill \"$nspid\" 2>/dev/null || true; "
        "sleep 0.3; kill -9 \"$nspid\" 2>/dev/null || true; "
        f"fi; rm -f {shlex.quote(script)} {shlex.quote(log)} {quoted_pid}"
    )


def run_command(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def ssh_exec(settings: Settings, host: str, command: str, timeout: float) -> subprocess.CompletedProcess[str]:
    return run_command(ssh_command(settings, host, command), timeout)


def copy_script(settings: Settings, host: str, token: str) -> None:
    script, _log, _pid = remote_paths(token)
    source = Path(__file__).resolve()
    command = ["scp", "-q", *ssh_options(settings), str(source), scp_target(settings, host, script)]
    proc = run_command(command, timeout=60)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise TransferError(detail or "scp failed")


def start_remote(settings: Settings, host: str, token: str) -> None:
    proc = ssh_exec(settings, host, remote_start_command(token, settings.port), timeout=30)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise TransferError(detail or "failed to start the remote listener")


def cleanup_remote(settings: Settings, host: str, token: str) -> None:
    try:
        ssh_exec(settings, host, remote_cleanup_command(token), timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return


def remote_log(settings: Settings, host: str, token: str) -> str:
    _script, log, _pid = remote_paths(token)
    try:
        proc = ssh_exec(settings, host, f"tail -n 40 {shlex.quote(log)}", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (proc.stdout or "").strip()


def token_ok(got: object, expected: str) -> bool:
    if not isinstance(got, str):
        return False
    got_b = got.encode()
    exp_b = expected.encode()
    if len(got_b) != len(exp_b):
        return False
    return hmac.compare_digest(got_b, exp_b)


class Wire:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = b""

    def send_json(self, obj: dict) -> None:
        self.sock.sendall(json.dumps(obj).encode() + b"\n")

    def read_json(self) -> dict:
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("connection closed")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        try:
            value = json.loads(line.decode())
        except json.JSONDecodeError as exc:
            raise ConnectionError("invalid control message") from exc
        if not isinstance(value, dict):
            raise ConnectionError("invalid control message")
        return value

    def send_frame(self, payload: bytes) -> None:
        self.sock.sendall(len(payload).to_bytes(4, "big") + payload)

    def end_frames(self) -> None:
        self.sock.sendall((0).to_bytes(4, "big"))

    def read_exact(self, nbytes: int) -> bytes:
        while len(self.buf) < nbytes:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("connection closed")
            self.buf += chunk
        data = self.buf[:nbytes]
        self.buf = self.buf[nbytes:]
        return data

    def read_frame(self) -> bytes:
        length = int.from_bytes(self.read_exact(4), "big")
        if length == 0:
            return b""
        if length > 1_048_576:
            raise ConnectionError("frame too large")
        return self.read_exact(length)


def send_tcp_stream(wire: Wire, nbytes: int, seconds: float) -> tuple[int, float]:
    block = b"\0" * TCP_CHUNK
    sent = 0
    start = time.perf_counter()
    while True:
        if seconds and time.perf_counter() - start >= seconds:
            break
        if nbytes and sent >= nbytes:
            break
        if not seconds and not nbytes:
            break
        count = TCP_CHUNK
        if nbytes:
            count = min(count, nbytes - sent)
        wire.send_frame(block[:count])
        sent += count
    wire.end_frames()
    return sent, time.perf_counter() - start


def recv_tcp_file(wire: Wire, path: str) -> tuple[int, float]:
    first = None
    last = None
    total = 0
    with open(path, "wb") as handle:
        while True:
            frame = wire.read_frame()
            if frame == b"":
                break
            now = time.perf_counter()
            if first is None:
                first = now
            handle.write(frame)
            total += len(frame)
            last = time.perf_counter()
    elapsed = 0.0 if first is None or last is None else last - first
    return total, elapsed


def build_udp(seq: int, offset: int, payload: bytes) -> bytes:
    return UDP_HDR.pack(UDP_MAGIC, 1, 0, seq & 0xFFFFFFFF, offset, len(payload)) + payload


def parse_udp(data: bytes):
    if len(data) < UDP_HDR.size:
        return None
    magic, version, _flags, seq, offset, length = UDP_HDR.unpack_from(data)
    if magic != UDP_MAGIC or version != 1:
        return None
    payload = data[UDP_HDR.size : UDP_HDR.size + length]
    if len(payload) != length:
        return None
    return seq, offset, payload


def udp_pace_bps(bandwidth: int) -> int:
    """Payload bits per second to send.

    Ninety percent of the link leaves room for fragment headers. The result
    is also capped near 2.2 Gbps, which is about as fast as one Python
    process can read 8192-byte datagrams without dropping most of them.
    """
    if bandwidth <= 0:
        bandwidth = DEFAULT_BANDWIDTH
    paced = int(bandwidth * UDP_PACE_FRACTION)
    ceiling = UDP_MAX_PPS * UDP_MAX_DATAGRAM * 8
    if paced < 1:
        return ceiling
    return min(paced, ceiling)


def udp_datagram_size(bandwidth: int) -> int:
    """File bytes per datagram. Grows with the pace, up to one Python-sized packet."""
    paced = udp_pace_bps(bandwidth)
    size = paced // (8 * UDP_TARGET_PPS)
    if size < UDP_MIN_DATAGRAM:
        return UDP_MIN_DATAGRAM
    if size > UDP_MAX_DATAGRAM:
        return UDP_MAX_DATAGRAM
    return int(size)


def _pace_until(next_time: float) -> float:
    """Wait until next_time. A late schedule is dropped instead of sent as a burst."""
    now = time.perf_counter()
    if next_time > now:
        delay = next_time - now
        if delay > 0.002:
            time.sleep(delay - 0.001)
        while time.perf_counter() < next_time:
            pass
        return next_time
    if now - next_time > 0.005:
        return now
    return next_time


def send_udp_stream(sock: socket.socket, addr: tuple[str, int], nbytes: int, seconds: float, bandwidth: int):
    pace = udp_pace_bps(bandwidth) if bandwidth > 0 else 0
    chunk = udp_datagram_size(bandwidth if bandwidth > 0 else DEFAULT_BANDWIDTH)
    packet = bytearray(UDP_HDR.size + chunk)
    sent = 0
    packets = 0
    start = time.perf_counter()
    next_time = start
    pack = UDP_HDR.pack_into
    sendto = sock.sendto
    gc_was_on = gc.isenabled()
    gc.disable()
    try:
        while True:
            now = time.perf_counter()
            if seconds and now - start >= seconds:
                break
            if nbytes and sent >= nbytes:
                break
            if not seconds and not nbytes:
                break
            count = chunk
            if nbytes:
                count = min(count, nbytes - sent)
            pack(packet, 0, UDP_MAGIC, 1, 0, packets & 0xFFFFFFFF, sent, count)
            if count == chunk:
                sendto(packet, addr)
            else:
                sendto(packet[: UDP_HDR.size + count], addr)
            sent += count
            packets += 1
            if pace > 0:
                next_time += (count * 8) / pace
                next_time = _pace_until(next_time)
    finally:
        if gc_was_on:
            gc.enable()
    return sent, packets, time.perf_counter() - start


def udp_collect(
    sock: socket.socket,
    stop: threading.Event,
    stats: dict,
    path: str,
    expected: int = 0,
) -> None:
    """Read datagrams into a file image.

    The copy is a memmove into a preallocated buffer. A per-packet Python
    bytes object and a file write at 1400 bytes were too slow to sink a
    multi-gigabit stream, so the kernel dropped the rest.
    """
    chunk = 8 * 1024 * 1024
    parts: list[bytearray] = [bytearray(expected)] if expected > 0 else []
    pins: list[ctypes.Array] = []
    addrs: list[int] = []

    def pin_new(part: bytearray) -> None:
        pin = ctypes.c_char.from_buffer(part)
        pins.append(pin)
        addrs.append(ctypes.addressof(pin))

    for part in parts:
        pin_new(part)
    bitmap = bytearray((max(expected, 1) // UDP_MIN_DATAGRAM) + 8)
    buf = bytearray(65535)
    src = ctypes.addressof(ctypes.c_char.from_buffer(buf))
    hdr = UDP_HDR.size
    unpack = UDP_HDR.unpack_from
    recv = sock.recvfrom_into
    memmove = ctypes.memmove
    first = None
    last = None
    total = 0
    packets = 0
    max_end = 0
    sock.settimeout(0.2)

    def take(n: int) -> None:
        nonlocal first, last, total, packets, max_end
        if n < hdr:
            return
        magic, version, _flags, seq, offset, length = unpack(buf)
        if (
            magic != UDP_MAGIC
            or version != 1
            or length <= 0
            or offset < 0
            or hdr + length > n
        ):
            return
        end = offset + length
        if expected and end > expected:
            return
        index = seq >> 3
        if index >= len(bitmap):
            bitmap.extend(b"\0" * (index + 1 - len(bitmap)))
        mask = 1 << (seq & 7)
        if bitmap[index] & mask:
            return
        bitmap[index] |= mask
        if not expected:
            while len(parts) * chunk < end:
                part = bytearray(chunk)
                parts.append(part)
                pin_new(part)
            copied = 0
            while copied < length:
                pos = offset + copied
                which = pos // chunk
                inner = pos % chunk
                take_n = min(length - copied, chunk - inner)
                memmove(addrs[which] + inner, src + hdr + copied, take_n)
                copied += take_n
        else:
            memmove(addrs[0] + offset, src + hdr, length)
        now = time.perf_counter()
        if first is None:
            first = now
        last = now
        total += length
        packets += 1
        if end > max_end:
            max_end = end

    gc_was_on = gc.isenabled()
    gc.disable()
    try:
        while not stop.is_set():
            try:
                rec = recv(buf)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            take(rec[0])
        deadline = time.perf_counter() + UDP_GRACE
        while time.perf_counter() < deadline:
            try:
                rec = recv(buf)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            take(rec[0])
    finally:
        if gc_was_on:
            gc.enable()
    with open(path, "wb") as handle:
        if expected > 0 and parts:
            handle.write(parts[0])
        else:
            remaining = max_end
            for part in parts:
                if remaining <= 0:
                    break
                handle.write(part if remaining >= len(part) else part[:remaining])
                remaining -= len(part)
    stats["bytes"] = total
    stats["packets"] = packets
    stats["seconds"] = 0.0 if first is None or last is None else last - first


def _temp_path() -> str:
    handle = tempfile.NamedTemporaryFile(prefix="netspeed-", dir=tempfile.gettempdir(), delete=False)
    try:
        return handle.name
    finally:
        handle.close()


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        return


def parse_ssh_server_ip(connection: str | None) -> str | None:
    parts = (connection or "").split()
    if len(parts) >= 3 and parts[2]:
        return parts[2]
    return None


def parse_iface_for_ip(text: str, ip: str) -> str | None:
    needle = f"inet {ip}/"
    for line in text.splitlines():
        if needle not in line:
            continue
        match = re.match(r"^\s*\d+:\s+(\S+)", line)
        if match:
            return match.group(1)
    return None


def firewall_zone_for_ssh() -> str | None:
    """Zone of the interface that accepted this SSH session.

    firewall-cmd --add-port with no zone updates the default zone. On a
    foundation host that default is often trusted, while the NIC facing the
    laptop is in the external zone, so the test port stays closed.
    """
    server_ip = parse_ssh_server_ip(os.environ.get("SSH_CONNECTION"))
    if not server_ip or shutil.which("firewall-cmd") is None or shutil.which("ip") is None:
        return None
    iface = parse_iface_for_ip(_run_text(["ip", "-o", "-4", "addr", "show"]), server_ip)
    if not iface:
        return None
    proc = subprocess.run(
        ["firewall-cmd", f"--get-zone-of-interface={iface}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    zone = (proc.stdout or "").strip()
    return zone or None


def firewall_port_args(port: int, proto: str, zone: str | None, remove: bool = False) -> list[str]:
    action = "--remove-port" if remove else "--add-port"
    command = ["firewall-cmd"]
    if zone:
        command.extend(["--zone", zone])
    command.extend([action, f"{port}/{proto}"])
    return command


def firewall_add(port: int, zone: str | None = None) -> list[str]:
    if shutil.which("firewall-cmd") is None:
        return []
    state = subprocess.run(["firewall-cmd", "--state"], capture_output=True, text=True, check=False)
    if state.returncode != 0:
        detail = (state.stderr or state.stdout or "").strip()
        if detail and "not running" not in detail.lower():
            print(f"firewall-cmd --state: {detail}", file=sys.stderr)
        return []
    opened = []
    for proto in ("tcp", "udp"):
        proc = subprocess.run(
            firewall_port_args(port, proto, zone),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            opened.append(proto)
            continue
        detail = (proc.stderr or proc.stdout or "").strip()
        where = f" zone {zone}" if zone else ""
        print(f"firewall-cmd --add-port {port}/{proto}{where} failed: {detail}", file=sys.stderr)
    if opened:
        where = zone or "default"
        print(
            f"firewalld: opened {port}/tcp and {port}/udp on zone {where}",
            file=sys.stderr,
        )
    return opened


def firewall_remove(port: int, opened: list[str], zone: str | None = None) -> None:
    for proto in opened:
        subprocess.run(
            firewall_port_args(port, proto, zone, remove=True),
            capture_output=True,
            text=True,
            check=False,
        )


_UDP_SYSCTL = (
    ("/proc/sys/net/core/rmem_max", 16 * 1024 * 1024),
    ("/proc/sys/net/core/wmem_max", 16 * 1024 * 1024),
    ("/proc/sys/net/ipv4/ipfrag_high_thresh", 16 * 1024 * 1024),
)


def raise_udp_limits() -> list[tuple[str, str]]:
    """Raise Linux UDP buffers for this process, and return the old values."""
    saved: list[tuple[str, str]] = []
    for path, minimum in _UDP_SYSCTL:
        try:
            with open(path) as handle:
                current = handle.read().strip()
            if int(current) >= minimum:
                continue
            with open(path, "w") as handle:
                handle.write(str(minimum))
            saved.append((path, current))
        except (OSError, ValueError):
            continue
    return saved


def restore_udp_limits(saved: list[tuple[str, str]]) -> None:
    for path, current in saved:
        try:
            with open(path, "w") as handle:
                handle.write(current)
        except OSError:
            continue


def _tune_udp(sock: socket.socket) -> None:
    for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, option, 7 * 1024 * 1024)
        except OSError:
            continue


class Session:
    def __init__(self, sock: socket.socket, host: str, port: int) -> None:
        self.sock = sock
        self.wire = Wire(sock)
        self.host = host
        self.port = port

    @classmethod
    def connect(cls, host: str, port: int, timeout: float) -> "Session":
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(timeout)
            sock.connect((host, port))
            sock.settimeout(TRANSFER_TIMEOUT)
        except Exception:
            sock.close()
            raise
        return cls(sock, host, port)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            return

    def hello(self, token: str) -> dict:
        self.wire.send_json({"cmd": "hello", "token": token})
        reply = self.wire.read_json()
        if not reply.get("ok"):
            raise TransferError(str(reply.get("error") or "remote rejected the token"))
        link = reply.get("link") or {}
        if not isinstance(link, dict):
            return {}
        return link

    def bye(self) -> None:
        self.wire.send_json({"cmd": "bye"})
        self.wire.read_json()

    def transfer(self, proto: str, direction: str, nbytes: int, seconds: float, bandwidth: int) -> dict:
        if nbytes <= 0 and seconds <= 0:
            raise TransferError("set a size or a time")
        if proto == "tcp" and direction == "push":
            return self._tcp_push(nbytes, seconds)
        if proto == "tcp" and direction == "pull":
            return self._tcp_pull(nbytes, seconds)
        if proto == "udp" and direction == "push":
            return self._udp_push(nbytes, seconds, bandwidth)
        if proto == "udp" and direction == "pull":
            return self._udp_pull(nbytes, seconds, bandwidth)
        raise TransferError(f"unsupported test {proto} {direction}")

    def _tcp_push(self, nbytes: int, seconds: float) -> dict:
        self.wire.send_json(
            {"cmd": "start", "proto": "tcp", "direction": "push", "bytes": nbytes, "seconds": seconds}
        )
        self._require_ok(self.wire.read_json())
        send_tcp_stream(self.wire, nbytes, seconds)
        result = self._require_ok(self.wire.read_json())
        received = int(result.get("bytes") or 0)
        elapsed = float(result.get("seconds") or 0)
        return self._result("tcp", "push", received, elapsed, received, elapsed, 0, False)

    def _tcp_pull(self, nbytes: int, seconds: float) -> dict:
        self.wire.send_json(
            {"cmd": "start", "proto": "tcp", "direction": "pull", "bytes": nbytes, "seconds": seconds}
        )
        self._require_ok(self.wire.read_json())
        path = _temp_path()
        try:
            received, elapsed = recv_tcp_file(self.wire, path)
        finally:
            _unlink(path)
        self._require_ok(self.wire.read_json())
        return self._result("tcp", "pull", received, elapsed, received, elapsed, 0, False)

    def _udp_push(self, nbytes: int, seconds: float, bandwidth: int) -> dict:
        self.wire.send_json(
            {
                "cmd": "start",
                "proto": "udp",
                "direction": "push",
                "bytes": nbytes,
                "seconds": seconds,
                "bandwidth": bandwidth,
            }
        )
        self._require_ok(self.wire.read_json())
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            _tune_udp(sock)
            sent, packets, elapsed = send_udp_stream(
                sock, (self.host, self.port), nbytes, seconds, bandwidth
            )
        finally:
            sock.close()
        time.sleep(UDP_GRACE)
        self.wire.send_json(
            {"cmd": "udp-done", "sent_bytes": sent, "sent_packets": packets, "sent_seconds": elapsed}
        )
        result = self._require_ok(self.wire.read_json())
        received = int(result.get("bytes") or 0)
        recv_packets = int(result.get("packets") or 0)
        return self._result(
            "udp",
            "push",
            received,
            float(result.get("seconds") or 0),
            sent,
            elapsed,
            loss_pct(packets, recv_packets),
            received < sent,
        )

    def _udp_pull(self, nbytes: int, seconds: float, bandwidth: int) -> dict:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        path = _temp_path()
        stop = threading.Event()
        stats = {"bytes": 0, "packets": 0, "seconds": 0.0}
        thread: threading.Thread | None = None
        try:
            sock.bind(("0.0.0.0", 0))
            _tune_udp(sock)
            udp_port = sock.getsockname()[1]
            thread = threading.Thread(
                target=udp_collect, args=(sock, stop, stats, path, nbytes), daemon=True
            )
            thread.start()
            self.wire.send_json(
                {
                    "cmd": "start",
                    "proto": "udp",
                    "direction": "pull",
                    "bytes": nbytes,
                    "seconds": seconds,
                    "bandwidth": bandwidth,
                    "udp_port": udp_port,
                }
            )
            self._require_ok(self.wire.read_json())
            result = self._require_ok(self.wire.read_json())
            time.sleep(UDP_GRACE)
        finally:
            stop.set()
            if thread is not None:
                thread.join(timeout=5)
            sock.close()
            _unlink(path)
        sent = int(result.get("sent_bytes") or 0)
        sent_packets = int(result.get("sent_packets") or 0)
        received = int(stats["bytes"])
        return self._result(
            "udp",
            "pull",
            received,
            float(stats["seconds"]),
            sent,
            float(result.get("sent_seconds") or 0),
            loss_pct(sent_packets, int(stats["packets"])),
            received < sent,
        )

    def _require_ok(self, message: dict) -> dict:
        if not message.get("ok"):
            raise TransferError(str(message.get("error") or "remote rejected the test"))
        return message

    def _result(
        self,
        proto: str,
        direction: str,
        received: int,
        seconds: float,
        sent: int,
        sent_seconds: float,
        loss: float,
        incomplete: bool,
    ) -> dict:
        return {
            "ok": True,
            "proto": proto,
            "direction": direction,
            "bytes": received,
            "seconds": seconds,
            "sent_bytes": sent,
            "sent_seconds": sent_seconds,
            "loss_pct": loss,
            "incomplete": incomplete,
        }


def tcp_push_server(wire: Wire) -> None:
    path = _temp_path()
    wire.send_json({"ok": True})
    try:
        total, elapsed = recv_tcp_file(wire, path)
    finally:
        _unlink(path)
    wire.send_json({"ok": True, "bytes": total, "seconds": elapsed, "incomplete": False})


def tcp_pull_server(wire: Wire, nbytes: int, seconds: float) -> None:
    wire.send_json({"ok": True})
    sent, elapsed = send_tcp_stream(wire, nbytes, seconds)
    wire.send_json({"ok": True, "bytes": sent, "seconds": elapsed, "incomplete": False})


def udp_push_server(wire: Wire, udp: socket.socket, nbytes: int) -> None:
    path = _temp_path()
    stop = threading.Event()
    stats = {"bytes": 0, "packets": 0, "seconds": 0.0}
    thread = threading.Thread(
        target=udp_collect, args=(udp, stop, stats, path, nbytes), daemon=True
    )
    thread.start()
    wire.send_json({"ok": True})
    try:
        done = wire.read_json()
        if done.get("cmd") != "udp-done":
            raise TransferError("expected udp-done")
    finally:
        stop.set()
        thread.join(timeout=5)
        _unlink(path)
    sent = int(done.get("sent_bytes") or 0)
    wire.send_json(
        {
            "ok": True,
            "bytes": int(stats["bytes"]),
            "packets": int(stats["packets"]),
            "seconds": float(stats["seconds"]),
            "incomplete": int(stats["bytes"]) < sent,
        }
    )


def udp_pull_server(
    wire: Wire,
    udp: socket.socket,
    peer_ip: str,
    udp_port: int,
    nbytes: int,
    seconds: float,
    bandwidth: int,
) -> None:
    wire.send_json({"ok": True})
    sent, packets, elapsed = send_udp_stream(udp, (peer_ip, udp_port), nbytes, seconds, bandwidth)
    wire.send_json(
        {
            "ok": True,
            "sent_bytes": sent,
            "sent_packets": packets,
            "sent_seconds": elapsed,
        }
    )


def handle_session(wire: Wire, udp: socket.socket, token: str, peer_ip: str) -> None:
    hello = wire.read_json()
    if hello.get("cmd") != "hello" or not token_ok(hello.get("token"), token):
        wire.send_json({"ok": False, "error": "bad token"})
        return
    wire.send_json({"ok": True, "link": detect_link(peer_ip)})
    while True:
        message = wire.read_json()
        command = message.get("cmd")
        if command == "bye":
            wire.send_json({"ok": True})
            return
        if command != "start":
            wire.send_json({"ok": False, "error": "unknown command"})
            return
        proto = message.get("proto")
        direction = message.get("direction")
        nbytes = int(message.get("bytes") or 0)
        seconds = float(message.get("seconds") or 0)
        bandwidth = int(message.get("bandwidth") or 0)
        if proto == "tcp" and direction == "push":
            tcp_push_server(wire)
        elif proto == "tcp" and direction == "pull":
            tcp_pull_server(wire, nbytes, seconds)
        elif proto == "udp" and direction == "push":
            udp_push_server(wire, udp, nbytes)
        elif proto == "udp" and direction == "pull":
            udp_pull_server(
                wire,
                udp,
                peer_ip,
                int(message.get("udp_port") or 0),
                nbytes,
                seconds,
                bandwidth,
            )
        else:
            wire.send_json({"ok": False, "error": "unsupported test"})
            return


def serve(
    host: str = "0.0.0.0",
    port: int = DEFAULT_PORT,
    token: str = "",
    idle: float = 120,
    manage_firewall: bool = True,
    ready: threading.Event | None = None,
    holder: dict | None = None,
    install_signal: bool = False,
) -> None:
    if not token:
        die("serve requires a token")
    opened: list[str] = []
    zone: str | None = None
    tcp: socket.socket | None = None
    udp: socket.socket | None = None
    actual = port
    saved_limits: list[tuple[str, str]] = []
    try:
        saved_limits = raise_udp_limits()
        if manage_firewall:
            zone = firewall_zone_for_ssh()
            opened = firewall_add(port, zone)
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp.bind((host, port))
        tcp.listen(1)
        tcp.settimeout(max(idle, 0.1))
        actual = tcp.getsockname()[1]
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _tune_udp(udp)
        udp.bind((host, actual))
        if holder is not None:
            holder["port"] = actual
        active: dict[str, socket.socket | None] = {"conn": None}
        if install_signal:
            def on_term(_signum, _frame) -> None:
                for sock in (active.get("conn"), tcp, udp):
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass

            signal.signal(signal.SIGTERM, on_term)
        if ready is not None:
            ready.set()
        try:
            conn, addr = tcp.accept()
        except (socket.timeout, TimeoutError, OSError):
            return
        active["conn"] = conn
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(TRANSFER_TIMEOUT)
            handle_session(Wire(conn), udp, token, addr[0])
        finally:
            conn.close()
    finally:
        if ready is not None and not ready.is_set():
            ready.set()
        if tcp is not None:
            try:
                tcp.close()
            except OSError:
                pass
        if udp is not None:
            try:
                udp.close()
            except OSError:
                pass
        if opened:
            firewall_remove(port or actual, opened, zone)
        if saved_limits:
            restore_udp_limits(saved_limits)


def wait_session(host: str, port: int, token: str, timeout: float) -> tuple[Session, dict]:
    deadline = time.perf_counter() + timeout
    last = "connection refused"
    while time.perf_counter() < deadline:
        remaining = max(0.2, deadline - time.perf_counter())
        try:
            session = Session.connect(host, port, timeout=min(5, remaining))
        except OSError as exc:
            last = str(exc)
            time.sleep(0.2)
            continue
        try:
            link = session.hello(token)
            return session, link
        except Exception as exc:
            last = str(exc)
            session.close()
            time.sleep(0.2)
    raise TransferError(f"server did not accept a connection: {last}")


def display_name(host: str) -> str:
    try:
        ip = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except socket.gaierror:
        return host
    if ip == host:
        return host
    return f"{host} ({ip})"


def _indent(text: str) -> str:
    return "\n".join(f"    {line}" for line in text.splitlines())


def expand_mode(value: str, choices: tuple[str, ...]) -> list[str]:
    if value == "both":
        return list(choices)
    return [value]


def device_speed_lines(info: dict) -> list[str]:
    """NIC capability, negotiated link, and the far end when ethtool reports it."""
    lines = []
    iface = info.get("iface")
    nic = info.get("nic_mbps")
    link = info.get("mbps")
    partner = info.get("partner_mbps")
    detail = (info.get("detail") or "").strip()
    if nic:
        name = f"{iface}  " if iface else ""
        lines.append(f"  NIC: {name}{format_link_mbps(int(nic))} capable")
    if link:
        extra = f" ({detail})" if detail else ""
        lines.append(f"  Link: {format_link_mbps(int(link))} negotiated{extra}")
    elif detail:
        name = f"{iface}  " if iface else ""
        lines.append(f"  Link: {name}{detail}")
    elif not nic:
        lines.append("  Link: unknown")
    if partner:
        lines.append(f"  Partner: {format_link_mbps(int(partner))} advertised")
    return lines


def wrap_text(text: str, width: int = 88, indent: str = "  ") -> list[str]:
    lines: list[str] = []
    current = indent
    for word in text.split():
        if current != indent and len(current) + 1 + len(word) > width:
            lines.append(current.rstrip())
            current = indent + word
        elif current == indent:
            current = indent + word
        else:
            current = f"{current} {word}"
    if current.strip():
        lines.append(current.rstrip())
    return lines


def negotiation_sentence(info: dict) -> str | None:
    """How the NIC's capability compares with the speed that actually came up."""
    iface = info.get("iface") or "This adapter"
    nic = info.get("nic_mbps")
    link = info.get("mbps")
    partner = info.get("partner_mbps")
    if not nic and not link:
        return None
    if nic and link and int(nic) > int(link):
        nic_text = format_link_mbps(int(nic))
        link_text = format_link_mbps(int(link))
        if partner and int(partner) <= int(link):
            return (
                f"{iface} can do {nic_text}, but the link negotiated at {link_text}. "
                f"The other end only advertises {format_link_mbps(int(partner))}, so the "
                f"switch port or the far adapter is the limit, not this NIC."
            )
        if partner and int(partner) > int(link):
            cable = (
                " A cable that cannot carry the faster rate, such as CAT5 or a long "
                "CAT5e run, is a likely cause."
                if int(link) <= 1000 and int(nic) >= 2500
                else " A cable or switch port below what both ends advertise will negotiate down like this."
            )
            return (
                f"{iface} can do {nic_text} and the other end advertises "
                f"{format_link_mbps(int(partner))}, but the link only negotiated at {link_text}."
                + cable
            )
        return (
            f"{iface} can do {nic_text}, but the link negotiated at {link_text}. "
            f"A slower switch port or a lower-grade cable will do that."
        )
    if nic and link:
        sentence = (
            f"{iface} can do {format_link_mbps(int(nic))} and the link negotiated at that rate."
        )
        if partner:
            sentence += f" The other end advertises {format_link_mbps(int(partner))}."
        return sentence
    if link:
        return f"{iface} link negotiated at {format_link_mbps(int(link))}."
    return f"{iface} can do {format_link_mbps(int(nic))}, but no negotiated speed was reported."


def _best_measurement(measurements: list[dict]) -> tuple[str, float] | None:
    """Prefer a TCP rate. Returns (proto, bits per second)."""
    best: tuple[tuple[int, float], str, float] | None = None
    for result in measurements:
        seconds = float(result.get("seconds") or 0)
        if seconds <= 0:
            continue
        rate = float(result.get("bytes") or 0) / seconds * 8
        proto = str(result.get("proto") or "")
        rank = (0 if proto == "tcp" else 1, -rate)
        if best is None or rank < best[0]:
            best = (rank, proto.upper() or "Transfer", rate)
    if best is None:
        return None
    return best[1], best[2]


def _in_expected_range(byte_rate: float, mbps: int) -> bool:
    row = row_for(mbps)
    if row is None:
        return False
    return byte_rate >= 0.5 * row.typical_low * 1_000_000


def _matching_slower_tier(byte_rate: float, bottleneck: int) -> SpeedRow | None:
    slower = [row for row in EXPECTED if row.mbps < bottleneck]
    for row in sorted(slower, key=lambda item: item.mbps, reverse=True):
        wire = row.mbps * 1_000_000 / 8
        if _in_expected_range(byte_rate, row.mbps) and byte_rate <= wire * 1.2:
            return row
    return None


def throughput_sentence(bottleneck: int | None, measurements: list[dict]) -> str:
    found = _best_measurement(measurements)
    if found is None:
        return "No transfer completed, so the link speed was not checked against a speed test."
    kind, rate = found
    byte_rate = rate / 8
    ceiling = UDP_MAX_PPS * UDP_MAX_DATAGRAM * 8
    if (
        kind == "UDP"
        and bottleneck
        and bottleneck * 1_000_000 > ceiling * 1.05
        and rate >= 0.8 * ceiling
    ):
        return (
            f"UDP reached {format_bitrate(rate)}, near this tool's UDP ceiling of about "
            f"2.2 Gbps, so it does not prove the full link."
        )
    row = row_for(bottleneck) if bottleneck else None
    if row and _in_expected_range(byte_rate, row.mbps):
        return f"{kind} throughput meets the expected range for {row.name} ({row.typical})."
    slower = _matching_slower_tier(byte_rate, bottleneck) if bottleneck else None
    if slower and row:
        return (
            f"{kind} throughput is about {format_bitrate(rate)}, closer to {slower.name} "
            f"than to the {row.name} link. The reported link is faster than the transfer, "
            f"which points to a cable, a switch, or a busy host."
        )
    if row:
        return (
            f"{kind} throughput was {format_bitrate(rate)}, below the expected range for "
            f"{row.name} ({row.typical})."
        )
    return f"{kind} throughput was {format_bitrate(rate)}."


def assess_path(local: dict, remote: dict, measurements: list[dict]) -> str:
    parts = []
    remote_sentence = negotiation_sentence(remote)
    if remote_sentence:
        parts.append(remote_sentence)
    parts.append(throughput_sentence(bottleneck_mbps(local, remote), measurements))
    return " ".join(parts)


@dataclass(frozen=True)
class Verdict:
    """Structured pass/fail for summaries and HTML reports."""

    status: str  # PASS, WARN, FAIL, SKIP, N/A
    headline: str
    detail: str = ""

    def glyph(self) -> str:
        return {
            "PASS": "OK",
            "WARN": "WARN",
            "FAIL": "FAIL",
            "SKIP": "—",
            "N/A": "n/a",
        }.get(self.status, self.status)


def _worst_verdict(verdicts: list[Verdict]) -> Verdict:
    rank = {"FAIL": 0, "WARN": 1, "PASS": 2, "SKIP": 3, "N/A": 4}
    known = [item for item in verdicts if item.status in rank]
    if not known:
        return Verdict("N/A", "no data")
    return min(known, key=lambda item: rank[item.status])


def _measurement_byte_rate(result: dict) -> float:
    seconds = float(result.get("seconds") or 0)
    if str(result.get("proto") or "").lower() == "udp":
        recv_seconds = seconds if seconds > 0.001 else float(result.get("sent_seconds") or 0)
        nbytes = float(result.get("bytes") or 0)
        if recv_seconds > 0 and nbytes > 0:
            return nbytes / recv_seconds
        sent_seconds = float(result.get("sent_seconds") or 0)
        sent_bytes = float(result.get("sent_bytes") or 0)
        if sent_seconds > 0 and sent_bytes > 0:
            return sent_bytes / sent_seconds
        return 0.0
    if seconds <= 0:
        return 0.0
    return float(result.get("bytes") or 0) / seconds


def assess_transfer_verdict(result: dict, bottleneck_mbps: int | None) -> Verdict:
    label = f"{str(result.get('proto') or '').upper()} {result.get('direction') or ''}".strip()
    loss = float(result.get("loss_pct") or 0)
    if bool(result.get("incomplete")) and (
        str(result.get("proto") or "").lower() == "tcp" or loss >= 10
    ):
        return Verdict("FAIL", label, "transfer incomplete or excessive UDP loss")
    byte_rate = _measurement_byte_rate(result)
    if byte_rate <= 0:
        return Verdict("FAIL", label, "no throughput measured")
    bps = byte_rate * 8
    if bottleneck_mbps:
        row = row_for(bottleneck_mbps)
        if row and _in_expected_range(byte_rate, bottleneck_mbps):
            return Verdict(
                "PASS",
                label,
                f"{format_bitrate(bps)} within expected {row.typical} for {row.name}",
            )
        slower = _matching_slower_tier(byte_rate, bottleneck_mbps)
        if slower and row:
            return Verdict(
                "WARN",
                label,
                f"{format_bitrate(bps)} fits {slower.name} more than {row.name}; check cable, switch port, or host load",
            )
        if row:
            return Verdict(
                "FAIL",
                label,
                f"{format_bitrate(bps)} below expected {row.typical} for {row.name}",
            )
    return Verdict("PASS", label, format_bitrate(bps))


def assess_link_verdict(info: dict, label: str = "Link") -> Verdict:
    link = info.get("mbps")
    nic = info.get("nic_mbps")
    partner = info.get("partner_mbps")
    if not link:
        detail = (info.get("detail") or "unknown").strip()
        return Verdict("FAIL", label, f"could not determine negotiated speed ({detail})")
    link_text = format_link_mbps(int(link))
    iface = info.get("iface") or "adapter"
    if nic and int(nic) > int(link):
        nic_text = format_link_mbps(int(nic))
        if partner and int(partner) > int(link):
            return Verdict(
                "WARN",
                label,
                f"{iface} negotiated {link_text} but NIC supports {nic_text} and partner advertises "
                f"{format_link_mbps(int(partner))}; likely a slower switch port or cable limiting negotiation",
            )
        if partner and int(partner) <= int(link):
            return Verdict(
                "WARN",
                label,
                f"{iface} negotiated {link_text} below NIC {nic_text}; partner advertises "
                f"{format_link_mbps(int(partner))} — check switch port or far-end adapter",
            )
        return Verdict(
            "WARN",
            label,
            f"{iface} negotiated {link_text} below NIC capability {nic_text}",
        )
    return Verdict("PASS", label, f"{iface} at {link_text} negotiated")


def assess_mcast_verdict(
    effective_bps: float,
    mcast: McastSettings,
    bottleneck_mbps: int | None,
    best_unicast_bps: float | None,
) -> Verdict:
    detail = assess_mcast_simulation(effective_bps, mcast, bottleneck_mbps, best_unicast_bps)
    cap_bps = parse_udpcast_bitrate(mcast.max_bitrate)
    byte_rate = effective_bps / 8
    if best_unicast_bps and best_unicast_bps >= 500_000_000 and effective_bps < 150_000_000:
        return Verdict(
            "FAIL",
            "Multicast",
            detail,
        )
    if bottleneck_mbps and bottleneck_mbps >= 1000:
        slower = _matching_slower_tier(byte_rate, bottleneck_mbps)
        if slower and slower.mbps <= 100 and effective_bps < cap_bps * 0.25:
            return Verdict("FAIL", "Multicast", detail)
    if effective_bps < cap_bps * 0.2:
        return Verdict("WARN", "Multicast", detail)
    if effective_bps >= cap_bps * 0.5:
        return Verdict("PASS", "Multicast", detail)
    return Verdict("WARN", "Multicast", detail)


@dataclass(frozen=True)
class SummaryRow:
    system: str
    link: Verdict
    tcp: Verdict
    udp: Verdict
    multicast: Verdict
    link_cap: str = ""
    tcp_cap: str = ""
    udp_cap: str = ""
    mcast_cap: str = ""
    notes: str = ""


def link_speed_caption(info: dict) -> str:
    """Detected NIC, negotiated link, and expected throughput for summaries."""
    parts: list[str] = []
    mbps = info.get("mbps")
    nic = info.get("nic_mbps")
    partner = info.get("partner_mbps")
    if nic:
        parts.append(f"NIC {format_link_mbps(int(nic))}")
    if mbps:
        parts.append(f"{format_link_mbps(int(mbps))} negotiated")
    if partner:
        parts.append(f"partner {format_link_mbps(int(partner))}")
    hint = expected_hint(mbps)
    if hint:
        parts.append(hint.replace("about ", "expected "))
    detail = (info.get("detail") or "").strip()
    if detail and detail not in ("unknown", "") and "bridge via" in detail:
        parts.append(detail)
    return "; ".join(parts) if parts else "link speed not detected"


def protocol_speed_caption(
    measurements: list[dict], proto: str, bottleneck_mbps: int | None
) -> str:
    rates_bps: list[float] = []
    for item in measurements:
        if str(item.get("proto") or "").lower() != proto:
            continue
        byte_rate = _measurement_byte_rate(item)
        if byte_rate > 0:
            rates_bps.append(byte_rate * 8)
    if not rates_bps:
        return ""
    measured = format_bitrate(max(rates_bps))
    hint = expected_hint(bottleneck_mbps)
    if hint:
        return f"{measured}; {hint.replace('about ', 'expected ')}"
    return measured


def mcast_speed_caption(
    effective_bps: float, mcast: McastSettings, bottleneck_mbps: int | None
) -> str:
    cap_bps = float(parse_udpcast_bitrate(mcast.max_bitrate))
    parts = [
        f"measured {format_bitrate(effective_bps)}",
        f"sender cap {mcast.max_bitrate} ({format_bitrate(cap_bps)})",
    ]
    if bottleneck_mbps and bottleneck_mbps <= 100:
        parts.append("classroom Fast Ethernet path (~100 Mbps multicast is typical)")
    elif bottleneck_mbps:
        hint = expected_hint(bottleneck_mbps)
        if hint:
            parts.append(f"unicast {hint.replace('about ', 'expected ')}")
    return "; ".join(parts)


def _protocol_verdict(measurements: list[dict], proto: str, bottleneck: int | None) -> Verdict:
    subset = [m for m in measurements if str(m.get("proto") or "").lower() == proto]
    if not subset:
        return Verdict("SKIP", proto.upper(), "not run")
    return _worst_verdict([assess_transfer_verdict(m, bottleneck) for m in subset])


def build_summary_rows(
    local: dict,
    reports: list[dict],
    mcast_result: dict | None,
    mcast: McastSettings | None,
) -> list[SummaryRow]:
    rows: list[SummaryRow] = []
    rows.append(
        SummaryRow(
            system="Local (controller)",
            link=assess_link_verdict(local, "Link"),
            tcp=Verdict("N/A", "TCP", "tests run to remote hosts"),
            udp=Verdict("N/A", "UDP", "tests run to remote hosts"),
            multicast=Verdict("N/A", "Multicast", "sender on this host when mcast runs"),
            link_cap=link_speed_caption(local),
            notes=format_link(local),
        )
    )
    mcast_verdict = Verdict("SKIP", "Multicast", "not run")
    mcast_rate_text = ""
    if mcast_result is not None and mcast is not None:
        seconds = float(mcast_result.get("seconds") or 0)
        nbytes = int(mcast_result.get("bytes") or 0)
        if seconds > 0:
            effective = nbytes / seconds * 8
            mcast_rate_text = format_bitrate(effective)
            path_bottleneck = bottleneck_mbps(
                local,
                (reports[0].get("remote") or {}) if reports else {},
            )
            mcast_verdict = assess_mcast_verdict(
                effective,
                mcast,
                path_bottleneck,
                best_unicast_udp_rate(reports) if reports else None,
            )
        else:
            mcast_verdict = Verdict("FAIL", "Multicast", "transfer did not complete")

    for report in reports:
        remote = report.get("remote") or {}
        bottleneck = bottleneck_mbps(local, remote)
        tcp_v = _protocol_verdict(report.get("measurements") or [], "tcp", bottleneck)
        udp_v = _protocol_verdict(report.get("measurements") or [], "udp", bottleneck)
        notes_parts = []
        if not report.get("ok"):
            notes_parts.append("one or more transfers failed")
        measurements = report.get("measurements") or []
        rows.append(
            SummaryRow(
                system=str(report.get("name") or "host"),
                link=assess_link_verdict(remote, "Link"),
                tcp=tcp_v,
                udp=udp_v,
                multicast=Verdict("SKIP", "Multicast", "see Multicast path row"),
                link_cap=link_speed_caption(remote),
                tcp_cap=protocol_speed_caption(measurements, "tcp", bottleneck),
                udp_cap=protocol_speed_caption(measurements, "udp", bottleneck),
                notes="; ".join(notes_parts),
            )
        )
    if mcast_result is not None:
        host_note = ", ".join(str(r.get("name") or "") for r in reports) or "receivers"
        mcast_cap = ""
        seconds = float(mcast_result.get("seconds") or 0)
        nbytes = int(mcast_result.get("bytes") or 0)
        if mcast is not None and seconds > 0 and nbytes > 0:
            effective = nbytes / seconds * 8
            mcast_cap = mcast_speed_caption(
                effective,
                mcast,
                bottleneck_mbps(local, (reports[0].get("remote") or {}) if reports else {}),
            )
        rows.append(
            SummaryRow(
                system="Multicast path",
                link=Verdict("N/A", "Link", "sender on local br0"),
                tcp=Verdict("SKIP", "TCP", "not applicable"),
                udp=Verdict("SKIP", "UDP", "not applicable"),
                multicast=mcast_verdict,
                link_cap=link_speed_caption(local),
                mcast_cap=mcast_cap,
                notes=f"{mcast_rate_text} to {host_note}".strip(),
            )
        )
    return rows


def _findings_from_rows(rows: list[SummaryRow], mcast_result: dict | None) -> list[str]:
    findings: list[str] = []
    for row in rows:
        if row.link.status == "WARN":
            findings.append(f"{row.system}: {row.link.detail}")
        if row.tcp.status == "FAIL":
            findings.append(f"{row.system} TCP: {row.tcp.detail}")
        if row.udp.status in ("FAIL", "WARN"):
            findings.append(f"{row.system} UDP: {row.udp.detail}")
        if row.multicast.status == "FAIL":
            findings.append(f"{row.system}: {row.multicast.detail}")
        elif row.multicast.status == "WARN" and row.system != "Local (controller)":
            findings.append(f"Multicast: {row.multicast.detail}")
    if mcast_result and not findings:
        assessment = str(mcast_result.get("assessment") or "").strip()
        if assessment and "storm control" in assessment.lower():
            findings.append(assessment)
    return findings


def overall_verdict(rows: list[SummaryRow]) -> Verdict:
    parts: list[Verdict] = []
    for row in rows:
        parts.extend((row.link, row.tcp, row.udp, row.multicast))
    worst = _worst_verdict([p for p in parts if p.status not in ("SKIP", "N/A")])
    if worst.status == "PASS":
        return Verdict("PASS", "All checked transfers and links look healthy")
    if worst.status == "WARN":
        return Verdict("WARN", "Some results are below expected; review notes below")
    return Verdict("FAIL", "One or more checks failed; review the summary table")


def executive_summary_lines(
    local: dict,
    reports: list[dict],
    stamp: datetime,
    mcast_result: dict | None = None,
    mcast: McastSettings | None = None,
    *,
    include_detail_header: bool = True,
) -> list[str]:
    rows = build_summary_rows(local, reports, mcast_result, mcast)
    overall = overall_verdict(rows)
    findings = _findings_from_rows(rows, mcast_result)
    lines = [
        "Executive summary",
        stamp.strftime("%Y-%m-%d %H:%M"),
        f"Overall: {overall.glyph()} — {overall.headline}",
        "",
    ]
    for row in rows:
        lines.append(f"  {row.system}")
        lines.append(f"    Link:      {row.link.glyph()}" + (f"  {row.link_cap}" if row.link_cap else ""))
        if row.tcp.status not in ("SKIP", "N/A"):
            lines.append(
                f"    TCP:       {row.tcp.glyph()}"
                + (f"  {row.tcp_cap}" if row.tcp_cap else f"  {row.tcp.detail}")
            )
        elif row.tcp.status == "N/A":
            lines.append(f"    TCP:       n/a")
        if row.udp.status not in ("SKIP", "N/A"):
            lines.append(
                f"    UDP:       {row.udp.glyph()}"
                + (f"  {row.udp_cap}" if row.udp_cap else f"  {row.udp.detail}")
            )
        elif row.udp.status == "N/A":
            lines.append(f"    UDP:       n/a")
        if row.multicast.status not in ("SKIP", "N/A"):
            lines.append(
                f"    Multicast: {row.multicast.glyph()}"
                + (f"  {row.mcast_cap}" if row.mcast_cap else f"  {row.multicast.detail}")
            )
        lines.append("")
    if lines and lines[-1] == "":
        pass
    else:
        lines.append("")
    if findings:
        lines.append("Findings:")
        for item in findings:
            lines.extend(wrap_text(item, indent="  "))
        lines.append("")
    lines.append("Conclusions:")
    for row in rows:
        if row.multicast.status == "FAIL" and "storm" in row.multicast.detail.lower():
            lines.extend(
                wrap_text(
                    "Unicast TCP/UDP can look healthy while multicast is throttled. "
                    "Managed-switch multicast storm control, unknown-multicast limits, or "
                    "IGMP snooping are the usual cause — not a bad classroom cable.",
                    indent="  ",
                )
            )
            break
    for row in rows:
        if row.link.status == "WARN":
            lines.extend(wrap_text(row.link.detail, indent="  "))
    if not findings and overall.status == "PASS":
        lines.extend(
            wrap_text(
                "Link negotiation and throughput (TCP, UDP, and multicast where run) "
                "match expectations for the detected speeds.",
                indent="  ",
            )
        )
    lines.append("")
    if include_detail_header:
        lines.append("Detailed results")
        lines.append("")
    return lines


def format_stdout_summary(
    local: dict,
    reports: list[dict],
    mcast_result: dict | None = None,
    mcast: McastSettings | None = None,
    stamp: datetime | None = None,
) -> list[str]:
    """Terminal closing block: executive recap only (no duplicate of live-run output)."""
    when = stamp or datetime.now()
    bar = "=" * 72
    lines = [
        "",
        bar,
        "RESULTS SUMMARY",
        bar,
        "",
    ]
    lines.extend(
        executive_summary_lines(
            local,
            reports,
            when,
            mcast_result,
            mcast,
            include_detail_header=False,
        )
    )
    lines.append("Per-host transfer lines above; full write-up in the .txt and .html reports.")
    lines.append(bar)
    return lines


def render_report_html(
    local: dict,
    reports: list[dict],
    stamp: datetime,
    body_text: str,
    mcast_result: dict | None = None,
    mcast: McastSettings | None = None,
) -> str:
    rows = build_summary_rows(local, reports, mcast_result, mcast)
    overall = overall_verdict(rows)
    findings = _findings_from_rows(rows, mcast_result)
    color = {"PASS": "#1a7f37", "WARN": "#9a6700", "FAIL": "#cf222e"}.get(overall.status, "#57606a")

    def cell(verdict: Verdict, caption: str) -> str:
        css = {
            "PASS": "ok",
            "WARN": "warn",
            "FAIL": "fail",
            "SKIP": "skip",
            "N/A": "skip",
        }.get(verdict.status, "skip")
        title = html_module.escape(verdict.detail or verdict.headline)
        cap = html_module.escape(caption) if caption else ""
        cap_html = f"<br/><span class='cap'>{cap}</span>" if cap else ""
        return (
            f'<td class="{css}" title="{title}">'
            f"<strong>{html_module.escape(verdict.glyph())}</strong>{cap_html}</td>"
        )

    table_rows = []
    for row in rows:
        table_rows.append(
            "<tr>"
            f"<td>{html_module.escape(row.system)}</td>"
            f"{cell(row.link, row.link_cap)}"
            f"{cell(row.tcp, row.tcp_cap if row.tcp.status not in ('SKIP', 'N/A') else '')}"
            f"{cell(row.udp, row.udp_cap if row.udp.status not in ('SKIP', 'N/A') else '')}"
            f"{cell(row.multicast, row.mcast_cap if row.multicast.status not in ('SKIP', 'N/A') else '')}"
            f"<td class='notes'>{html_module.escape(row.notes)}</td>"
            "</tr>"
        )
    finding_items = "".join(f"<li>{html_module.escape(text)}</li>" for text in findings)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>netspeed report {html_module.escape(stamp.strftime("%Y-%m-%d %H:%M"))}</title>
<style>
  :root {{ font-family: system-ui, sans-serif; line-height: 1.45; }}
  body {{ max-width: 960px; margin: 1.5rem auto; padding: 0 1rem; color: #1f2328; }}
  h1 {{ font-size: 1.35rem; margin-bottom: 0.25rem; }}
  .overall {{ font-weight: 600; color: {color}; margin: 0.5rem 0 1rem; }}
  table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: 0.92rem; }}
  th, td {{ border: 1px solid #d0d7de; padding: 0.45rem 0.55rem; text-align: left; }}
  th {{ background: #f6f8fa; }}
  td.ok {{ background: #ddf4ff; color: #0550ae; font-weight: 600; }}
  td.warn {{ background: #fff8c5; color: #7d4e00; font-weight: 600; }}
  td.fail {{ background: #ffebe9; color: #a40e26; font-weight: 600; }}
  td.skip {{ color: #656d76; }}
  td .cap {{ font-weight: normal; font-size: 0.82rem; color: #24292f; display: block; margin-top: 0.25rem; }}
  td.notes {{ font-size: 0.85rem; color: #57606a; }}
  pre.detail {{ background: #f6f8fa; border: 1px solid #d0d7de; padding: 1rem; overflow: auto; font-size: 0.8rem; }}
  ul.findings {{ margin-top: 0.5rem; }}
</style>
</head>
<body>
<h1>netspeed report</h1>
<p class="overall">Overall: {html_module.escape(overall.glyph())} — {html_module.escape(overall.headline)}</p>
<p>{html_module.escape(stamp.strftime("%Y-%m-%d %H:%M"))}</p>
<table>
<thead><tr><th>System</th><th>Link</th><th>TCP</th><th>UDP</th><th>Multicast</th><th>Notes</th></tr></thead>
<tbody>
{"".join(table_rows)}
</tbody>
</table>
{"<h2>Findings</h2><ul class='findings'>" + finding_items + "</ul>" if finding_items else ""}
<h2>Full report</h2>
<pre class="detail">{html_module.escape(body_text)}</pre>
</body>
</html>
"""


def report_html_path(txt_path: Path) -> Path:
    return txt_path.with_suffix(".html")


def report_directory_for_path(report_file: Path) -> Path:
    return report_file.parent.resolve()


def http_browser_urls(port: int) -> list[str]:
    hosts: list[str] = ["127.0.0.1"]
    for token in _run_text(["hostname", "-I"]).split():
        if token and not token.startswith("127."):
            hosts.append(token)
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        hosts.append(probe.getsockname()[0])
        probe.close()
    except OSError:
        pass
    urls: list[str] = []
    seen: set[str] = set()
    for host in hosts:
        if host in seen:
            continue
        seen.add(host)
        urls.append(f"http://{host}:{port}/")
    return urls


def serve_report_directory(
    directory: Path,
    port: int,
    bind: str = "0.0.0.0",
    latest_html: Path | None = None,
) -> int:
    directory = directory.resolve()
    if not directory.is_dir():
        die(f"not a directory: {directory}")
    if not (1 <= port <= 65535):
        die(f"invalid port: {port}")
    handler = http.server.SimpleHTTPRequestHandler
    socketserver.TCPServer.allow_reuse_address = True
    try:
        with socketserver.TCPServer((bind, port), handler) as httpd:
            os.chdir(directory)
            urls = http_browser_urls(port)
            print()
            print(f"Serving reports from {directory}")
            for url in urls:
                print(f"  Browse:  {url}")
            if latest_html is not None and latest_html.name:
                for url in urls:
                    print(f"  Latest:  {url}{latest_html.name}")
            print("Press Ctrl+C to stop.")
            httpd.serve_forever()
    except OSError as exc:
        die(f"could not start HTTP server on {bind}:{port}: {exc}")
    return 0


def write_report_bundle(
    path: Path,
    text: str,
    local: dict,
    reports: list[dict],
    stamp: datetime,
    mcast_result: dict | None = None,
    mcast: McastSettings | None = None,
) -> Path:
    write_report(path, text)
    html_path = report_html_path(path)
    html_path.write_text(
        render_report_html(local, reports, stamp, text, mcast_result, mcast),
        encoding="utf-8",
    )
    return html_path


def local_block(local: dict) -> list[str]:
    lines = ["Local", *device_speed_lines(local)]
    sentence = negotiation_sentence(local)
    if sentence:
        lines.extend(wrap_text(sentence))
    return lines


def host_block(report: dict) -> list[str]:
    lines = [str(report["name"]), *device_speed_lines(report.get("remote") or {})]
    results = list(report.get("results") or [])
    if results:
        for item in results:
            for line in str(item).splitlines() or [""]:
                lines.append(f"  {line}")
    else:
        lines.append("  no test results")
    if report.get("remote") or report.get("measurements"):
        lines.extend(
            wrap_text(
                assess_path(
                    report.get("local") or {},
                    report.get("remote") or {},
                    report.get("measurements") or [],
                )
            )
        )
    return lines


def format_summary(
    local: dict,
    reports: list[dict],
    mcast_result: dict | None = None,
    mcast: McastSettings | None = None,
    stamp: datetime | None = None,
) -> list[str]:
    """Alias for the terminal closing summary (see format_stdout_summary)."""
    return format_stdout_summary(local, reports, mcast_result, mcast, stamp)


def render_report(
    local: dict,
    reports: list[dict],
    stamp: datetime,
    mcast_result: dict | None = None,
    mcast: McastSettings | None = None,
) -> str:
    lines = executive_summary_lines(local, reports, stamp, mcast_result, mcast)
    lines.extend(["netspeed report", stamp.strftime("%Y-%m-%d %H:%M"), "", *local_block(local), ""])
    for report in reports:
        lines.extend(host_block(report))
        lines.append("")
    if mcast_result is not None and mcast is not None:
        lines.extend(mcast_host_block(mcast_result, mcast))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def report_filename(stamp: datetime) -> str:
    return stamp.strftime("netspeed-%Y%m%d-%H%M%S.txt")


def report_path(settings: Settings, stamp: datetime | None = None) -> Path:
    when = stamp or datetime.now()
    name = report_filename(when)
    if settings.output:
        path = Path(settings.output).expanduser()
        if path.is_dir():
            return path / name
        return path
    return Path.cwd() / name


def write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def parse_udpcast_bitrate(text: str) -> int:
    """Parse udpcast-style bitrates (800m, 600m, 1000000) to bits per second."""
    raw = (text or "").strip().lower()
    if not raw:
        raise ValueError("empty bitrate")
    return parse_bandwidth(raw)


def find_udpcast_sender() -> str:
    for name in ("udp-sender", "/usr/sbin/udp-sender"):
        path = shutil.which(name) if not name.startswith("/") else name
        if path and Path(path).is_file():
            return path
        if name.startswith("/") and Path(name).is_file():
            return name
    raise TransferError(
        "udp-sender not found on this machine. Install udpcast and run multicast tests "
        "from foundation0 (or another Linux host on br0)."
    )


def remote_udpcast_receiver_path() -> str:
    for path in ("/usr/sbin/udp-receiver", "/usr/bin/udp-receiver"):
        if Path(path).is_file():
            return path
    return "/usr/sbin/udp-receiver"


def mcast_remote_paths(token: str) -> tuple[str, str]:
    safe = _check_token(token)
    remote_file = f"/tmp/netspeed-mcast-{safe}.bin"
    return remote_file, f"/tmp/netspeed-mcast-{safe}.sh"


def mcast_cleanup_command(port: int, token: str) -> str:
    remote_file, script = mcast_remote_paths(token)
    return (
        f"pkill -f 'udp-receiver.*{int(port)}' 2>/dev/null || true; "
        f"rm -f {shlex.quote(remote_file)} {shlex.quote(script)}"
    )


def mcast_start_receiver_command(
    mcast: McastSettings, token: str, receiver_bin: str
) -> str:
    remote_file, script = mcast_remote_paths(token)
    receiver = shlex.quote(receiver_bin)
    body = (
        f"{receiver} \\\n"
        f"  --mcast-rdv-address {shlex.quote(mcast.addr)} \\\n"
        f"  --portbase {int(mcast.port)} \\\n"
        f"  --file {shlex.quote(remote_file)} \\\n"
        f"  --rcvbuf {int(mcast.receiver_buf)} \\\n"
        f"  >/tmp/udp-receiver-{token}.log 2>&1 &\n"
    )
    return (
        f"cat > {shlex.quote(script)} << 'EOFNS'\n{body}EOFNS\n"
        f"chmod +x {shlex.quote(script)} && nohup {shlex.quote(script)} </dev/null >/dev/null 2>&1 &"
    )


def mcast_receiver_running(settings: Settings, host: str, port: int, timeout: float) -> bool:
    cmd = f"pgrep -f 'udp-receiver.*{int(port)}'"
    result = ssh_exec(settings, host, cmd, timeout)
    return result.returncode == 0 and bool((result.stdout or "").strip())


def best_unicast_udp_rate(reports: list[dict]) -> float | None:
    best = 0.0
    for report in reports:
        for item in report.get("measurements") or []:
            if str(item.get("proto") or "").lower() != "udp":
                continue
            seconds = float(item.get("sent_seconds") or item.get("seconds") or 0)
            nbytes = float(item.get("sent_bytes") or item.get("bytes") or 0)
            if seconds > 0 and nbytes > 0:
                best = max(best, nbytes / seconds * 8)
    return best if best > 0 else None


def assess_mcast_simulation(
    effective_bps: float,
    mcast: McastSettings,
    bottleneck_mbps: int | None,
    best_unicast_bps: float | None,
) -> str:
    cap_bps = parse_udpcast_bitrate(mcast.max_bitrate)
    byte_rate = effective_bps / 8
    parts: list[str] = []
    if best_unicast_bps and best_unicast_bps >= 500_000_000 and effective_bps < 150_000_000:
        parts.append(
            "Multicast throughput is far below unicast UDP on the same hosts. That pattern "
            "usually means managed-switch multicast storm control, unknown-multicast rate "
            "limits, or IGMP snooping — not bad cables or NIC negotiation."
        )
    elif bottleneck_mbps and bottleneck_mbps >= 1000:
        slower = _matching_slower_tier(byte_rate, bottleneck_mbps)
        if slower and slower.mbps <= 100 and effective_bps < cap_bps * 0.25:
            parts.append(
                f"Multicast rate is near {slower.name} while links negotiated at "
                f"{format_link_mbps(bottleneck_mbps)}. Check classroom switch multicast "
                "and storm-control settings."
            )
    if effective_bps < cap_bps * 0.2 and not parts:
        parts.append(
            f"Effective multicast throughput is well below the configured --max-bitrate "
            f"({mcast.max_bitrate}). Loss and retransmits on the path are likely."
        )
    if not parts:
        if effective_bps >= cap_bps * 0.5:
            parts.append(
                "Multicast throughput is in a reasonable range for the configured max-bitrate."
            )
        else:
            parts.append(
                "Multicast is slower than expected for the configured max-bitrate; "
                "compare with unicast UDP and switch settings."
            )
    return " ".join(parts)


def format_mcast_result(result: dict) -> str:
    seconds = float(result.get("seconds") or 0)
    nbytes = int(result.get("bytes") or 0)
    receivers = f"{result.get('receivers_ok', 0)}/{result.get('receivers_total', 0)}"
    if seconds <= 0:
        return f"Multicast: FAILED ({receivers} receivers)"
    rate = nbytes / seconds * 8
    return (
        f"Multicast:  {format_bitrate(rate)}    {format_byterate(nbytes / seconds)}    "
        f"{format_bytes(nbytes)} in {seconds:.2f} s    receivers {receivers}"
    )


def mcast_host_block(result: dict, mcast: McastSettings) -> list[str]:
    lines = [
        "Multicast simulation (udpcast / udp_pushcourse shape)",
        f"  Group {mcast.addr}  portbase {mcast.port}  interface {mcast.interface}  "
        f"max-bitrate {mcast.max_bitrate}  blocksize {mcast.blocksize}",
    ]
    for line in result.get("lines") or []:
        lines.append(f"  {line}")
    main = format_mcast_result(result)
    lines.append(f"  {main}")
    assessment = result.get("assessment")
    if assessment:
        lines.extend(wrap_text(assessment))
    return lines


def prepare_mcast_file(nbytes: int) -> Path:
    if nbytes <= 0:
        die("multicast test size must be > 0")
    fd, name = tempfile.mkstemp(prefix="netspeed-mcast-", suffix=".bin")
    os.close(fd)
    path = Path(name)
    try:
        with path.open("wb") as handle:
            handle.truncate(nbytes)
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise TransferError(f"could not create multicast test file: {exc}") from exc
    return path


def run_mcast_transfer(settings: Settings, mcast: McastSettings, local: dict, reports: list[dict]) -> dict:
    if platform.system() != "Linux":
        raise TransferError("multicast simulation must run on Linux (use foundation0 on br0)")
    sender = find_udpcast_sender()
    token = secrets.token_hex(8)
    hosts = list(settings.hosts or [])
    if not hosts:
        raise TransferError("at least one host is required for multicast test")
    receiver_bin = remote_udpcast_receiver_path()  # path on target foundations
    started: list[str] = []
    result: dict = {
        "ok": False,
        "bytes": settings.size,
        "seconds": 0.0,
        "receivers_ok": 0,
        "receivers_total": len(hosts),
        "lines": [],
        "assessment": "",
        "effective_bps": 0.0,
    }

    def note(text: str) -> None:
        result["lines"].append(text)

    for host in hosts:
        ssh_exec(settings, host, mcast_cleanup_command(mcast.port, token), settings.connect_timeout)

    try:
        for host in hosts:
            proc = ssh_exec(
                settings,
                host,
                mcast_start_receiver_command(mcast, token, receiver_bin),
                settings.connect_timeout,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                note(f"could not start receiver on {display_name(host)}: {detail or 'ssh failed'}")
        time.sleep(MCAST_RECEIVER_WAIT)
        for host in hosts:
            if mcast_receiver_running(settings, host, mcast.port, MCAST_START_TIMEOUT):
                started.append(host)
            else:
                note(f"receiver not running on {display_name(host)}")
        if not started:
            raise TransferError("no udp-receiver processes started")
        note(f"receivers ready: {len(started)}/{len(hosts)}")

        payload = prepare_mcast_file(settings.size)
        try:
            cmd = [
                sender,
                "--file",
                str(payload),
                "--interface",
                mcast.interface,
                "--mcast-rdv-address",
                mcast.addr,
                "--portbase",
                str(mcast.port),
                "--ttl",
                str(mcast.ttl),
                "--min-receivers",
                str(len(started)),
                "--max-wait",
                str(mcast.max_wait),
                "--max-bitrate",
                mcast.max_bitrate,
                "--blocksize",
                str(mcast.blocksize),
                "--sendbuf",
                str(mcast.sender_buf),
                "--nokbd",
            ]
            if mcast.full_duplex:
                cmd.append("--full-duplex")
            begin = time.perf_counter()
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=TRANSFER_TIMEOUT)
            elapsed = time.perf_counter() - begin
            if proc.returncode != 0:
                detail = (proc.stdout or proc.stderr or "").strip()
                raise TransferError(detail or f"udp-sender exited {proc.returncode}")
            result["seconds"] = elapsed
        finally:
            payload.unlink(missing_ok=True)

        remote_file, _ = mcast_remote_paths(token)
        verified = 0
        for host in started:
            stat = ssh_exec(
                settings,
                host,
                f"stat -c %s {shlex.quote(remote_file)} 2>/dev/null || echo 0",
                settings.connect_timeout,
            )
            try:
                size = int((stat.stdout or "0").strip())
            except ValueError:
                size = 0
            if size == settings.size:
                verified += 1
        result["receivers_ok"] = verified
        if verified != len(started):
            note(f"size verified on {verified}/{len(started)} receivers")
            result["ok"] = False
        else:
            result["ok"] = True
        effective = settings.size / result["seconds"] * 8 if result["seconds"] > 0 else 0
        result["effective_bps"] = effective
        bottleneck = bottleneck_mbps(local, {"mbps": local.get("mbps")})
        result["assessment"] = assess_mcast_simulation(
            effective,
            mcast,
            bottleneck,
            best_unicast_udp_rate(reports) if reports else None,
        )
    finally:
        for host in hosts:
            ssh_exec(settings, host, mcast_cleanup_command(mcast.port, token), settings.connect_timeout)
    return result


def run_host(settings: Settings, host: str, local: dict) -> dict:
    token = secrets.token_hex(16)
    name = display_name(host)
    report: dict = {
        "name": name,
        "link": "unknown",
        "results": [],
        "measurements": [],
        "lines": [],
        "ok": True,
        "local": local,
        "remote": {},
    }

    def emit(text: str) -> None:
        print(text)
        report["lines"].extend(text.splitlines())

    emit(name)
    copied = False
    session: Session | None = None
    try:
        copy_script(settings, host, token)
        copied = True
        start_remote(settings, host, token)
        session, remote_link = wait_session(host, settings.port, token, settings.connect_timeout)
        report["link"] = format_link(remote_link)
        report["remote"] = remote_link
        for speed_line in device_speed_lines(remote_link):
            emit(speed_line)
        mbps = bottleneck_mbps(local, remote_link)
        hint = expected_hint(mbps)
        if hint:
            emit(f"  Expected: {hint}")
        bandwidth = choose_bandwidth(local, remote_link, settings.bandwidth)
        nbytes, seconds = transfer_limits(settings)
        for proto in expand_mode(settings.proto, ("tcp", "udp")):
            for direction in expand_mode(settings.direction, ("push", "pull")):
                label = f"{proto} {direction}"
                print(f"{host}: {label}...", file=sys.stderr, flush=True)
                try:
                    result = session.transfer(proto, direction, nbytes, seconds, bandwidth)
                except Exception as exc:
                    report["ok"] = False
                    failed = f"{label}: FAILED: {exc}"
                    report["results"].append(failed)
                    emit(f"  {failed}")
                    break
                line = format_result(result)
                report["results"].append(line)
                report["measurements"].append(result)
                emit(f"  {line}")
                note = slow_note(mbps, result)
                if note:
                    report["results"].append(f"note: {note}")
                    emit(f"  note: {note}")
            if not report["ok"]:
                break
    except Exception as exc:
        report["ok"] = False
        log = remote_log(settings, host, token) if copied else ""
        message = str(exc)
        if log:
            message = f"{message}\n  remote log:\n{_indent(log)}"
        failed = f"FAILED: {message}"
        report["results"].append(failed)
        emit(f"  {failed}")
    finally:
        if session is not None:
            try:
                session.bye()
            except Exception:
                pass
            session.close()
        if copied:
            cleanup_remote(settings, host, token)
    return report


def run_mcast_controller(settings: Settings, mcast: McastSettings, prior_reports: list[dict] | None) -> dict:
    local = detect_link(settings.hosts[0] if settings.hosts else None)
    print("Running udpcast multicast simulation...", file=sys.stderr, flush=True)
    return run_mcast_transfer(settings, mcast, local, prior_reports or [])


def run_controller(settings: Settings) -> int:
    local = detect_link(settings.hosts[0] if settings.hosts else None)
    nic = local.get("nic_mbps")
    local_line = f"Local: {format_link(local)}"
    if nic:
        local_line += f", NIC {format_link_mbps(int(nic))} capable"
    print(local_line)
    print()
    reports: list[dict] = []
    failed = 0
    for host in settings.hosts or []:
        report = run_host(settings, host, local)
        reports.append(report)
        if not report["ok"]:
            failed += 1
        print()
    mcast_settings = McastSettings()
    mcast_result: dict | None = None
    if settings.mcast:
        try:
            mcast_result = run_mcast_controller(settings, mcast_settings, reports)
            if not mcast_result.get("ok"):
                failed += 1
            print()
            for line in mcast_host_block(mcast_result, mcast_settings):
                print(line)
        except Exception as exc:
            failed += 1
            mcast_result = {
                "ok": False,
                "bytes": settings.size,
                "seconds": 0,
                "receivers_ok": 0,
                "receivers_total": len(settings.hosts or []),
                "lines": [str(exc)],
                "assessment": str(exc),
            }
            print(f"Multicast simulation FAILED: {exc}")
    stamp = datetime.now()
    mcast_cfg = mcast_settings if mcast_result else None
    for line in format_stdout_summary(local, reports, mcast_result, mcast_cfg, stamp):
        print(line)
    path = report_path(settings, stamp)
    text = render_report(local, reports, stamp, mcast_result, mcast_cfg)
    html_path: Path | None = None
    try:
        html_path = write_report_bundle(path, text, local, reports, stamp, mcast_result, mcast_cfg)
    except OSError as exc:
        print(f"could not write report {path}: {exc}", file=sys.stderr)
    else:
        print()
        print(f"Report: {path}")
        print(f"Viewer: {html_path}  (open in a browser, or: netspeed.py view {html_path})")
        if settings.http_port is not None:
            print(f"HTTP: netspeed.py http {report_directory_for_path(path)} --port {settings.http_port}")
    exit_code = 1 if failed else 0
    if settings.http_port is not None:
        try:
            serve_report_directory(
                report_directory_for_path(path),
                settings.http_port,
                settings.http_bind,
                html_path,
            )
        except KeyboardInterrupt:
            print()
        return exit_code
    return exit_code


def run_mcast_only(settings: Settings, mcast: McastSettings) -> int:
    local = detect_link(settings.hosts[0] if settings.hosts else None)
    print(f"Local: {format_link(local)}")
    print()
    try:
        mcast_result = run_mcast_controller(settings, mcast, [])
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    for line in mcast_host_block(mcast_result, mcast):
        print(line)
    stamp = datetime.now()
    reports: list[dict] = []
    for line in format_stdout_summary(local, reports, mcast_result, mcast, stamp):
        print(line)
    path = report_path(settings, stamp)
    text = render_report(local, reports, stamp, mcast_result, mcast)
    html_path: Path | None = None
    try:
        html_path = write_report_bundle(path, text, local, reports, stamp, mcast_result, mcast)
    except OSError as exc:
        print(f"could not write report {path}: {exc}", file=sys.stderr)
    else:
        print()
        print(f"Report: {path}")
        print(f"Viewer: {html_path}  (open in a browser, or: netspeed.py view {html_path})")
        if settings.http_port is not None:
            print(f"HTTP: netspeed.py http {report_directory_for_path(path)} --port {settings.http_port}")
    exit_code = 0 if mcast_result.get("ok") else 1
    if settings.http_port is not None:
        try:
            serve_report_directory(
                report_directory_for_path(path),
                settings.http_port,
                settings.http_bind,
                html_path,
            )
        except KeyboardInterrupt:
            print()
        return exit_code
    return exit_code


def main_serve(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="netspeed.py serve")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token", required=True)
    parser.add_argument("--idle", type=float, default=120)
    parser.add_argument("--bind", default="0.0.0.0")
    args = parser.parse_args(argv)
    if args.port < 1 or args.port > 65535:
        die(f"invalid port: {args.port}")
    serve(
        host=args.bind,
        port=args.port,
        token=args.token,
        idle=args.idle,
        manage_firewall=True,
        install_signal=True,
    )
    return 0


def main_mcast(argv: list[str]) -> int:
    settings, mcast = load_mcast_settings(argv)
    ensure_key(settings)
    return run_mcast_only(settings, mcast)


def main_http(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="netspeed.py http",
        description=(
            "Serve a directory of netspeed .html reports (stdlib http.server). "
            "Use 0.0.0.0 so other machines on the LAN can open reports in a browser."
        ),
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="Directory containing netspeed-*.html (default: current directory)",
    )
    parser.add_argument("--port", type=int, default=8080, help="TCP port (default 8080)")
    parser.add_argument(
        "--bind",
        default="0.0.0.0",
        help="Listen address (default 0.0.0.0 for LAN access)",
    )
    args = parser.parse_args(argv)
    try:
        return serve_report_directory(
            Path(args.directory).expanduser(),
            int(args.port),
            args.bind,
            None,
        )
    except KeyboardInterrupt:
        print()
        return 0


def main_view(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="netspeed.py view",
        description="Open a netspeed HTML report in your default browser.",
    )
    parser.add_argument(
        "report",
        help="Path to netspeed-*.html (or .txt — opens the sibling .html)",
    )
    args = parser.parse_args(argv)
    path = Path(args.report).expanduser()
    if path.suffix.lower() == ".txt":
        path = path.with_suffix(".html")
    if not path.is_file():
        die(f"report not found: {path}")
    uri = path.resolve().as_uri()
    print(f"Opening {path}")
    if not webbrowser.open(uri):
        print(f"Could not launch a browser. Open this URL manually:\n  {uri}")
    return 0


def main(argv: list[str] | None = None) -> int:
    if platform.system() == "Windows":
        die("Windows is not supported yet. Run this on Linux or macOS.")
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "serve":
        return main_serve(args[1:])
    if args and args[0] == "view":
        return main_view(args[1:])
    if args and args[0] == "http":
        return main_http(args[1:])
    if args and args[0] == "mcast":
        return main_mcast(args[1:])
    settings = load_settings(args)
    if not settings.hosts:
        if sys.stdin.isatty():
            settings = fill_interactive(settings, input)
        else:
            die("at least one host is required (run with no arguments in a terminal for prompts)")
    reject_mcast_as_hostname(settings)
    ensure_key(settings)
    return run_controller(settings)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        raise SystemExit(130)
