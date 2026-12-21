# Proxmox to NetBox Sync

Synchronises all QEMU VMs and LXC containers from a Proxmox cluster into NetBox, including interfaces, MAC addresses, and IP addresses.

## What it syncs

| Data | Source | NetBox destination |
|------|--------|--------------------|
| VMs & containers | Proxmox QEMU + LXC | `virtualization.virtual_machines` |
| Network interfaces | Proxmox VM config (`net0`, `net1`, …) correlated with guest agent by MAC | `virtualization.interfaces` |
| MAC addresses | Parsed from Proxmox net config | `dcim.mac_addresses` (NetBox 4.x) |
| IP addresses | QEMU guest agent / LXC interfaces API, matched to interfaces by MAC | `ipam.ip_addresses` |

## Features

- **Pagination support** — correctly handles NetBox's paginated API responses
- **MAC-based interface correlation** — IPs are assigned to the correct interface, and real guest interface names (eth0, ens18) are used instead of `net0`/`net1`
- **VM matching by Proxmox VMID** — stored in the NetBox VM comments, avoiding duplicates when VMs share names
- **Prune mode** — `--prune` deletes NetBox VMs that no longer exist in Proxmox
- **Configurable SSL verification** — enabled by default; set `VERIFY_SSL=false` for self-signed certs
- **Structured logging** — `--verbose` for debug output, `--log-file` to write logs to a file

## Setup

See [SETUP.md](SETUP.md) for detailed instructions on configuring Proxmox and NetBox, installing the guest agent, and setting up permissions.

## Requirements

```bash
pip install -r requirements.txt
```

- NetBox 4.x (MAC addresses are first-class objects, not interface fields)
- QEMU VMs need the **guest agent installed and running** for IP discovery and real interface names

## Configuration

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

```ini
# Required
PROXMOX_HOST=              # IP or hostname of your Proxmox node
PROXMOX_TOKEN_USER=netboxsync@pam  # user@realm of the API token owner
PROXMOX_TOKEN_ID=netbox-sync       # token ID
PROXMOX_TOKEN_SECRET=              # token secret (UUID)

NETBOX_URL=                # e.g. https://192.168.1.10
NETBOX_TOKEN=              # NetBox API token

# Optional
CLUSTER_NAME=              # NetBox cluster name (default: Proxmox-Cluster)
CLUSTER_TYPE_NAME=         # NetBox cluster type name (default: Proxmox)
VERIFY_SSL=true            # Set to "false" for self-signed certificates (unsafe!)
```

## Usage

From the `Proxmox-to-Netbox` folder:

```bash
venv/bin/python3 proxmox-netbox-sync.py
```

### Command-line options

```bash
--prune           Delete NetBox VMs that no longer exist in Proxmox
--verbose, -v     Enable debug logging
--log-file FILE   Write logs to FILE in addition to stdout
```

Examples:

```bash
# Standard sync
venv/bin/python3 proxmox-netbox-sync.py

# Sync and remove stale VMs
venv/bin/python3 proxmox-netbox-sync.py --prune

# Debug output
venv/bin/python3 proxmox-netbox-sync.py --verbose
```

## How it works

1. **Cluster** — ensures a `Proxmox-Cluster` cluster exists in NetBox
2. **VMs** — iterates every node, processes QEMU VMs and LXC containers; creates or updates the NetBox VM record with status, vCPUs, and memory. VMs are matched by Proxmox VMID (stored in comments), with name-matching as fallback for older records
3. **Interfaces** — syncs `net0`, `net1`, … entries from the Proxmox VM config, correlating them with guest agent interfaces by MAC address to use real interface names (e.g. `eth0` instead of `net0`)
4. **MAC addresses** — creates/updates `dcim.mac_addresses` objects linked to the interface and sets them as the primary MAC (NetBox 4.x model)
5. **IP addresses** — queries the QEMU guest agent or LXC interfaces API; skips loopback and link-local addresses; assigns each IP to the correct interface by matching MAC addresses
6. **Prune** (optional) — with `--prune`, deletes NetBox VMs whose Proxmox source no longer exists


## MAC address parsing

Proxmox uses different formats depending on VM type:

- **QEMU:** `virtio=BC:24:11:B0:A7:6A,bridge=vmbr0,firewall=1` — driver name is the key
- **LXC:** `name=eth0,bridge=vmbr0,hwaddr=BC:24:11:F9:F5:04,ip=dhcp` — `hwaddr` is the key
