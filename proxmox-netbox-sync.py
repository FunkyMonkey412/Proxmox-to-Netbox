#!/usr/bin/env python3
"""
Proxmox to NetBox Sync Script
Save as: /opt/scripts/proxmox-netbox-sync.py

Copy .env.example to .env and fill in your credentials before running.
"""

import argparse
import logging
import os
import re
import sys

import requests
import urllib3
from dotenv import load_dotenv
from proxmoxer import ProxmoxAPI
from requests.packages.urllib3.exceptions import InsecureRequestWarning

load_dotenv()

logger = logging.getLogger("proxmox-netbox-sync")

MAC_PATTERN = re.compile(r'^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$')

QEMU_NIC_TYPES = {
    'virtio', 'e1000', 'e1000-82540em', 'e1000-82544gc',
    'e1000-82545em', 'vmxnet3', 'rtl8139', 'ne2k_pci', 'pcnet'
}

# Populated by setup() from environment variables
PROXMOX_HOST = None
PROXMOX_TOKEN_USER = None
PROXMOX_TOKEN_ID = None
PROXMOX_TOKEN_SECRET = None
NETBOX_URL = None
NETBOX_TOKEN = None
CLUSTER_NAME = "Proxmox-Cluster"
CLUSTER_TYPE_NAME = "Proxmox"
VERIFY_SSL = True

proxmox = None
session = None

# Cache for NetBox objects to avoid repeated API calls
_NB_CACHE = {}


def setup():
    """Load configuration from environment and initialize API clients."""
    global PROXMOX_HOST, PROXMOX_TOKEN_USER, PROXMOX_TOKEN_ID, PROXMOX_TOKEN_SECRET
    global NETBOX_URL, NETBOX_TOKEN, CLUSTER_NAME, CLUSTER_TYPE_NAME, VERIFY_SSL
    global proxmox, session

    required = ["PROXMOX_HOST", "PROXMOX_TOKEN_USER", "PROXMOX_TOKEN_ID",
                "PROXMOX_TOKEN_SECRET", "NETBOX_URL", "NETBOX_TOKEN"]
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

    PROXMOX_HOST = os.environ["PROXMOX_HOST"]
    PROXMOX_TOKEN_USER = os.environ["PROXMOX_TOKEN_USER"]
    PROXMOX_TOKEN_ID = os.environ["PROXMOX_TOKEN_ID"]
    PROXMOX_TOKEN_SECRET = os.environ["PROXMOX_TOKEN_SECRET"]
    NETBOX_URL = os.environ["NETBOX_URL"]
    NETBOX_TOKEN = os.environ["NETBOX_TOKEN"]
    CLUSTER_NAME = os.getenv("CLUSTER_NAME", "Proxmox-Cluster")
    CLUSTER_TYPE_NAME = os.getenv("CLUSTER_TYPE_NAME", "Proxmox")
    VERIFY_SSL = os.getenv("VERIFY_SSL", "true").lower() not in ("false", "0", "no")

    if not VERIFY_SSL:
        requests.packages.urllib3.disable_warnings(InsecureRequestWarning)
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        logger.warning("SSL verification is DISABLED. This is unsafe for production use.")

    proxmox = ProxmoxAPI(
        PROXMOX_HOST,
        user=PROXMOX_TOKEN_USER,
        token_name=PROXMOX_TOKEN_ID,
        token_value=PROXMOX_TOKEN_SECRET,
        verify_ssl=VERIFY_SSL
    )

    session = requests.Session()
    session.verify = VERIFY_SSL


def get_nb_cache(key, fetch_func):
    """Get from cache or fetch and cache."""
    if key not in _NB_CACHE:
        _NB_CACHE[key] = fetch_func()
    return _NB_CACHE[key]


def nb_api(method, endpoint, data=None, params=None):
    """Raw API request to NetBox. Follows pagination for GET requests."""
    url = f"{NETBOX_URL}/api/{endpoint}/"
    headers = {"Authorization": f"Token {NETBOX_TOKEN}", "Content-Type": "application/json"}

    if method == 'GET':
        response = session.get(url, headers=headers, params=params, verify=VERIFY_SSL)
        response.raise_for_status()
        result = response.json() if response.content else None
        # Follow pagination: accumulate all pages into a single results list
        if isinstance(result, dict) and 'results' in result and result.get('next'):
            all_results = list(result['results'])
            next_url = result['next']
            while next_url:
                next_resp = session.get(next_url, headers=headers, verify=VERIFY_SSL)
                next_resp.raise_for_status()
                next_data = next_resp.json()
                all_results.extend(next_data.get('results', []))
                next_url = next_data.get('next')
            result['results'] = all_results
            result['next'] = None
        return result
    elif method == 'POST':
        response = session.post(url, headers=headers, json=data, verify=VERIFY_SSL)
    elif method == 'PATCH':
        obj_id = data.get('id') if data and isinstance(data, dict) else None
        if obj_id and '{' not in endpoint and '/' not in endpoint.split('/')[-1]:
            url = f"{NETBOX_URL}/api/{endpoint}/{obj_id}/"
        response = session.patch(url, headers=headers, json=data, verify=VERIFY_SSL)
    elif method == 'DELETE':
        obj_id = data.get('id') if data and isinstance(data, dict) else None
        if obj_id:
            url = f"{NETBOX_URL}/api/{endpoint}/{obj_id}/"
        response = session.delete(url, headers=headers, verify=VERIFY_SSL)
    else:
        raise ValueError(f"Unsupported method: {method}")

    response.raise_for_status()
    return response.json() if response.content else None


def parse_mac_from_config(config_value, vm_type='qemu'):
    """Extract MAC address from a Proxmox network config string.

    QEMU format: virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0,...
    LXC format:  name=eth0,hwaddr=AA:BB:CC:DD:EE:FF,bridge=vmbr0,...
    """
    for part in config_value.split(','):
        if '=' not in part:
            continue
        k, v = part.split('=', 1)
        k, v = k.strip(), v.strip()
        if vm_type == 'qemu' and k in QEMU_NIC_TYPES and MAC_PATTERN.match(v):
            return v
        if k in ('hwaddr', 'macaddr') and MAC_PATTERN.match(v):
            return v
    return None


def get_or_create_cluster():
    """Get or create cluster in NetBox"""
    all_clusters = nb_api('GET', 'virtualization/clusters')
    matching = [c for c in all_clusters.get('results', []) if c.get('name') == CLUSTER_NAME]
    if matching:
        cluster = matching[0]
        logger.info(f"Found existing cluster: {CLUSTER_NAME}")
        return cluster

    # Create cluster type if needed
    cluster_type_slug = CLUSTER_TYPE_NAME.lower().replace(" ", "-")
    all_types = nb_api('GET', 'virtualization/cluster-types')
    matching_types = [t for t in all_types.get('results', []) if t.get('name') == CLUSTER_TYPE_NAME]

    if matching_types:
        cluster_type = matching_types[0]
        logger.info(f"Found existing cluster type: {CLUSTER_TYPE_NAME}")
    else:
        logger.info(f"Creating cluster type: {CLUSTER_TYPE_NAME}")
        cluster_type = nb_api('POST', 'virtualization/cluster-types', data={
            'name': CLUSTER_TYPE_NAME,
            'slug': cluster_type_slug
        })

    # Create cluster
    logger.info(f"Creating cluster: {CLUSTER_NAME}")
    cluster = nb_api('POST', 'virtualization/clusters', data={
        'name': CLUSTER_NAME,
        'type': cluster_type['id']
    })
    return cluster


def get_vm_ip_addresses(node_name, vm_id, vm_type='qemu'):
    """Get IP addresses from VM using QEMU guest agent or LXC.

    Returns list of dicts with 'address', 'interface' (guest name), and 'mac'.
    """
    ip_addresses = []

    try:
        if vm_type == 'qemu':
            network_data = proxmox.nodes(node_name).qemu(vm_id).agent.get('network-get-interfaces')

            if network_data and 'result' in network_data:
                for interface in network_data['result']:
                    if 'ip-addresses' in interface:
                        for ip_info in interface['ip-addresses']:
                            ip_address = ip_info.get('ip-address')
                            ip_type = ip_info.get('ip-address-type')
                            if not ip_address:
                                continue
                            if ip_address.startswith('127.') or ip_address == '::1':
                                continue
                            if ip_address.startswith('169.254.') or ip_address.startswith('fe80:'):
                                continue
                            if interface.get('name', '').startswith('lo'):
                                continue
                            prefix = ip_info.get('prefix', 24 if ip_type == 'ipv4' else 64)
                            ip_addresses.append({
                                'address': f"{ip_address}/{prefix}",
                                'interface': interface.get('name', 'unknown'),
                                'mac': interface.get('hardware-address', '')
                            })

        elif vm_type == 'lxc':
            network_data = proxmox.nodes(node_name).lxc(vm_id).interfaces.get()
            for interface in network_data:
                if interface.get('name', '').startswith('lo'):
                    continue
                if 'inet' in interface:
                    ip = interface['inet'].split('/')[0]
                    if not ip.startswith('127.') and not ip.startswith('169.254.'):
                        ip_addresses.append({
                            'address': interface['inet'],
                            'interface': interface.get('name', 'eth0'),
                            'mac': interface.get('hardware-address', '')
                        })
                if 'inet6' in interface:
                    ip = interface['inet6'].split('/')[0]
                    if ip != '::1' and not ip.startswith('fe80:'):
                        ip_addresses.append({
                            'address': interface['inet6'],
                            'interface': interface.get('name', 'eth0'),
                            'mac': interface.get('hardware-address', '')
                        })
    except requests.exceptions.HTTPError as e:
        # Guest agent not running, VM offline, or no permission — expected cases
        if e.response is not None and e.response.status_code in (500, 501, 403):
            logger.info(f"IP discovery skipped for {vm_type} {vm_id} (status {e.response.status_code})")
        else:
            logger.warning(f"IP discovery error for {vm_type} {vm_id}: {e}")
    except Exception as e:
        logger.warning(f"Unexpected error in IP discovery for {vm_type} {vm_id}: {e}")

    return ip_addresses


def sync_vms(prune=False):
    """Sync all VMs from Proxmox to NetBox"""
    try:
        cluster = get_or_create_cluster()
    except Exception as e:
        logger.error(f"Could not get/create cluster in NetBox: {e}")
        return

    seen_vms = set()  # (node, vmid) tuples for prune

    for node in proxmox.nodes.get():
        node_name = node['node']
        logger.info(f"Processing node: {node_name}")

        # Process QEMU VMs
        try:
            vms = proxmox.nodes(node_name).qemu.get()
        except Exception as e:
            logger.error(f"Could not get VMs from {node_name}: {e}")
            vms = []

        for vm in vms:
            seen_vms.add((node_name, vm['vmid']))
            try:
                process_vm(node_name, vm, cluster, 'qemu')
            except Exception as e:
                logger.error(f"Error processing VM {vm.get('name', 'unknown')}: {e}")

        # Process LXC Containers
        try:
            containers = proxmox.nodes(node_name).lxc.get()
        except Exception as e:
            logger.error(f"Could not get containers from {node_name}: {e}")
            containers = []

        for container in containers:
            seen_vms.add((node_name, container['vmid']))
            try:
                process_vm(node_name, container, cluster, 'lxc')
            except Exception as e:
                logger.error(f"Error processing container {container.get('name', 'unknown')}: {e}")

    if prune:
        prune_stale_vms(cluster, seen_vms)


def prune_stale_vms(cluster, seen_vms):
    """Delete NetBox VMs whose Proxmox source no longer exists."""
    logger.info("Prune mode: checking for stale VMs in NetBox...")
    all_vms = nb_api('GET', 'virtualization/virtual-machines', params={'cluster_id': cluster['id']})
    for v in all_vms.get('results', []):
        comments = v.get('comments', '') or ''
        m = re.search(r'Proxmox (?:VM|Container) ID: (\d+)', comments)
        n = re.search(r'Node: (\S+)', comments)
        if not m or not n:
            continue  # Not a Proxmox-synced VM, skip
        vmid = int(m.group(1))
        node = n.group(1)
        if (node, vmid) not in seen_vms:
            logger.warning(f"Pruning stale VM: {v.get('name')} (Proxmox {node}/{vmid})")
            nb_api('DELETE', 'virtualization/virtual-machines', data={'id': v['id']})


def process_vm(node_name, vm, cluster, vm_type='qemu'):
    """Process a single VM or container"""
    vm_name = vm['name']
    vm_id = vm['vmid']
    status = 'active' if vm['status'] == 'running' else 'offline'

    type_label = "Container" if vm_type == 'lxc' else "VM"
    logger.info(f"  Processing {type_label}: {vm_name} (ID: {vm_id})")

    try:
        if vm_type == 'qemu':
            vm_config = proxmox.nodes(node_name).qemu(vm_id).config.get()
        else:
            vm_config = proxmox.nodes(node_name).lxc(vm_id).config.get()
    except Exception as e:
        logger.error(f"    Could not get config for {vm_name}: {e}")
        return

    if vm_type == 'qemu':
        vcpus = vm_config.get('cores', 1) * vm_config.get('sockets', 1)
        memory = vm_config.get('memory', 0)
    else:
        vcpus = vm_config.get('cores', 1)
        memory = vm_config.get('memory', 0)

    # Fetch all VMs from cache and match by Proxmox VMID (stored in comments)
    all_vms = get_nb_cache('all_vms', lambda: nb_api('GET', 'virtualization/virtual-machines'))
    existing_vm = None
    for v in all_vms.get('results', []):
        comments = v.get('comments', '') or ''
        m = re.search(r'Proxmox (?:VM|Container) ID: (\d+)', comments)
        if m and int(m.group(1)) == vm_id:
            existing_vm = v
            break
    # Fallback: match by name for records created before VMID tracking
    if not existing_vm:
        matching_vms = [v for v in all_vms.get('results', []) if v.get('name') == vm_name]
        existing_vm = matching_vms[0] if matching_vms else None

    vm_data = {
        'name': vm_name,
        'cluster': cluster['id'],
        'status': status,
        'vcpus': vcpus,
        'memory': memory,
        'comments': f'Proxmox {type_label} ID: {vm_id}\nNode: {node_name}\nType: {vm_type}'
    }

    try:
        if existing_vm:
            nb_api('PATCH', 'virtualization/virtual-machines', data=dict(vm_data, id=existing_vm['id']))
            existing_vm.update(vm_data)
            logger.info(f"    ✓ Updated {type_label}: {vm_name}")
        else:
            existing_vm = nb_api('POST', 'virtualization/virtual-machines', data=vm_data)
            # Update cache so subsequent VMs in this run can find it
            all_vms['results'].append(existing_vm)
            logger.info(f"    ✓ Created {type_label}: {vm_name}")
    except Exception as e:
        logger.error(f"    ✗ Error with {type_label} {vm_name} (NetBox API): {e}")
        return

    sync_vm_interfaces(node_name, vm_id, vm_name, vm_type, status, existing_vm, vm_config)


def sync_vm_interfaces(node_name, vm_id, vm_name, vm_type='qemu', vm_status='offline', vm_obj=None, vm_config=None):
    """Sync VM network interfaces and IP addresses.

    Correlates Proxmox netX entries with guest agent interfaces by MAC address
    to use real interface names and assign IPs to the correct interface.
    """
    try:
        if vm_config is None:
            if vm_type == 'qemu':
                vm_config = proxmox.nodes(node_name).qemu(vm_id).config.get()
            else:
                vm_config = proxmox.nodes(node_name).lxc(vm_id).config.get()

        if not vm_obj:
            return

        ip_data = []
        # Build MAC -> guest interface name mapping from guest agent data
        mac_to_guest_name = {}
        if vm_status == 'active':
            ip_data = get_vm_ip_addresses(node_name, vm_id, vm_type)
            for ip_info in ip_data:
                mac = ip_info.get('mac', '').upper()
                guest_name = ip_info.get('interface', '')
                if mac and guest_name:
                    mac_to_guest_name[mac] = guest_name
            if ip_data:
                logger.info(f"      Found {len(ip_data)} IP address(es)")

        # Fetch existing interfaces for this VM once
        cache_key = f'interfaces_{vm_obj["id"]}'
        all_interfaces = get_nb_cache(cache_key, lambda: nb_api('GET', 'virtualization/interfaces', params={'virtual_machine_id': vm_obj['id']}))
        existing_by_name = {i.get('name'): i for i in all_interfaces.get('results', [])}

        for key, value in vm_config.items():
            if key.startswith('net'):
                mac = parse_mac_from_config(value, vm_type)
                # Use guest interface name if we can match by MAC, else fall back to netX
                guest_name = mac_to_guest_name.get(mac.upper()) if mac else None
                interface_name = guest_name or key

                existing_int = existing_by_name.get(interface_name)

                int_data = {
                    'virtual_machine': vm_obj['id'],
                    'name': interface_name,
                    'type': 'virtual'
                }

                try:
                    if existing_int:
                        nb_api('PATCH', 'virtualization/interfaces', data=dict(int_data, id=existing_int['id']))
                        interface = dict(existing_int, **int_data)
                        logger.info(f"      ✓ Updated interface: {interface_name}")
                    else:
                        interface = nb_api('POST', 'virtualization/interfaces', data=int_data)
                        logger.info(f"      ✓ Created interface: {interface_name}")
                        existing_by_name[interface_name] = interface

                    if mac:
                        sync_mac_address(mac, interface)

                    # Only assign IPs that belong to this interface (matched by MAC)
                    if ip_data and mac:
                        for ip_info in ip_data:
                            if ip_info.get('mac', '').upper() == mac.upper():
                                assign_ip_to_interface(ip_info['address'], interface, vm_obj)

                except Exception as e:
                    logger.error(f"      ✗ Error with interface {interface_name}: {e}")

    except Exception as e:
        logger.error(f"    Error syncing interfaces: {e}")


def sync_mac_address(mac, interface):
    """Create or update a MAC address object for a VM interface (NetBox 4.x style)."""
    try:
        all_macs = nb_api('GET', 'dcim/mac-addresses', params={
            'assigned_object_type': 'virtualization.vminterface',
            'assigned_object_id': interface['id']
        })
        existing = all_macs.get('results', []) if all_macs else []

        if existing:
            mac_obj = existing[0]
            if str(mac_obj['mac_address']).upper() != mac.upper():
                nb_api('PATCH', 'dcim/mac-addresses', data=dict(mac_address=mac, id=mac_obj['id']))
                mac_obj['mac_address'] = mac
                logger.info(f"      ✓ Updated MAC: {mac}")
            else:
                logger.debug(f"      ✓ MAC unchanged: {mac}")
        else:
            mac_obj = nb_api('POST', 'dcim/mac-addresses', data={
                'mac_address': mac,
                'assigned_object_type': 'virtualization.vminterface',
                'assigned_object_id': interface['id']
            })
            logger.info(f"      ✓ Created MAC: {mac}")

        nb_api('PATCH', 'virtualization/interfaces', data=dict(primary_mac_address=mac_obj['id'], id=interface['id']))

    except Exception as e:
        logger.error(f"      ✗ Error syncing MAC {mac}: {e}")


def assign_ip_to_interface(ip_address, interface, vm):
    """Assign an IP address to an interface in NetBox"""
    try:
        # Fetch all IPs from cache and filter locally
        all_ips = get_nb_cache('all_ips', lambda: nb_api('GET', 'ipam/ip-addresses'))
        matching_ips = [ip for ip in all_ips.get('results', []) if ip.get('address') == ip_address]
        existing_ip = matching_ips[0] if matching_ips else None

        ip_data = {
            'address': ip_address,
            'assigned_object_type': 'virtualization.vminterface',
            'assigned_object_id': interface['id'],
            'status': 'active'
        }

        if existing_ip:
            nb_api('PATCH', 'ipam/ip-addresses', data=dict(ip_data, id=existing_ip['id']))
            existing_ip.update(ip_data)
            logger.info(f"        ✓ Updated IP: {ip_address}")
        else:
            new_ip = nb_api('POST', 'ipam/ip-addresses', data=ip_data)
            all_ips['results'].append(new_ip)
            logger.info(f"        ✓ Created IP: {ip_address}")
    except Exception as e:
        logger.error(f"        ✗ Error assigning IP {ip_address}: {e}")


def main():
    parser = argparse.ArgumentParser(description="Sync Proxmox VMs/containers to NetBox")
    parser.add_argument('--prune', action='store_true',
                        help="Delete NetBox VMs that no longer exist in Proxmox")
    parser.add_argument('--verbose', '-v', action='store_true',
                        help="Enable debug logging")
    parser.add_argument('--log-file', help="Write logs to this file")
    args = parser.parse_args()

    log_level = logging.DEBUG if args.verbose else logging.INFO
    handlers = [logging.StreamHandler(sys.stdout)]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file))
    logging.basicConfig(
        level=log_level,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=handlers
    )

    try:
        setup()
    except ValueError as e:
        logger.error(str(e))
        logger.error("Copy .env.example to .env and fill in your values.")
        sys.exit(1)

    logger.info("=" * 60)
    logger.info("Starting Proxmox to NetBox sync...")
    logger.info("=" * 60)
    try:
        sync_vms(prune=args.prune)
        logger.info("=" * 60)
        logger.info("Sync completed successfully!")
        logger.info("=" * 60)
    except Exception as e:
        logger.error("=" * 60)
        logger.error(f"Sync failed with error: {e}")
        logger.error("=" * 60)
        logger.exception("Traceback:")
        sys.exit(1)


if __name__ == "__main__":
    main()
