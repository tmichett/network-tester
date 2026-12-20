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

The written report lists what each NIC can do, the speed the link negotiated, the test results, and whether those agree. A 2.5 Gbps NIC negotiated at 1 Gbps, or a transfer that only reaches gigabit on a faster link, is called out as a likely switch or cable limit. The screen prints the report path. The file does not. The default name is `netspeed-YYYYMMDD-HHMMSS.txt` in the current directory. `--output` names the file, or a directory for that name.

Targets need Python 3 and SSH. The controller runs on Linux or macOS. Development tests use uv:

```bash
uv sync --group dev
uv run pytest
```