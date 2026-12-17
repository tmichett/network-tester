# netspeed design

`netspeed.py` is one Python 3 standard-library script. A controller on foundation0 or a Mac copies it to each Linux target, measures link speed, and runs a real file transfer over direct TCP and UDP.

## Controller

- Positional hosts are tested one at a time.
- On foundation0 the SSH user defaults to `root` and OpenSSH uses its default keys.
- `--user` and `--key` set the login for a run. The key must authenticate without a password prompt.
- Config search order is `--config`, then `~/.config/network-tester/config`, then `/etc/network-tester/config`. The file is INI. A flag wins over the file. The file wins over the built-in default.
- `[ssh]` holds `user`, `key`, and `strict_host_keys` (`yes` or `no`).
- `strict_host_keys` defaults to `no`. SSH then sets `StrictHostKeyChecking=no`, `UserKnownHostsFile=/dev/null`, `GlobalKnownHostsFile=/dev/null`, `UpdateHostKeys=no`, and `LogLevel=ERROR`.
- `strict_host_keys = yes`, or `--strict-host-keys`, uses normal known-hosts checking. `--no-strict-host-keys` forces the lab behavior for one run.
- With no hosts, a terminal prompts for hosts, user, key, strict host keys, protocol, direction, and size. The prompts show the config or built-in defaults. The key prompt expands `~` and completes paths with Tab.
- With no hosts and no terminal, the script exits with an error.
- Windows exits with an unsupported message. The controller is Linux or macOS. Targets are Linux.

## Transfer

- Default port is `18732` for TCP and UDP.
- Default size is `256M` decimal bytes (256,000,000). `--time` seconds overrides `--size`.
- `--proto` is `tcp`, `udp`, or `both` (default `both`). `--direction` is `push`, `pull`, or `both` (default `both`). Push sends from the controller to the target.
- The listener accepts one TCP control connection and requires a one-time token passed over SSH. Control messages are newline-delimited JSON. TCP file bytes use length-prefixed frames. The receiver writes them to a temporary file and deletes it after the timed result.
- UDP is paced at about 90% of `--bandwidth` (decimal bits; `1G` is 1 Gbps), and that pace is capped near 2.2 Gbps so one Python process can read every datagram. The default bandwidth is the slower detected link speed, or 1 Gbps when both ends are unknown. Datagrams grow from 1472 bytes up to 8192 bytes as the pace rises. On a 1500-byte path the larger ones fragment. Dropped datagrams stay dropped. The report includes send rate, received rate, and loss percent. Loss of 10% or more is marked as an incomplete file.
- When firewalld is running, the listener opens the test port for TCP and UDP on the zone of the interface that accepted the SSH session, then removes those runtime rules on exit, including after SIGTERM. A foundation host often keeps that NIC in the external zone while the default zone is trusted, so opening only the default zone leaves the test port closed.
- The remote copy, log, and pid file live under `/tmp/netspeed-<token>.*` and are removed after the test.
- One failed host is reported. The run continues and exits `1` if any host failed. Usage errors exit `2`.

## Link speed and the report

- Linux uses `ip route get` and `/sys/class/net/<iface>/speed`, then `ethtool` when sysfs has no speed. A bridge with no speed of its own reports the slowest slave that has one.
- A missing or nonsense speed (`<= 0` or `>= 65535`) prints `unknown`. Virtual drivers and `vnet`/`virbr`/`tap`/`tun`/`veth` names print `unknown (virtual NIC)`.
- macOS uses `route -n get` and `ifconfig -m`. The active media is the negotiated link. The fastest supported media is what the NIC can do.
- Linux reads the negotiated speed from sysfs, then ethtool. ethtool's supported link modes are the NIC's capability. Link partner advertised modes are the switch or far adapter.
- Rates are decimal: 1 MB/s = 1,000,000 bytes/s. The report prints Mbps or Gbps and MB/s or GB/s.
- The run writes `netspeed-YYYYMMDD-HHMMSS.txt` in the current directory. `--output` sets the file, or a directory for the timestamped name. `[test] output` does the same when the flag is absent. The file is the neat summary: NIC capability, negotiated link, partner advertisement when known, test results, and a short note on whether those agree or a cable or switch is the likely limit. The screen prints the file path. The file does not include that path.
- When the slower known link speed is 100, 1000, 2500, 5000, or 10000 Mbps, the report names the matching expected range. A result under half of that range's low end adds a note.
- `--help` prints examples, the config, and this table:

| NIC | Link speed | Wire capacity | Should see | Typical file transfer |
| --- | --- | --- | --- | --- |
| Fast Ethernet | 100 Mbps | 12.5 MB/s | ~95 Mbps | 11–12 MB/s |
| Gigabit | 1 Gbps | 125 MB/s | ~940 Mbps | 112–118 MB/s |
| 2.5 Gigabit | 2.5 Gbps | 312.5 MB/s | ~2.35 Gbps | 280–295 MB/s |
| 5 Gigabit | 5 Gbps | 625 MB/s | ~4.7 Gbps | 560–590 MB/s |
| 10 Gigabit | 10 Gbps | 1.25 GB/s | ~9.4 Gbps | 1.10–1.18 GB/s |

Wire capacity is the link rate divided by 8. "Should see" is about 94.9% of the link rate, the TCP payload ceiling on a 1500-byte MTU.

## Tests

`uv run pytest` covers formatting, the help table, config and flag precedence, SSH option construction, link-speed parsing, and localhost TCP and UDP push and pull. Those tests do not SSH.
