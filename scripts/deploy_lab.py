#!/usr/bin/env python3
"""Crea de forma idempotente la topología del laboratorio en GNS3 (sin arrancar nodos)."""

import base64
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TOPOLOGY_PATH = ROOT / "topologies" / "roas_piloto.yaml"
DEPLOYED_PATH = ROOT / "docs" / "deployed_lab.json"
DEFAULT_URL = "http://127.0.0.1:3080/v2"
TIMEOUT = 30


class GNS3Error(RuntimeError):
    """Error controlado durante la comunicación con GNS3 o el despliegue."""


class GNS3Client:
    def __init__(self):
        self.base_url = os.environ.get("GNS3_URL", DEFAULT_URL).rstrip("/")
        self._auth_header = self._build_auth_header()

    @staticmethod
    def _build_auth_header():
        user = os.environ.get("GNS3_USER")
        password = os.environ.get("GNS3_PASSWORD", "")
        if not user:
            return None
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    def request(self, method, path, payload=None):
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self._auth_header:
            headers["Authorization"] = self._auth_header

        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace").strip()
            detail = f" - {body}" if body else ""
            raise GNS3Error(f"{method} {path}: HTTP {exc.code} {exc.reason}{detail}") from exc
        except urllib.error.URLError as exc:
            raise GNS3Error(
                f"{method} {path}: no se pudo conectar con {self.base_url}: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise GNS3Error(f"{method} {path}: tiempo de espera agotado ({TIMEOUT}s)") from exc

        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GNS3Error(f"{method} {path}: respuesta que no es JSON válido: {exc}") from exc

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, payload=None):
        return self.request("POST", path, payload)

    def put(self, path, payload=None):
        return self.request("PUT", path, payload)


def load_topology():
    try:
        with TOPOLOGY_PATH.open("r", encoding="utf-8") as stream:
            topology = yaml.safe_load(stream)
    except FileNotFoundError as exc:
        raise GNS3Error(f"No existe la topología: {TOPOLOGY_PATH}") from exc
    except yaml.YAMLError as exc:
        raise GNS3Error(f"YAML inválido en {TOPOLOGY_PATH}: {exc}") from exc

    if not isinstance(topology, dict):
        raise GNS3Error("La topología debe ser un objeto YAML")
    for key in ("project", "nodes", "links"):
        if key not in topology:
            raise GNS3Error(f"Falta la clave '{key}' en {TOPOLOGY_PATH}")
    if not isinstance(topology["nodes"], list) or not isinstance(topology["links"], list):
        raise GNS3Error("'nodes' y 'links' deben ser listas en la topología")

    names = [node.get("name") for node in topology["nodes"] if isinstance(node, dict)]
    if len(names) != len(topology["nodes"]) or len(set(names)) != len(names):
        raise GNS3Error("Los nodos deben ser objetos con 'name' y no pueden repetirse")
    return topology


def ensure_project(client, project_name):
    projects = client.get("/projects")
    if not isinstance(projects, list):
        raise GNS3Error("GET /projects no devolvió una lista")

    project = next((item for item in projects if item.get("name") == project_name), None)
    if project is None:
        created = client.post("/projects", {"name": project_name})
        if not isinstance(created, dict) or not created.get("project_id"):
            raise GNS3Error("POST /projects no devolvió project_id")
        return created["project_id"]

    project_id = project.get("project_id")
    if not project_id:
        raise GNS3Error(f"El proyecto '{project_name}' no tiene project_id")
    if project.get("status") == "closed":
        client.post(f"/projects/{project_id}/open")
    return project_id


def ensure_nodes(client, project_id, desired_nodes):
    existing = client.get(f"/projects/{project_id}/nodes")
    if not isinstance(existing, list):
        raise GNS3Error("GET /projects/{project_id}/nodes no devolvió una lista")
    by_name = {node["name"]: node for node in existing if node.get("name")}

    for desired in desired_nodes:
        name = desired.get("name")
        if name in by_name:
            continue
        for key in ("template_id", "x", "y"):
            if key not in desired:
                raise GNS3Error(f"El nodo '{name}' no define '{key}'")

        # GNS3 2.2 crea el nodo desde la plantilla; el nombre se ajusta después con PUT.
        payload = {
            "x": desired["x"],
            "y": desired["y"],
            "compute_id": desired.get("compute_id"),
        }
        created = client.post(f"/projects/{project_id}/templates/{desired['template_id']}", payload)
        if not isinstance(created, dict) or not created.get("node_id"):
            raise GNS3Error(f"POST de la plantilla para '{name}' no devolvió node_id")

        if created.get("name") != name:
            updated = client.put(
                f"/projects/{project_id}/nodes/{created['node_id']}",
                {"name": name},
            )
            if isinstance(updated, dict):
                created = {**created, **updated}
            else:
                created["name"] = name

        by_name[name] = created


def sorted_ports(node):
    ports = node.get("ports")
    if not isinstance(ports, list) or not ports:
        raise GNS3Error(f"El nodo '{node.get('name')}' no devolvió puertos")
    try:
        return sorted(
            ports,
            key=lambda port: (int(port["adapter_number"]), int(port["port_number"])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GNS3Error(
            f"El nodo '{node.get('name')}' devolvió puertos sin adapter_number/port_number válidos"
        ) from exc


def resolve_endpoint(endpoint, nodes_by_name):
    node_name = endpoint.get("node")
    node = nodes_by_name.get(node_name)
    if node is None:
        raise GNS3Error(f"El enlace referencia un nodo inexistente: '{node_name}'")

    port_index = endpoint.get("port_index")
    if not isinstance(port_index, int) or isinstance(port_index, bool):
        raise GNS3Error(f"El endpoint de '{node_name}' debe tener port_index entero")

    ports = sorted_ports(node)
    if port_index < 0 or port_index >= len(ports):
        raise GNS3Error(
            f"port_index {port_index} fuera de rango para '{node_name}' "
            f"(puertos disponibles: {len(ports)})"
        )

    port = ports[port_index]
    return {
        "node": node_name,
        "node_id": node["node_id"],
        "port_index": port_index,
        "adapter_number": int(port["adapter_number"]),
        "port_number": int(port["port_number"]),
        "interface_name": port["name"],
    }


def link_signature(endpoints):
    return tuple(
        sorted(
            (endpoint["node_id"], endpoint["adapter_number"], endpoint["port_number"])
            for endpoint in endpoints
        )
    )


def index_links(links):
    indexed = {}
    for link in links:
        endpoints = link.get("nodes")
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            continue
        try:
            signature = tuple(
                sorted(
                    (
                        endpoint["node_id"],
                        int(endpoint["adapter_number"]),
                        int(endpoint["port_number"]),
                    )
                    for endpoint in endpoints
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
        indexed[signature] = link
    return indexed


def ensure_links(client, project_id, desired_links):
    # Se consultan de nuevo los nodos para obtener node_id y ports reales.
    nodes = client.get(f"/projects/{project_id}/nodes")
    if not isinstance(nodes, list):
        raise GNS3Error("GET /projects/{project_id}/nodes no devolvió una lista")
    nodes_by_name = {node["name"]: node for node in nodes if node.get("name")}

    existing_links = client.get(f"/projects/{project_id}/links")
    if not isinstance(existing_links, list):
        raise GNS3Error("GET /projects/{project_id}/links no devolvió una lista")
    indexed = index_links(existing_links)

    result = []
    for link_definition in desired_links:
        raw_endpoints = link_definition.get("endpoints") if isinstance(link_definition, dict) else None
        if not isinstance(raw_endpoints, list) or len(raw_endpoints) != 2:
            raise GNS3Error("Cada enlace debe tener exactamente dos 'endpoints'")

        endpoints = [resolve_endpoint(endpoint, nodes_by_name) for endpoint in raw_endpoints]
        signature = link_signature(endpoints)

        existing = indexed.get(signature)
        if existing is not None:
            link_id = existing.get("link_id")
        else:
            payload = {
                "nodes": [
                    {
                        "node_id": endpoint["node_id"],
                        "adapter_number": endpoint["adapter_number"],
                        "port_number": endpoint["port_number"],
                    }
                    for endpoint in endpoints
                ]
            }
            created = client.post(f"/projects/{project_id}/links", payload)
            if not isinstance(created, dict) or not created.get("link_id"):
                raise GNS3Error("POST /projects/{project_id}/links no devolvió link_id")
            link_id = created["link_id"]
            indexed[signature] = created

        result.append({"link_id": link_id, "endpoints": endpoints})

    return result


def build_deployed(project_name, project_id, topology, nodes_by_name, links):
    nodes = []
    for desired in topology["nodes"]:
        name = desired["name"]
        node = nodes_by_name.get(name)
        if node is None:
            raise GNS3Error(f"El nodo '{name}' no aparece tras el despliegue")
        nodes.append(
            {
                "name": name,
                "node_id": node.get("node_id"),
                "compute_id": node.get("compute_id"),
                "console_host": node.get("console_host"),
                "console": node.get("console"),
            }
        )
    return {
        "project_name": project_name,
        "project_id": project_id,
        "nodes": nodes,
        "links": links,
    }


def print_summary(deployed):
    print(f"Proyecto: {deployed['project_name']}")
    print(f"project_id: {deployed['project_id']}")
    print("Nodos:")
    for node in deployed["nodes"]:
        print(
            f"  - {node['name']}: node_id={node['node_id']}, "
            f"compute_id={node['compute_id']}, "
            f"console_host={node['console_host']}, console={node['console']}"
        )
    print("Enlaces:")
    for link in deployed["links"]:
        left, right = link["endpoints"]
        print(
            f"  - {left['node']} [{left['interface_name']}] <-> "
            f"{right['node']} [{right['interface_name']}] "
            f"(link_id={link['link_id']})"
        )
    print(f"\nResumen guardado en: {DEPLOYED_PATH}")


def main():
    try:
        topology = load_topology()
        client = GNS3Client()

        project_id = ensure_project(client, topology["project"])
        ensure_nodes(client, project_id, topology["nodes"])

        nodes = client.get(f"/projects/{project_id}/nodes")
        if not isinstance(nodes, list):
            raise GNS3Error("GET /projects/{project_id}/nodes no devolvió una lista")
        nodes_by_name = {node["name"]: node for node in nodes if node.get("name")}

        links = ensure_links(client, project_id, topology["links"])
        deployed = build_deployed(
            topology["project"], project_id, topology, nodes_by_name, links
        )

        DEPLOYED_PATH.parent.mkdir(parents=True, exist_ok=True)
        DEPLOYED_PATH.write_text(
            json.dumps(deployed, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print_summary(deployed)
    except (GNS3Error, OSError) as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
