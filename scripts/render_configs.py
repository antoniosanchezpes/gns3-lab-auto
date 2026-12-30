#!/usr/bin/env python3
"""Renderiza las configuraciones de R1 y SW1 a partir de la topología y del despliegue."""

import ipaddress
import json
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

ROOT = Path(__file__).resolve().parents[1]
TOPOLOGY_PATH = ROOT / "topologies" / "roas_piloto.yaml"
DEPLOYED_PATH = ROOT / "docs" / "deployed_lab.json"
TEMPLATES_DIR = ROOT / "templates"
RENDERED_DIR = ROOT / "docs" / "rendered"


def build_vlans(raw_vlans):
    vlans = []
    for vlan in raw_vlans:
        net = ipaddress.IPv4Network(vlan["subnet"], strict=False)
        vlans.append(
            {
                "vlan_id": vlan["vlan_id"],
                "network": str(net.network_address),
                "netmask": str(net.netmask),
                "gateway": vlan["gateway"],
                "excluded_start": vlan["excluded"]["start"],
                "excluded_end": vlan["excluded"]["end"],
            }
        )
    return vlans


def find_trunk_interface(links, node_name):
    matches = []
    for link in links:
        endpoints = link.get("endpoints", [])
        names = {endpoint.get("node") for endpoint in endpoints}
        if names != {"R1", "SW1"}:
            continue
        for endpoint in endpoints:
            if endpoint.get("node") == node_name:
                interface_name = endpoint.get("interface_name")
                if interface_name:
                    matches.append(interface_name)

    if len(matches) != 1:
        raise ValueError(
            f"Se esperaba un único enlace R1-SW1 y una interfaz de {node_name}; "
            f"encontradas: {matches}"
        )
    return matches[0]


def build_access_ports(links, nodes_by_name):
    access_ports = []
    for link in links:
        endpoints = link.get("endpoints", [])
        sw1_endpoint = next(
            (endpoint for endpoint in endpoints if endpoint.get("node") == "SW1"), None
        )
        if sw1_endpoint is None:
            continue

        for endpoint in endpoints:
            remote_name = endpoint.get("node")
            if remote_name == "SW1":
                continue
            remote_node = nodes_by_name.get(remote_name)
            if not remote_node or "vlan_id" not in remote_node:
                continue

            vlan_id = remote_node["vlan_id"]
            interface_name = sw1_endpoint.get("interface_name")
            if not interface_name:
                raise ValueError(f"El enlace con {remote_name} no tiene interface_name para SW1")
            access_ports.append(
                {
                    "interface": interface_name,
                    "vlan_id": vlan_id,
                    "description": f"Acceso {remote_name} VLAN {vlan_id}",
                }
            )
    return access_ports


def clean_config(text):
    lines = [line.rstrip() for line in text.splitlines()]
    lines = [line for line in lines if line.strip()]
    return "\n".join(lines) + "\n"


def main():
    topology = yaml.safe_load(TOPOLOGY_PATH.read_text(encoding="utf-8"))
    deployed = json.loads(DEPLOYED_PATH.read_text(encoding="utf-8"))

    raw_vlans = topology["vlans"]
    vlans = build_vlans(raw_vlans)
    allowed_vlans = ",".join(
        str(vlan_id) for vlan_id in sorted({vlan["vlan_id"] for vlan in raw_vlans})
    )

    links = deployed["links"]
    nodes_by_name = {node["name"]: node for node in topology["nodes"]}

    r1_context = {
        "hostname": "R1",
        "vlans": vlans,
        "trunk_interface": find_trunk_interface(links, "R1"),
    }
    sw1_context = {
        "hostname": "SW1",
        "vlans": vlans,
        "trunk_interface": find_trunk_interface(links, "SW1"),
        "allowed_vlans": allowed_vlans,
        "access_ports": build_access_ports(links, nodes_by_name),
    }

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )

    configs = {
        "R1.cfg": clean_config(env.get_template("r1_roas.j2").render(**r1_context)),
        "SW1.cfg": clean_config(env.get_template("sw1_vlan.j2").render(**sw1_context)),
    }

    RENDERED_DIR.mkdir(parents=True, exist_ok=True)
    for filename, content in configs.items():
        output_path = RENDERED_DIR / filename
        output_path.write_text(content, encoding="utf-8")
        print(f"Ruta: {output_path}")
        print(content)


if __name__ == "__main__":
    main()
