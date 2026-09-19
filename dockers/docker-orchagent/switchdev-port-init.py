#!/usr/bin/env python3
"""Map existing VS NICs to configured SONiC names before starting portsyncd.

The QEMU switchdev image invokes this helper; standard/hardware images do not.
Mapping files are read-only. Administrative state is preserved across renaming;
portmgrd subsequently applies the configured admin state.
"""
import argparse
import json
import re
import subprocess
from pathlib import Path


def lane_key(value):
    return tuple(sorted(int(lane.strip()) for lane in value.split(",")))


def load_mapping(port_config, lanemap):
    ports = {}
    for raw in Path(port_config).read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) < 2 or not re.fullmatch(r"Ethernet\d+", fields[0]):
            raise ValueError("Invalid port_config row: " + raw)
        lanes = lane_key(fields[1])
        if lanes in ports:
            raise ValueError("Duplicate port lane mapping: " + fields[1])
        ports[lanes] = fields[0]
    mapping = {}
    targets = set()
    for raw in Path(lanemap).read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        source, lanes = line.split(":", 1)
        source = source.strip()
        if source == "eth0" or not re.fullmatch(r"eth[1-9]\d*", source):
            continue
        target = ports.get(lane_key(lanes))
        if target is None:
            raise ValueError("No SONiC port matches lanes for " + source)
        if source in mapping or target in targets:
            raise ValueError("Duplicate interface mapping for " + source)
        mapping[source] = target
        targets.add(target)
    if not mapping:
        raise ValueError("No VS data-port mappings found")
    return mapping


def initialize(mapping, run=subprocess.run):
    result = run(["ip", "-j", "link", "show"], check=True, capture_output=True, text=True)
    links = {link["ifname"]: link for link in json.loads(result.stdout)}
    # Validate every collision before making any change.
    for source, target in mapping.items():
        if source in links and target in links:
            raise ValueError("Cannot rename {}: {} already exists".format(source, target))
    for source, target in mapping.items():
        if source not in links:
            # Already renamed or absent from this VM. Never invent a netdev.
            continue
        was_up = "UP" in links[source].get("flags", [])
        run(["ip", "link", "set", "dev", source, "down"], check=True)
        run(["ip", "link", "set", "dev", source, "name", target], check=True)
        if was_up:
            run(["ip", "link", "set", "dev", target, "up"], check=True)
        print("Mapped {} to {}".format(source, target), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port-config", default="/usr/share/sonic/hwsku/port_config.ini")
    parser.add_argument("--lanemap", default="/usr/share/sonic/hwsku/lanemap.ini")
    args = parser.parse_args()
    try:
        initialize(load_mapping(args.port_config, args.lanemap))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, "switchdev port initialization failed: {}\n".format(error))


if __name__ == "__main__":
    main()
