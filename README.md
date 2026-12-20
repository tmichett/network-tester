# network-tester

`netspeed.py` measures the negotiated link speed and a real file transfer between this machine and one or more Linux hosts. It reports both the line rate (Mbps or Gbps) and the file rate (MB/s or GB/s).

The controller copies itself to each host over SSH, starts a short-lived listener, and removes the copy when the test finishes. TCP writes a temporary file on the receiver. UDP sends that file as datagrams and reports loss. Hosts are tested one at a time.

```bash
python3 netspeed.py --help
python3 netspeed.py mcast --help
```

On foundation0, with keys already loaded:

```bash
python3 netspeed.py workstation servera
```

## Multicast (`udp_pushcourse` / udpcast)

Multicast uses **udpcast** (`udp-sender` on foundation0, `udp-receiver` on each target). It is **not** built into the Python script. Run the sender on **foundation0** on `br0`.

There are **two** CLI forms. They are **not** interchangeable:

| Form | Example | What it does |
| --- | --- | --- |
| **`--mcast`** (option, with dashes) | `python3 netspeed.py --mcast foundation5` | Normal per-host **TCP/UDP** tests, then **one** udpcast push to **all** listed hosts |
| **`mcast`** (subcommand, no dashes) | `python3 netspeed.py mcast foundation5 --size 64M` | **Multicast only**; supports `--mcast-port`, `--mcast-bitrate`, `--mcast-interface`, etc. |

Wrong: `python3 netspeed.py foundation5 mcast` — `mcast` is not a hostname. The script rejects that with a short hint.

```bash
# Unicast per host, then multicast to everyone listed
python3 netspeed.py --mcast foundation1 foundation2 foundation3

# Multicast only (common quick check)
python3 netspeed.py mcast foundation5 --size 64M
```

Default udpcast **portbase 9900** (UCF `udp_pushcourse` uses **9000**).

When unicast UDP looks fine (~900 Mbps) but multicast is ~100 Mbps, the report calls out **managed-switch multicast storm control / IGMP** rather than a bad cable. See `python3 netspeed.py --help` for the expected-speed table by link type.

## Reports and executive summary

Every test run produces:

| Artifact | Description |
| --- | --- |
| **`netspeed-YYYYMMDD-HHMMSS.txt`** | Full detail: NIC, negotiated link, each transfer, narrative conclusions |
| **`netspeed-YYYYMMDD-HHMMSS.html`** | Same data with a **color-coded executive summary** at the top |

The **executive summary** lists each system (local controller, each remote host, and a **Multicast path** row when udpcast ran) with **OK / WARN / FAIL** for:

- **Link** — NIC capability, negotiated speed, partner advertised speed, **expected** throughput for that link (e.g. Gigabit → about 112–118 MB/s)
- **TCP** and **UDP** — measured rate vs expected
- **Multicast** — measured rate vs sender `--max-bitrate`; **FAIL** when unicast is fast and multicast is ~Fast Ethernet class (typical managed-switch throttle pattern)

On the terminal, live per-host lines print as tests run. When finished, a **`RESULTS SUMMARY`** banner repeats the executive recap (without duplicating every transfer line). Paths to the `.txt` and `.html` files print last.

```bash
# Default: reports in the current directory
python3 netspeed.py --mcast foundation5 --size 64M

# Write under a dedicated folder
mkdir -p ~/netspeed-reports
python3 netspeed.py --mcast foundation5 --output ~/netspeed-reports
```

`--output` can be a **file path** or a **directory** (timestamped names are used in a directory).

## Viewing HTML reports

**Open one report in your default browser** (on a machine with a desktop):

```bash
python3 netspeed.py view netspeed-20261219-120000.html
# or pass the .txt path — the sibling .html is opened
```

**Serve a folder over HTTP** so you can browse from another PC (e.g. foundation0 at `http://192.168.x.x:8080/`):

```bash
# Standalone server (bind 0.0.0.0 so the LAN can connect)
python3 netspeed.py http ~/netspeed-reports --port 8080 --bind 0.0.0.0

# Or run tests, write reports, then serve until Ctrl+C
python3 netspeed.py --mcast foundation5 --size 64M --http
python3 netspeed.py --mcast foundation5 --http 8080   # same; 8080 is the default with --http
```

`--http-bind` changes the listen address (default `0.0.0.0`). The server lists browser URLs and a **Latest** link to the HTML report from that run.

Subcommands (not run during a normal test):

| Command | Purpose |
| --- | --- |
| `netspeed.py view REPORT.html` | Open HTML report locally |
| `netspeed.py http [DIR]` | Serve report directory (`--port`, `--bind`) |
| `netspeed.py serve` | Internal remote listener (started via SSH by the controller) |

## Config and SSH

From a Mac, pass the SSH user and key, or put them in the config file:

```bash
python3 netspeed.py --user root --key ~/.ssh/lab_ed25519 172.25.250.10
```

```bash
mkdir -p ~/.config/network-tester
cp config.example.ini ~/.config/network-tester/config
```

`strict_host_keys` defaults to `no`, so a rebuilt student VM does not fail on a changed host key. Set it to `yes` in the config file, or pass `--strict-host-keys`, when you want normal `known_hosts` checking.

With no hosts, in a terminal, the script prompts for the hosts, user, key, host-key mode, protocol, direction, and size.

## Development

Targets need Python 3 and SSH. The controller runs on Linux or macOS (multicast requires Linux on foundation0). Tests:

```bash
uv sync --group dev
uv run pytest
```

Design notes: `docs/superpowers/specs/2026-12-17-netspeed-design.md`.