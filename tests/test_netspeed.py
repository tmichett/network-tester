"""Tests for link-speed parsing, config, SSH options, and localhost transfers."""

import os
import pty
import select
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

import netspeed


def test_format_tcp_and_udp_lines():
    tcp = netspeed.format_result(
        {
            "proto": "tcp",
            "direction": "push",
            "bytes": 256_000_000,
            "seconds": 2.17,
            "incomplete": False,
        }
    )
    assert tcp == "TCP push:  944 Mbps    118 MB/s    256 MB in 2.17 s"
    udp = netspeed.format_result(
        {
            "proto": "udp",
            "direction": "push",
            "bytes": 117_500_000,
            "seconds": 1.0,
            "sent_bytes": 125_000_000,
            "sent_seconds": 1.0,
            "loss_pct": 0.4,
            "incomplete": False,
        }
    )
    assert udp == "UDP push:  sent 1.00 Gbps, received 940 Mbps (118 MB/s), loss 0.4%"
    marked = netspeed.format_result(
        {
            "proto": "udp",
            "direction": "pull",
            "bytes": 1000,
            "seconds": 1.0,
            "sent_bytes": 2000,
            "sent_seconds": 1.0,
            "loss_pct": 50.0,
            "incomplete": True,
        }
    )
    assert marked.endswith("(incomplete file)")
    small_loss = netspeed.format_result(
        {
            "proto": "udp",
            "direction": "pull",
            "bytes": 98_000_000,
            "seconds": 1.0,
            "sent_bytes": 100_000_000,
            "sent_seconds": 1.0,
            "loss_pct": 2.0,
            "incomplete": True,
        }
    )
    assert small_loss.endswith("loss 2.0%")
    assert "incomplete" not in small_loss


ETHTOOL_2G5 = """
	Supported link modes:   10baseT/Half 10baseT/Full
	                        100baseT/Half 100baseT/Full
	                        1000baseT/Full
	                        2500baseT/Full
	Link partner advertised link modes:  1000baseT/Full
	Speed: 1000Mb/s
	Duplex: Full
"""

IFCONFIG_MEDIA = """
	media: autoselect (5000Base-T <full-duplex>)
	status: active
	supported media:
		media autoselect
		media 1000baseT mediaopt full-duplex
		media 2500Base-T mediaopt full-duplex
		media 5000Base-T mediaopt full-duplex
		media 10Gbase-T mediaopt full-duplex
"""


def _tcp(mbps: float) -> dict:
    return {"proto": "tcp", "bytes": mbps * 1_000_000 / 8, "seconds": 1.0}


def test_ethtool_reports_nic_partner_and_negotiated_speed():
    parsed = netspeed.parse_ethtool_link(ETHTOOL_2G5)
    assert parsed["mbps"] == 1000
    assert parsed["nic_mbps"] == 2500
    assert parsed["partner_mbps"] == 1000
    assert netspeed.parse_supported_media(IFCONFIG_MEDIA) == 10000


def test_assessment_names_switch_cable_or_a_matching_link():
    switch = netspeed.assess_path(
        {"iface": "en14", "mbps": 5000, "nic_mbps": 10000},
        {"iface": "enp44s0u2", "mbps": 1000, "nic_mbps": 2500, "partner_mbps": 1000},
        [_tcp(940)],
    )
    assert "only advertises" in switch
    assert "switch" in switch

    cable = netspeed.assess_path(
        {"iface": "en14", "mbps": 2500, "nic_mbps": 2500},
        {"iface": "enp44s0u2", "mbps": 1000, "nic_mbps": 2500, "partner_mbps": 2500},
        [_tcp(940)],
    )
    assert "cable" in cable
    assert "CAT5" in cable

    matched = netspeed.assess_path(
        {"iface": "en14", "mbps": 5000, "nic_mbps": 10000},
        {"iface": "enp44s0u2", "mbps": 2500, "nic_mbps": 2500, "partner_mbps": 2500},
        [_tcp(2320)],
    )
    assert "expected range" in matched

    slow = netspeed.assess_path(
        {"iface": "en14", "mbps": 2500, "nic_mbps": 2500},
        {"iface": "enp44s0u2", "mbps": 2500, "nic_mbps": 2500, "partner_mbps": 2500},
        [_tcp(940)],
    )
    assert "closer to Gigabit" in slow


def test_summary_lists_device_link_and_results():
    local = {"iface": "en14", "mbps": 5000, "nic_mbps": 10000, "detail": "5000Base-T"}
    remote = {"iface": "enp44s0u2", "mbps": 2500, "nic_mbps": 2500, "partner_mbps": 2500}
    reports = [
        {
            "name": "192.168.15.57",
            "local": local,
            "remote": remote,
            "results": ["TCP push:  2.32 Gbps    290 MB/s    256 MB in 0.88 s"],
            "measurements": [_tcp(2320)],
        },
        {
            "name": "workstation (172.25.250.10)",
            "local": local,
            "remote": {},
            "results": ["FAILED: connection refused"],
            "measurements": [],
        },
    ]
    text = "\n".join(netspeed.format_stdout_summary(local, reports))
    assert "RESULTS SUMMARY" in text
    assert "Executive summary" in text
    assert "192.168.15.57" in text
    assert "workstation (172.25.250.10)" in text
    assert "TCP:" in text
    assert "2.5 Gbps negotiated" in text
    assert "Per-host transfer lines above" in text
    detail = "\n".join(netspeed.host_block(reports[0]))
    assert "TCP push:" in detail
    assert "expected range" in detail


def test_report_file_is_the_neat_summary(tmp_path):
    stamp = datetime(2026, 12, 17, 13, 49)
    local = {"iface": "en14", "mbps": 5000, "nic_mbps": 10000, "detail": "5000Base-T"}
    remote = {"iface": "enp44s0u2", "mbps": 2500, "nic_mbps": 2500, "partner_mbps": 2500}
    reports = [
        {
            "name": "192.168.15.57",
            "local": local,
            "remote": remote,
            "results": ["TCP push:  2.32 Gbps    290 MB/s    256 MB in 0.88 s"],
            "measurements": [_tcp(2320)],
        }
    ]
    body = netspeed.render_report(local, reports, stamp)
    assert body.startswith("Executive summary\n")
    assert "netspeed report\n2026-12-17 13:49" in body
    assert "Report:" not in body
    assert "NIC: en14  10 Gbps capable" in body
    assert "Link: 5 Gbps negotiated (5000Base-T)" in body
    assert "192.168.15.57" in body
    assert "expected range" in body
    path = tmp_path / "lab.txt"
    netspeed.write_report(path, body)
    assert path.read_text(encoding="utf-8") == body


def test_report_path_uses_output_or_timestamp(tmp_path):
    stamp = datetime(2026, 12, 17, 13, 36, 0)
    chosen = netspeed.Settings(output=str(tmp_path / "mine.txt"))
    assert netspeed.report_path(chosen, stamp) == tmp_path / "mine.txt"
    folder = netspeed.Settings(output=str(tmp_path))
    placed = netspeed.report_path(folder, stamp)
    assert placed.parent == tmp_path
    assert placed.name == "netspeed-20261217-133600.txt"
    default = netspeed.report_path(netspeed.Settings(), stamp)
    assert default.name == "netspeed-20261217-133600.txt"


def test_link_speed_labels_and_expected_hint():
    assert netspeed.format_link_mbps(100) == "100 Mbps"
    assert netspeed.format_link_mbps(1000) == "1 Gbps"
    assert netspeed.format_link_mbps(2500) == "2.5 Gbps"
    assert netspeed.format_link_mbps(5000) == "5 Gbps"
    assert netspeed.format_link_mbps(10000) == "10 Gbps"
    assert netspeed.format_link({"iface": "en0", "mbps": 1000, "detail": "1000baseT"}) == (
        "en0  1 Gbps (1000baseT)"
    )
    assert netspeed.format_link(
        {"iface": "ens3", "mbps": None, "detail": "unknown (virtual NIC)"}
    ) == "ens3  unknown (virtual NIC)"
    assert netspeed.expected_hint(1000) == "about 112–118 MB/s for Gigabit"
    assert netspeed.expected_hint(None) is None
    assert netspeed.slow_note(
        1000,
        {"proto": "tcp", "direction": "push", "bytes": 10_000_000, "seconds": 1},
    )
    assert (
        netspeed.slow_note(
            1000,
            {"proto": "tcp", "direction": "push", "bytes": 100_000_000, "seconds": 1},
        )
        is None
    )


def test_mcast_as_hostname_is_rejected():
    settings = netspeed.Settings(hosts=["foundation5", "mcast"])
    with pytest.raises(SystemExit):
        netspeed.reject_mcast_as_hostname(settings)


def test_executive_summary_marks_switch_multicast_fail():
    local = {"iface": "br0", "mbps": 1000, "nic_mbps": 1000, "partner_mbps": 1000}
    remote = {"iface": "br0", "mbps": 1000, "nic_mbps": 1000, "partner_mbps": 1000}
    measurements = [
        {
            "proto": "udp",
            "direction": "pull",
            "bytes": 64_000_000,
            "seconds": 0.6,
            "sent_bytes": 64_000_000,
            "sent_seconds": 0.6,
            "loss_pct": 0,
        }
    ]
    reports = [
        {
            "name": "foundation5 (172.25.254.5)",
            "ok": True,
            "local": local,
            "remote": remote,
            "measurements": measurements,
            "results": [],
        }
    ]
    mcast = netspeed.McastSettings()
    mcast_result = {
        "bytes": 64_000_000,
        "seconds": 5.0,
        "receivers_ok": 1,
        "receivers_total": 1,
        "assessment": "",
    }
    rows = netspeed.build_summary_rows(local, reports, mcast_result, mcast)
    path_row = [row for row in rows if row.system == "Multicast path"][0]
    assert path_row.multicast.status == "FAIL"
    lines = netspeed.executive_summary_lines(
        local, reports, datetime(2026, 12, 19, 12, 0), mcast_result, mcast
    )
    assert "Executive summary" in lines[0]
    assert any("Overall:" in line for line in lines)


def test_link_speed_caption_includes_nic_and_expected():
    info = {
        "iface": "br0",
        "mbps": 1000,
        "nic_mbps": 1000,
        "partner_mbps": 1000,
        "detail": "bridge via enp0",
    }
    cap = netspeed.link_speed_caption(info)
    assert "NIC 1 Gbps" in cap
    assert "1 Gbps negotiated" in cap
    assert "112–118 MB/s" in cap


def test_assess_link_warn_when_nic_faster_than_negotiated_link():
    info = {"iface": "enp1", "mbps": 1000, "nic_mbps": 10000, "partner_mbps": 10000}
    verdict = netspeed.assess_link_verdict(info)
    assert verdict.status == "WARN"
    assert "cable" in verdict.detail.lower() or "switch" in verdict.detail.lower()


def test_mcast_assessment_flags_switch_when_unicast_is_fast():
    mcast = netspeed.McastSettings()
    text = netspeed.assess_mcast_simulation(
        88_000_000,
        mcast,
        1000,
        900_000_000,
    )
    assert "storm control" in text or "multicast" in text
    matched = netspeed.assess_mcast_simulation(700_000_000, mcast, 1000, 900_000_000)
    assert "reasonable" in matched or "max-bitrate" in matched


def test_mcast_format_and_bitrate_parse():
    assert netspeed.parse_udpcast_bitrate("800m") == 800_000_000
    result = {
        "bytes": 64_000_000,
        "seconds": 5.8,
        "receivers_ok": 9,
        "receivers_total": 9,
    }
    line = netspeed.format_mcast_result(result)
    assert "Multicast:" in line
    assert "receivers 9/9" in line


def test_size_bandwidth_and_limits():
    assert netspeed.parse_size("256M") == 256_000_000
    assert netspeed.parse_size("1GB") == 1_000_000_000
    assert netspeed.parse_size("1KiB") == 1024
    assert netspeed.parse_bandwidth("1G") == 1_000_000_000
    assert netspeed.parse_bandwidth("100Mbps") == 100_000_000
    with pytest.raises(ValueError):
        netspeed.parse_size("0")
    with pytest.raises(ValueError):
        netspeed.parse_bool("maybe", "strict_host_keys")
    settings = netspeed.Settings(size=1_000_000_000, seconds=10)
    assert netspeed.transfer_limits(settings) == (0, 10)
    assert netspeed.transfer_limits(netspeed.Settings(size=256_000_000, seconds=0)) == (
        256_000_000,
        0,
    )
    assert netspeed.loss_pct(100, 99) == 1
    assert netspeed.choose_bandwidth({"mbps": 10000}, {"mbps": 1000}, None) == 1_000_000_000
    assert netspeed.choose_bandwidth({"mbps": None}, {"mbps": None}, None) == 1_000_000_000
    assert netspeed.choose_bandwidth({"mbps": 1000}, {"mbps": 1000}, 5_000_000_000) == 5_000_000_000


def test_nic_parsers():
    assert netspeed.interpret_speed("1000") == 1000
    assert netspeed.interpret_speed("-1") is None
    assert netspeed.interpret_speed("65535") is None
    assert netspeed.interpret_speed("Unknown!") is None
    assert netspeed.parse_ethtool_speed("Speed: 2500Mb/s\n") == 2500
    assert netspeed.parse_ethtool_speed("Speed: Unknown!\n") is None
    assert netspeed.parse_route_dev("172.25.250.9 dev br0 src 172.25.254.254 uid 0") == "br0"
    assert netspeed.resolve_ipv4("172.25.254.5") == "172.25.254.5"
    assert netspeed.route_lookup_target("foundation5") in ("foundation5", "172.25.254.5")
    assert netspeed.parse_darwin_iface("  interface: en0\n") == "en0"
    assert netspeed.parse_ifconfig_media("\tmedia: autoselect\n\tstatus: active\n") == (None, None)
    gigabit = "\tmedia: autoselect (1000baseT <full-duplex>)\n"
    assert netspeed.parse_ifconfig_media(gigabit) == (1000, "1000baseT")
    ten = "\tmedia: autoselect (10Gbase-T <full-duplex>)\n"
    assert netspeed.parse_ifconfig_media(ten) == (10000, "10Gbase-T")
    assert netspeed.resolve_speed(None, [("enp1s0", 1000), ("enp2s0", 10000)]) == (
        1000,
        "bridge via enp1s0,enp2s0",
    )
    # br0 sysfs/ethtool may claim 10G; classroom link speed comes from physical bridge members.
    assert netspeed.resolve_speed(10000, [("usb0", 1000)]) == (10000, None)
    assert netspeed.resolve_speed(None, [("usb0", 1000)]) == (1000, "bridge via usb0")
    assert netspeed.resolve_speed(1000, [("enp1s0", 100)]) == (1000, None)
    assert netspeed.unknown_detail("virtio_net", "ens3") == "unknown (virtual NIC)"
    assert netspeed.unknown_detail("igb", "eth0") == "unknown"
    packet = netspeed.build_udp(3, 2800, b"abc")
    assert netspeed.parse_udp(packet) == (3, 2800, b"abc")
    assert netspeed.parse_udp(b"nope") is None


def test_help_has_examples_and_speed_table():
    text = netspeed.build_parser().format_help()
    assert "python3 netspeed.py workstation servera" in text
    assert "--strict-host-keys" in text
    assert "strict_host_keys = no" in text
    assert "--time overrides --size" in text
    for row in netspeed.EXPECTED:
        assert row.name in text
        assert row.typical in text
        assert row.wire in text
        assert row.should in text


def test_config_precedence_and_discovery(tmp_path):
    home = tmp_path / "home"
    etc = tmp_path / "etc"
    cfg = home / ".config" / "network-tester" / "config"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        "\n".join(
            [
                "[ssh]",
                "user = student",
                "key = ~/lab_key",
                "strict_host_keys = yes",
                "",
                "[test]",
                "port = 19000",
                "size = 10M",
                "proto = tcp",
                "direction = push",
                "bandwidth = 500M",
                "",
            ]
        ),
        encoding="utf-8",
    )
    discovered = netspeed.load_settings([], home=home, etc_dir=etc)
    assert discovered.user == "student"
    assert discovered.strict_host_keys is True
    assert discovered.key == str(home / "lab_key")
    assert discovered.port == 19000
    assert discovered.size == 10_000_000
    assert discovered.proto == "tcp"
    assert discovered.bandwidth == 500_000_000
    assert discovered.config_path == str(cfg)

    overridden = netspeed.load_settings(
        ["--user", "root", "--no-strict-host-keys", "--proto", "udp", "hosta", "hostb"],
        home=home,
        etc_dir=etc,
    )
    assert overridden.user == "root"
    assert overridden.strict_host_keys is False
    assert overridden.proto == "udp"
    assert overridden.port == 19000
    assert overridden.hosts == ["hosta", "hostb"]

    forced = netspeed.load_settings(["--strict-host-keys", "hosta"], home=home, etc_dir=etc)
    assert forced.strict_host_keys is True

    defaults = netspeed.load_settings(["hosta"], home=tmp_path / "empty-home", etc_dir=tmp_path / "empty-etc")
    assert defaults.user == "root"
    assert defaults.strict_host_keys is False
    assert defaults.size == 256_000_000
    assert defaults.proto == "both"
    assert defaults.direction == "both"
    assert defaults.port == 18732

    missing = tmp_path / "missing.ini"
    with pytest.raises(SystemExit):
        netspeed.load_settings(["--config", str(missing)], home=home, etc_dir=etc)

    bad = tmp_path / "bad.ini"
    bad.write_text("[ssh]\nstrict_host_keys = maybe\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        netspeed.load_settings(["--config", str(bad)], home=home, etc_dir=etc)


def test_interactive_keeps_strict_host_key_default():
    settings = netspeed.Settings(user="lab", strict_host_keys=True, proto="both", direction="both")
    answers = iter(["workstation, servera", "", "", "", "", "", ""])
    netspeed.fill_interactive(settings, lambda _prompt: next(answers))
    assert settings.hosts == ["workstation", "servera"]
    assert settings.user == "lab"
    assert settings.key is None
    assert settings.strict_host_keys is True
    assert settings.proto == "both"
    assert settings.size == 256_000_000


def test_interactive_expands_tilde_key(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    key = tmp_path / ".ssh" / "gls_instructor_id_rsa2"
    key.parent.mkdir()
    key.write_text("key")
    settings = netspeed.Settings()
    answers = iter(
        ["192.168.15.57", "", "~/.ssh/gls_instructor_id_rsa2", "", "", "", "1000MB"]
    )
    netspeed.fill_interactive(settings, lambda _prompt: next(answers))
    assert settings.key == str(key)
    assert settings.size == 1_000_000_000
    netspeed.ensure_key(settings)
    assert settings.key == str(key)


def test_path_matches_keep_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "gls_instructor_id_rsa2").write_text("key")
    (ssh / "gls_other").write_text("key")
    matches = netspeed.path_matches("~/.ssh/gls")
    assert "~/.ssh/gls_instructor_id_rsa2" in matches
    assert "~/.ssh/gls_other" in matches
    assert netspeed.complete_path("~/.ssh/gls_instructor", 0) == "~/.ssh/gls_instructor_id_rsa2"
    assert netspeed.complete_path("~/.ssh/gls_instructor", 1) is None
    dirs = netspeed.path_matches("~/.ss")
    assert "~/.ssh/" in dirs


def _read_pty_until(fd: int, needle: bytes, timeout: float) -> bytes:
    data = b""
    deadline = time.time() + timeout
    while time.time() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if not ready:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        data += chunk
        if needle in data:
            return data
    return data


def test_key_prompt_tab_completes(tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    key = ssh / "gls_instructor_id_rsa2"
    key.write_text("key")
    script = (
        "import netspeed\n"
        "print('READY', flush=True)\n"
        "value = netspeed.prompt_key('')\n"
        "print('VALUE=' + str(value), flush=True)\n"
    )
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env["PYTHONUNBUFFERED"] = "1"
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
    )
    os.close(slave)
    try:
        buf = _read_pty_until(master, b"Tab completes", 5)
        assert b"Tab completes" in buf
        os.write(master, b"~/.ssh/gl\t")
        time.sleep(0.3)
        os.write(master, b"\n")
        buf += _read_pty_until(master, b"VALUE=", 5)
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        os.close(master)
    text = buf.decode(errors="replace")
    assert f"VALUE={key}" in text


def test_firewall_zone_follows_ssh_interface():
    connection = "192.168.12.174 54015 192.168.15.57 22"
    assert netspeed.parse_ssh_server_ip(connection) == "192.168.15.57"
    assert netspeed.parse_ssh_server_ip("") is None
    text = (
        "4: br0    inet 172.25.254.250/24 brd 172.25.254.255 scope global br0\n"
        "12: enp44s0u2    inet 192.168.15.57/22 brd 192.168.15.255 scope global enp44s0u2\n"
    )
    assert netspeed.parse_iface_for_ip(text, "192.168.15.57") == "enp44s0u2"
    assert netspeed.parse_iface_for_ip(text, "172.25.254.250") == "br0"
    assert netspeed.parse_iface_for_ip(text, "10.1.1.1") is None
    assert netspeed.firewall_port_args(18732, "tcp", "external") == [
        "firewall-cmd",
        "--zone",
        "external",
        "--add-port",
        "18732/tcp",
    ]
    assert netspeed.firewall_port_args(18732, "udp", None, remove=True) == [
        "firewall-cmd",
        "--remove-port",
        "18732/udp",
    ]


def test_ssh_options_and_remote_command():
    lab = netspeed.Settings(user="root", strict_host_keys=False)
    command = netspeed.ssh_command(lab, "workstation", "true")
    assert "StrictHostKeyChecking=no" in command
    assert "UserKnownHostsFile=/dev/null" in command
    assert "GlobalKnownHostsFile=/dev/null" in command
    assert "UpdateHostKeys=no" in command
    assert "LogLevel=ERROR" in command
    assert command[command.index("-l") + 1] == "root"
    assert "IdentitiesOnly=yes" not in command

    strict = netspeed.Settings(user="student", key="/tmp/id_ed25519", strict_host_keys=True)
    command = netspeed.ssh_command(strict, "servera", "true")
    assert "StrictHostKeyChecking=yes" in command
    assert "UserKnownHostsFile=/dev/null" not in command
    assert "UpdateHostKeys=no" not in command
    assert command[command.index("-i") + 1] == "/tmp/id_ed25519"
    assert "IdentitiesOnly=yes" in command
    assert netspeed.scp_target(strict, "fe80::1", "/tmp/netspeed.py").startswith("student@[fe80::1]:")

    start = netspeed.remote_start_command("ab12", 18732)
    assert "/tmp/netspeed-ab12.py" in start
    assert "--token ab12" in start
    assert "echo $!" in start
    assert "</dev/null" in start
    with pytest.raises(netspeed.TransferError):
        netspeed.remote_start_command("ab12;rm -rf /", 18732)
    cleanup = netspeed.remote_cleanup_command("ab12")
    assert "kill -9" in cleanup
    assert "/tmp/netspeed-ab12.py" in cleanup


def _start_server(token):
    holder = {}
    ready = threading.Event()
    errors = []

    def run():
        try:
            netspeed.serve(
                "127.0.0.1",
                0,
                token,
                idle=8,
                manage_firewall=False,
                ready=ready,
                holder=holder,
            )
        except Exception as exc:
            errors.append(exc)
            ready.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(5)
    if errors:
        raise errors[0]
    assert "port" in holder
    return holder["port"], thread


def test_tcp_push_and_pull_on_localhost():
    port, thread = _start_server("tcp-secret")
    session = netspeed.Session.connect("127.0.0.1", port, 5)
    try:
        link = session.hello("tcp-secret")
        assert "iface" in link
        for direction in ("push", "pull"):
            result = session.transfer("tcp", direction, 300_000, 0, 0)
            assert result["bytes"] == 300_000
            assert result["incomplete"] is False
        session.bye()
    finally:
        session.close()
    thread.join(5)
    assert not thread.is_alive()


def test_udp_datagram_size_and_pace():
    assert netspeed.udp_datagram_size(100_000_000) == netspeed.UDP_MIN_DATAGRAM
    mid = netspeed.udp_datagram_size(1_000_000_000)
    assert netspeed.UDP_MIN_DATAGRAM < mid < netspeed.UDP_MAX_DATAGRAM
    assert netspeed.udp_datagram_size(2_500_000_000) == netspeed.UDP_MAX_DATAGRAM
    assert netspeed.udp_datagram_size(10_000_000_000) == netspeed.UDP_MAX_DATAGRAM
    assert netspeed.udp_pace_bps(100_000_000) == 90_000_000
    capped = netspeed.udp_pace_bps(2_500_000_000)
    assert capped == netspeed.udp_pace_bps(10_000_000_000)
    assert capped <= netspeed.UDP_MAX_PPS * netspeed.UDP_MAX_DATAGRAM * 8


class _DatagramSock:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append(bytes(data))


def test_fast_link_sends_large_udp_datagrams():
    sock = _DatagramSock()
    sent, packets, _elapsed = netspeed.send_udp_stream(
        sock, ("127.0.0.1", 9), 100_000, 0, 2_500_000_000
    )
    assert sent == 100_000
    assert packets < 20
    assert len(sock.sent[0]) - netspeed.UDP_HDR.size == netspeed.UDP_MAX_DATAGRAM


def test_udp_push_and_pull_on_localhost():
    port, thread = _start_server("udp-secret")
    session = netspeed.Session.connect("127.0.0.1", port, 5)
    try:
        session.hello("udp-secret")
        for direction in ("push", "pull"):
            result = session.transfer("udp", direction, 20_000, 0, 1_000_000_000)
            assert result["bytes"] == 20_000
            assert result["loss_pct"] == 0
            assert result["incomplete"] is False
        session.bye()
    finally:
        session.close()
    thread.join(5)
    assert not thread.is_alive()


def test_bad_token_is_rejected():
    port, thread = _start_server("expected")
    session = netspeed.Session.connect("127.0.0.1", port, 5)
    try:
        with pytest.raises(netspeed.TransferError, match="bad token"):
            session.hello("wrong-token")
    finally:
        session.close()
    thread.join(5)
    assert not thread.is_alive()
