#!/usr/bin/env python3
"""Motor genérico para desplegar, configurar y verificar laboratorios GNS3.

Esquema exacto de ``topologies/<slug>.yaml``
============================================
El ``slug`` es el nombre del archivo sin ``.yaml`` (solo letras, dígitos,
punto, guion y guion bajo). Los archivos generados quedan en
``docs/runs/<slug>/deployed.json`` y ``docs/runs/<slug>/verify_report.json``.

``project`` (obligatorio, cadena)
    Nombre exacto del proyecto en GNS3. Debe ser único; no reutilizar
    ``piloto-cisco-auto`` para laboratorios nuevos.

``nodes`` (obligatorio, lista no vacía)
    Cada nodo es un objeto con:
      - ``name``: nombre único del nodo en GNS3 (obligatorio).
      - ``template_id``: UUID de la plantilla en ``docs/gns3_inventory.json``
        (obligatorio; nunca inventarlo).
      - ``x``, ``y``: coordenadas numéricas (obligatorias).
      - ``compute_id``: ``local`` o ``vm`` (obligatorio). En VPCS debe ser
        ``vm`` aunque el inventario muestre ``null``.
      - ``os``: ``cisco_ios`` o ``vpcs`` para nodos con consola. Los nodos
        sin consola (``role: infra`` o ``template_type`` ``nat``/``cloud``)
        pueden omitir ``os`` o usar ``infra``; el motor los normaliza a
        ``infra`` y nunca abre Telnet ni envía su ``config_file`` (si se
        declara, se ignora).
      - ``template_type`` y ``role``: si ``template_type`` es ``nat`` o
        ``cloud``, o ``role`` es ``infra``, el nodo se trata como
        infraestructura sin consola. NAT y Cloud deben declarar
        ``role: infra`` y su ``template_type``; ``compute_id`` es
        obligatorio (NAT siempre ``vm``; Cloud, el compute explícito que
        corresponda).
      - ``config_file``: ruta relativa a la raíz del repo, p. ej.
        ``configs/<slug>/R1.cfg`` o ``configs/<slug>/R1.cfg.j2`` (opcional).
        Si termina en ``.j2`` se renderiza con Jinja2 usando ``node``,
        ``ports`` (lista de nombres reales ordenados por ``port_index``),
        ``interfaces`` (igual que ``ports``), ``ports_by_index`` y
        ``port_details``. No incluir ``enable``, ``configure terminal``,
        ``end`` ni ``write memory`` en los ``.cfg``.
      - ``boot_timeout``: segundos de espera de arranque (opcional; por
        defecto 300 para ``cisco_ios``, 90 para ``vpcs`` y 60 para ``infra``).
      - Campos informativos opcionales: ``template_name``, ``vlan_id``, etc.
        ``template_type`` y ``role`` se guardan en ``deployed.json``.

``links`` (obligatorio, lista; puede estar vacía)
    Cada enlace tiene ``endpoints`` con exactamente dos objetos
    ``{node: <nombre>, port_index: <entero >= 0>}`` o
    ``{node: <nombre>, port_name: <texto>}``. Se debe indicar al menos uno
    de ``port_index`` o ``port_name``; si ambos están presentes, manda
    ``port_name``. ``port_index`` es el índice de puerto del nodo ordenando
    ``ports`` por ``(adapter_number, port_number)``. ``port_name`` busca
    primero una coincidencia exacta contra ``port["name"]`` y, si no la
    hay, una subcadena sin distinguir mayúsculas; si no coincide o es
    ambiguo, ``deploy`` falla mostrando la lista de puertos disponibles.
    Usa ``port_name`` siempre en Cloud. ``deploy`` guarda el nombre real de
    la interfaz y el ``port_index`` resuelto en ``deployed.json``.

``stp_wait_seconds`` (opcional, número >= 0)
    Espera entre la configuración Cisco y la de los VPCS. Usar 35 cuando
    haya IOSvL2 con troncales; si se omite, no se espera.

``checks`` (obligatorio y no vacío para ``verify``/``run``; lista)
    Cada comprobación es un objeto con ``type`` y estos campos:
      - ``cisco_iface_up``: ``node``, ``interface`` (interfaz o
        subinterfaz) y ``expected_ip`` opcional. Valida ``up/up`` en
        ``show ip interface brief`` y, si se indica, la IP.
      - ``cisco_cmd``: ``node``, ``command`` (debe empezar por ``show `` o
        ``ping ``), opcionales ``timeout`` (segundos, por defecto 20; usar
        30-45 para ``ping``), ``must_contain``, ``must_not_contain`` y
        ``regex`` (cadena o lista de cadenas). Los textos son literales
        sensibles a mayúsculas; ``regex`` usa ``re.search`` con
        ``re.MULTILINE``.
      - ``vpcs_ip``: ``node`` y opcionales ``subnet``, ``expected_ip``,
        ``gateway``, ``excluded_start`` y ``excluded_end``. Valida ``show ip``.
      - ``vpcs_ping``: ``node`` origen, ``target`` (IP literal o
        ``{ip:NOMBRE_NODO}``) y ``min_replies`` opcional (por defecto 2).

Ejemplo mínimo::

    project: ejemplo-roas
    nodes:
      - name: R1
        template_id: 980eb548-9189-491c-8d86-7a4ccc750e1c
        compute_id: local
        os: cisco_ios
        x: 500
        y: 100
        config_file: configs/ejemplo-roas/R1.cfg.j2
      - name: PC1
        template_id: 19021f99-e36f-394d-b4a1-8aaa902ab9cc
        compute_id: vm
        os: vpcs
        x: 300
        y: 430
        config_file: configs/ejemplo-roas/PC1.vpc
    links:
      - endpoints:
          - {node: R1, port_index: 0}
          - {node: PC1, port_index: 0}
    stp_wait_seconds: 35
    checks:
      - type: cisco_iface_up
        node: R1
        interface: GigabitEthernet0/0
        expected_ip: 192.168.10.1
      - type: vpcs_ip
        node: PC1
        subnet: 192.168.10.0/24
        gateway: 192.168.10.1
        excluded_start: 192.168.10.1
        excluded_end: 192.168.10.10
      - type: vpcs_ping
        node: PC1
        target: 192.168.10.1
        min_replies: 2

Subcomandos: deploy, push, verify, run, status y stop. Todos aceptan
``--spec topologies/<slug>.yaml``.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

try:
    from gns3_lib import (
        CiscoConsole,
        GNS3Client,
        GNS3Error,
        TelnetError,
        VpcsConsole,
        extract_ios_errors,
        response_fragment,
    )
except ImportError:  # Permite importar como scripts.lab_engine en pruebas locales.
    from scripts.gns3_lib import (
        CiscoConsole,
        GNS3Client,
        GNS3Error,
        TelnetError,
        VpcsConsole,
        extract_ios_errors,
        response_fragment,
    )

ROOT = Path(__file__).resolve().parents[1]

START_SETTLE_SECONDS = 3.0
START_POLL_SECONDS = 2.0
CONSOLE_CONNECT_TIMEOUT = 45.0
DEFAULT_BOOT_TIMEOUTS = {"cisco_ios": 300.0, "vpcs": 90.0, "infra": 60.0}
VERIFY_BOOT_TIMEOUT = 45.0
COMMAND_TIMEOUT = 20.0
DEFAULT_CISCO_CMD_TIMEOUT = 20.0
SHOW_TIMEOUT = 30.0
PING_TIMEOUT = 30.0
WRITE_MEMORY_TIMEOUT = 30.0
DHCP_ATTEMPTS = 3
DHCP_TIMEOUT = 30.0
DHCP_RETRY_PAUSE = 5.0
VPCS_SHOW_IP_ATTEMPTS = 2
VPCS_SHOW_IP_RETRY_PAUSE = 1.0

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TARGET_REF_RE = re.compile(r"^\{ip:([^{}]+)\}$")
IF_BRIEF_RE = re.compile(
    r"^\s*(\S+)\s+(\S+)\s+(?:YES|NO)\s+\S+\s+"
    r"(up|down|administratively down)\s+(up|down)\s*$",
    re.IGNORECASE,
)

FORBIDDEN_CISCO_LINES = {
    "enable",
    "configure terminal",
    "conf t",
    "end",
    "write memory",
    "write mem",
    "wr",
    "wr mem",
    "copy run start",
    "copy running-config startup-config",
}


class EngineError(RuntimeError):
    """Error controlado del motor de laboratorios."""


class SpecError(EngineError):
    """Esquema inválido en el YAML del laboratorio."""


# ---------------------------------------------------------------------------
# Carga y validación del spec
# ---------------------------------------------------------------------------


def _yaml_module():
    try:
        import yaml
    except ImportError as exc:
        raise EngineError(
            "PyYAML no está instalado en este intérprete; usa el Python de .venv."
        ) from exc
    return yaml


def _require_str(mapping, key, context):
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{context}: '{key}' debe ser una cadena no vacía")
    return value.strip()


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_infra_node(node):
    """True para nodos sin consola (NAT, Cloud o role: infra)."""
    role = str(node.get("role") or "").strip().lower()
    template_type = str(node.get("template_type") or "").strip().lower()
    return (
        role == "infra"
        or template_type in ("nat", "cloud")
        or node.get("os") == "infra"
    )


def _string_or_list(value, field, context):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    raise SpecError(f"{context}: '{field}' debe ser una cadena o una lista de cadenas")


def _validate_ipv4(value, field, context):
    try:
        return ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, ValueError, TypeError) as exc:
        raise SpecError(f"{context}: '{field}' no es una IPv4 válida: {value!r}") from exc


def _validate_check(check, index):
    context = f"checks[{index}]"
    if not isinstance(check, dict):
        raise SpecError(f"{context}: cada check debe ser un objeto")
    check_type = _require_str(check, "type", context)
    if check_type not in ("cisco_iface_up", "cisco_cmd", "vpcs_ip", "vpcs_ping"):
        raise SpecError(f"{context}: tipo de check no soportado: {check_type!r}")
    _require_str(check, "node", context)

    if check_type == "cisco_iface_up":
        _require_str(check, "interface", context)
        if check.get("expected_ip") is not None:
            _validate_ipv4(
                _require_str(check, "expected_ip", context),
                "expected_ip",
                context,
            )
    elif check_type == "cisco_cmd":
        command = _require_str(check, "command", context)
        if not (
            command.lower().startswith("show ")
            or command.lower().startswith("ping ")
        ):
            raise SpecError(
                f"{context}: 'command' debe empezar por 'show ' o 'ping '"
            )
        if check.get("timeout") is not None:
            timeout = check["timeout"]
            if not _is_number(timeout) or timeout <= 0:
                raise SpecError(f"{context}: 'timeout' debe ser un número > 0")
        for field in ("must_contain", "must_not_contain"):
            if check.get(field) is not None:
                _string_or_list(check[field], field, context)
        if check.get("regex") is not None:
            for pattern in _string_or_list(check["regex"], "regex", context):
                try:
                    re.compile(pattern)
                except re.error as exc:
                    raise SpecError(
                        f"{context}: regex inválida {pattern!r}: {exc}"
                    ) from exc
    elif check_type == "vpcs_ip":
        if check.get("subnet") is not None:
            try:
                ipaddress.IPv4Network(
                    _require_str(check, "subnet", context), strict=False
                )
            except ValueError as exc:
                raise SpecError(f"{context}: 'subnet' inválida: {exc}") from exc
        for field in ("expected_ip", "gateway", "excluded_start", "excluded_end"):
            if check.get(field) is not None:
                _validate_ipv4(_require_str(check, field, context), field, context)
        if (
            check.get("excluded_start") is not None
            and check.get("excluded_end") is not None
            and ipaddress.IPv4Address(check["excluded_start"])
            > ipaddress.IPv4Address(check["excluded_end"])
        ):
            raise SpecError(f"{context}: excluded_start es mayor que excluded_end")
    elif check_type == "vpcs_ping":
        target = _require_str(check, "target", context)
        match = TARGET_REF_RE.match(target)
        if match:
            if not match.group(1).strip():
                raise SpecError(f"{context}: referencia {{ip:NODO}} vacía")
        else:
            _validate_ipv4(target, "target", context)
        min_replies = check.get("min_replies", 2)
        if not isinstance(min_replies, int) or isinstance(min_replies, bool) or min_replies < 1:
            raise SpecError(f"{context}: 'min_replies' debe ser un entero >= 1")


def resolve_spec_path(spec_value):
    path = Path(spec_value)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def load_spec(spec_value):
    """Carga y valida el YAML. Devuelve (spec, ruta_absoluta, slug)."""
    path = resolve_spec_path(spec_value)
    if not path.is_file():
        raise SpecError(f"No existe el spec: {path}")
    slug = path.stem
    if not SLUG_RE.match(slug):
        raise SpecError(
            f"El nombre de archivo '{path.name}' no produce un slug válido "
            "(usa letras, dígitos, '.', '-' o '_')."
        )

    yaml = _yaml_module()
    try:
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise SpecError(f"YAML inválido en {path}: {exc}") from exc
    except OSError as exc:
        raise SpecError(f"No se pudo leer {path}: {exc}") from exc

    if not isinstance(spec, dict):
        raise SpecError("El spec debe ser un objeto YAML")
    for key in ("project", "nodes", "links"):
        if key not in spec:
            raise SpecError(f"Falta la clave obligatoria '{key}' en el spec")
    _require_str(spec, "project", "spec")

    nodes = spec["nodes"]
    if not isinstance(nodes, list) or not nodes:
        raise SpecError("'nodes' debe ser una lista no vacía")
    seen_names = set()
    for index, node in enumerate(nodes):
        context = f"nodes[{index}]"
        if not isinstance(node, dict):
            raise SpecError(f"{context}: cada nodo debe ser un objeto")
        name = _require_str(node, "name", context)
        context = f"nodo '{name}'"
        if name in seen_names:
            raise SpecError(f"{context}: nombre de nodo duplicado")
        seen_names.add(name)
        _require_str(node, "template_id", context)
        _require_str(node, "compute_id", context)
        if node.get("template_type") is not None:
            _require_str(node, "template_type", context)
        if node.get("role") is not None:
            _require_str(node, "role", context)
        if not _is_number(node.get("x")) or not _is_number(node.get("y")):
            raise SpecError(f"{context}: 'x' e 'y' deben ser numéricos")
        os_value = node.get("os")
        if os_value is not None and not isinstance(os_value, str):
            raise SpecError(f"{context}: 'os' debe ser una cadena")
        if is_infra_node(node):
            node["os"] = "infra"
        elif os_value not in ("cisco_ios", "vpcs"):
            raise SpecError(
                f"{context}: 'os' debe ser 'cisco_ios', 'vpcs' o 'infra' "
                "(los nodos 'role: infra' o template_type 'nat'/'cloud' "
                "pueden omitirlo)"
            )
        if node.get("config_file") is not None:
            _require_str(node, "config_file", context)
        if node.get("boot_timeout") is not None:
            timeout = node["boot_timeout"]
            if not _is_number(timeout) or timeout <= 0:
                raise SpecError(f"{context}: 'boot_timeout' debe ser un número > 0")

    links = spec["links"]
    if not isinstance(links, list):
        raise SpecError("'links' debe ser una lista")
    for index, link in enumerate(links):
        context = f"links[{index}]"
        if not isinstance(link, dict):
            raise SpecError(f"{context}: cada enlace debe ser un objeto")
        endpoints = link.get("endpoints")
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            raise SpecError(f"{context}: 'endpoints' debe tener exactamente dos entradas")
        for endpoint in endpoints:
            if not isinstance(endpoint, dict):
                raise SpecError(f"{context}: cada endpoint debe ser un objeto")
            node_name = _require_str(endpoint, "node", context)
            if node_name not in seen_names:
                raise SpecError(f"{context}: referencia a nodo inexistente '{node_name}'")
            has_port_index = endpoint.get("port_index") is not None
            has_port_name = endpoint.get("port_name") is not None
            if not has_port_index and not has_port_name:
                raise SpecError(
                    f"{context}: el endpoint de '{node_name}' debe indicar "
                    "'port_index' o 'port_name'"
                )
            if has_port_index:
                port_index = endpoint.get("port_index")
                if (
                    not isinstance(port_index, int)
                    or isinstance(port_index, bool)
                    or port_index < 0
                ):
                    raise SpecError(
                        f"{context}: 'port_index' de '{node_name}' debe ser un entero >= 0"
                    )
            if has_port_name:
                port_name = endpoint.get("port_name")
                if not isinstance(port_name, str) or not port_name.strip():
                    raise SpecError(
                        f"{context}: 'port_name' de '{node_name}' debe ser una cadena no vacía"
                    )

    if spec.get("stp_wait_seconds") is not None:
        stp_wait = spec["stp_wait_seconds"]
        if not _is_number(stp_wait) or stp_wait < 0:
            raise SpecError("'stp_wait_seconds' debe ser un número >= 0")

    checks = spec.get("checks", [])
    if not isinstance(checks, list):
        raise SpecError("'checks' debe ser una lista")
    for index, check in enumerate(checks):
        _validate_check(check, index)
    spec["checks"] = checks
    return spec, path, slug


def run_dir(slug):
    return ROOT / "docs" / "runs" / slug


def deployed_path(slug):
    return run_dir(slug) / "deployed.json"


def verify_report_path(slug):
    return run_dir(slug) / "verify_report.json"


def relative_label(path):
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def load_deployed(slug):
    path = deployed_path(slug)
    try:
        deployed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise EngineError(
            f"No existe {relative_label(path)}; ejecuta primero 'deploy'."
        ) from exc
    except json.JSONDecodeError as exc:
        raise EngineError(f"JSON inválido en {path}: {exc}") from exc
    except OSError as exc:
        raise EngineError(f"No se pudo leer {path}: {exc}") from exc
    if not isinstance(deployed, dict) or not deployed.get("project_id"):
        raise EngineError(f"{relative_label(path)} no contiene project_id")
    if not isinstance(deployed.get("nodes"), list):
        raise EngineError(f"{relative_label(path)} no contiene una lista 'nodes'")
    if not isinstance(deployed.get("links"), list):
        raise EngineError(f"{relative_label(path)} no contiene una lista 'links'")
    return deployed


def deployed_nodes_by_name(deployed):
    return {
        node["name"]: node
        for node in deployed.get("nodes", [])
        if isinstance(node, dict) and node.get("name")
    }


def spec_nodes_by_name(spec):
    return {node["name"]: node for node in spec.get("nodes", [])}


# ---------------------------------------------------------------------------
# API GNS3
# ---------------------------------------------------------------------------


def fetch_project_nodes(client, project_id):
    nodes = client.get(f"/projects/{project_id}/nodes")
    if not isinstance(nodes, list):
        raise GNS3Error("GET /projects/{project_id}/nodes no devolvió una lista")
    return nodes


def fetch_nodes_by_name(client, project_id):
    return {
        node["name"]: node
        for node in fetch_project_nodes(client, project_id)
        if isinstance(node, dict) and node.get("name")
    }


def find_project(client, project_name):
    projects = client.get("/projects")
    if not isinstance(projects, list):
        raise GNS3Error("GET /projects no devolvió una lista")
    return next(
        (
            project
            for project in projects
            if isinstance(project, dict) and project.get("name") == project_name
        ),
        None,
    )


def ensure_project(client, project_name):
    project = find_project(client, project_name)
    if project is None:
        created = client.post("/projects", {"name": project_name})
        if not isinstance(created, dict) or not created.get("project_id"):
            raise GNS3Error("POST /projects no devolvió project_id")
        return created["project_id"], True

    project_id = project.get("project_id")
    if not project_id:
        raise GNS3Error(f"El proyecto '{project_name}' no tiene project_id")
    if project.get("status") == "closed":
        client.post(f"/projects/{project_id}/open")
    return project_id, False


def get_console(node, name):
    host = node.get("console_host")
    port = node.get("console")
    if not host or port is None:
        raise ValueError(f"{name}: la API no devolvió console_host/console")
    try:
        return str(host), int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: puerto de consola inválido: {port!r}") from exc


def node_boot_timeout(spec_node):
    if spec_node.get("boot_timeout") is not None:
        return float(spec_node["boot_timeout"])
    return float(DEFAULT_BOOT_TIMEOUTS[spec_node["os"]])


# ---------------------------------------------------------------------------
# deploy
# ---------------------------------------------------------------------------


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
            f"El nodo '{node.get('name')}' devolvió puertos sin "
            "adapter_number/port_number válidos"
        ) from exc


def ensure_nodes(client, project_id, desired_nodes):
    existing = fetch_project_nodes(client, project_id)
    by_name = {node["name"]: node for node in existing if node.get("name")}

    for desired in desired_nodes:
        name = desired["name"]
        if name in by_name:
            continue
        payload = {
            "x": desired["x"],
            "y": desired["y"],
            "compute_id": desired["compute_id"],
        }
        created = client.post(
            f"/projects/{project_id}/templates/{desired['template_id']}", payload
        )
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
        print(f"[deploy] nodo creado: {name} (node_id={created['node_id']})")


def _available_ports_text(ports):
    return ", ".join(
        f"{index}:{port.get('name')}" for index, port in enumerate(ports)
    )


def resolve_endpoint(endpoint, nodes_by_name):
    node_name = endpoint["node"]
    node = nodes_by_name.get(node_name)
    if node is None:
        raise GNS3Error(f"El enlace referencia un nodo inexistente: '{node_name}'")
    ports = sorted_ports(node)
    available = _available_ports_text(ports)

    port_name = endpoint.get("port_name")
    if port_name is not None:
        query = port_name.strip()
        exact = [
            port for port in ports
            if str(port.get("name", "")).lower() == query.lower()
        ]
        if len(exact) == 1:
            port = exact[0]
        elif len(exact) > 1:
            names = ", ".join(str(item.get("name")) for item in exact)
            raise GNS3Error(
                f"port_name '{query}' es ambiguo para '{node_name}': "
                f"coincidencias exactas: {names}; puertos disponibles: {available}"
            )
        else:
            matches = [
                port for port in ports
                if query.lower() in str(port.get("name", "")).lower()
            ]
            if len(matches) == 1:
                port = matches[0]
            elif not matches:
                raise GNS3Error(
                    f"port_name '{query}' no coincide con ningún puerto de "
                    f"'{node_name}'; puertos disponibles: {available}"
                )
            else:
                names = ", ".join(str(item.get("name")) for item in matches)
                raise GNS3Error(
                    f"port_name '{query}' es ambiguo para '{node_name}': "
                    f"coincide con {names}; puertos disponibles: {available}"
                )
        port_index = ports.index(port)
    else:
        port_index = endpoint["port_index"]
        if port_index < 0 or port_index >= len(ports):
            raise GNS3Error(
                f"port_index {port_index} fuera de rango para '{node_name}' "
                f"(puertos disponibles: {len(ports)}: {available})"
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
    nodes = fetch_project_nodes(client, project_id)
    nodes_by_name = {node["name"]: node for node in nodes if node.get("name")}
    existing_links = client.get(f"/projects/{project_id}/links")
    if not isinstance(existing_links, list):
        raise GNS3Error("GET /projects/{project_id}/links no devolvió una lista")
    indexed = index_links(existing_links)

    result = []
    for link_definition in desired_links:
        endpoints = [
            resolve_endpoint(endpoint, nodes_by_name)
            for endpoint in link_definition["endpoints"]
        ]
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
            print(
                f"[deploy] enlace creado: {endpoints[0]['node']} "
                f"[{endpoints[0]['interface_name']}] <-> "
                f"{endpoints[1]['node']} [{endpoints[1]['interface_name']}]"
            )
        result.append({"link_id": link_id, "endpoints": endpoints})
    return result


def build_deployed(spec, slug, project_id, nodes_by_name, links):
    nodes = []
    for desired in spec["nodes"]:
        name = desired["name"]
        node = nodes_by_name.get(name)
        if node is None:
            raise GNS3Error(f"El nodo '{name}' no aparece tras el despliegue")
        ports = sorted_ports(node)
        nodes.append(
            {
                "name": name,
                "node_id": node.get("node_id"),
                "template_id": desired["template_id"],
                "template_name": desired.get("template_name"),
                "template_type": (
                    desired.get("template_type") or node.get("template_type")
                ),
                "role": desired.get("role"),
                "os": desired["os"],
                "compute_id": node.get("compute_id") or desired["compute_id"],
                "console_host": node.get("console_host"),
                "console": node.get("console"),
                "ports": [port["name"] for port in ports],
                "port_details": [
                    {
                        "port_index": index,
                        "interface_name": port["name"],
                        "adapter_number": int(port["adapter_number"]),
                        "port_number": int(port["port_number"]),
                    }
                    for index, port in enumerate(ports)
                ],
            }
        )
    return {
        "project_name": spec["project"],
        "project_id": project_id,
        "slug": slug,
        "nodes": nodes,
        "links": links,
    }


def print_deploy_summary(deployed):
    print(f"Proyecto: {deployed['project_name']}")
    print(f"project_id: {deployed['project_id']}")
    print("Nodos:")
    for node in deployed["nodes"]:
        console = (
            f"{node['console_host']}:{node['console']}"
            if node.get("console_host") and node.get("console") is not None
            else "sin consola"
        )
        print(
            f"  - {node['name']}: node_id={node['node_id']}, "
            f"compute_id={node['compute_id']}, consola={console}"
        )
        print(f"    ports: {', '.join(node['ports'])}")
    print("Enlaces:")
    for link in deployed["links"]:
        left, right = link["endpoints"]
        print(
            f"  - {left['node']} [{left['interface_name']}] <-> "
            f"{right['node']} [{right['interface_name']}] "
            f"(link_id={link['link_id']})"
        )
    print(f"\nResumen guardado en: {relative_label(deployed_path(deployed['slug']))}")


def cmd_deploy(spec_value):
    spec, _spec_path, slug = load_spec(spec_value)
    client = GNS3Client()
    project_id, created = ensure_project(client, spec["project"])
    print(
        f"[deploy] proyecto {'creado' if created else 'existente'}: "
        f"{spec['project']} ({project_id})"
    )
    ensure_nodes(client, project_id, spec["nodes"])
    nodes_by_name = fetch_nodes_by_name(client, project_id)
    links = ensure_links(client, project_id, spec["links"])
    deployed = build_deployed(spec, slug, project_id, nodes_by_name, links)
    write_json(deployed_path(slug), deployed)
    print_deploy_summary(deployed)
    return 0


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------


def render_jinja_config(path, spec_node, deployed_node, slug, project):
    try:
        from jinja2 import Environment, FileSystemLoader, StrictUndefined
    except ImportError as exc:
        raise EngineError(
            f"{relative_label(path)} requiere Jinja2, pero no está instalado "
            "en este intérprete; usa el Python de .venv."
        ) from exc

    try:
        relative = path.resolve().relative_to(ROOT).as_posix()
    except ValueError as exc:
        raise EngineError(
            f"config_file debe estar dentro del repositorio: {path}"
        ) from exc

    ports = list(deployed_node.get("ports") or [])
    if not ports:
        raise EngineError(
            f"{spec_node['name']}: deployed.json no contiene 'ports' reales del nodo"
        )
    context = {
        "node": spec_node["name"],
        "ports": ports,
        "interfaces": ports,
        "ports_by_index": {index: name for index, name in enumerate(ports)},
        "port_details": deployed_node.get("port_details", []),
        "slug": slug,
        "project": project,
    }
    try:
        env = Environment(
            loader=FileSystemLoader(str(ROOT)),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=True,
        )
        template = env.get_template(relative)
        return template.render(**context)
    except Exception as exc:
        raise EngineError(
            f"Error renderizando {relative_label(path)}: {exc}"
        ) from exc


def prepare_node_config(spec, slug, spec_node, deployed_node):
    if is_infra_node(spec_node):
        return None
    raw_config = spec_node.get("config_file")
    if raw_config is None:
        return None
    relative = Path(raw_config)
    if relative.is_absolute():
        raise EngineError(
            f"{spec_node['name']}: config_file debe ser relativo a la raíz: {raw_config}"
        )
    path = (ROOT / relative).resolve()
    try:
        path.relative_to(ROOT)
    except ValueError as exc:
        raise EngineError(
            f"{spec_node['name']}: config_file sale de la raíz del repositorio: {raw_config}"
        ) from exc
    if not path.is_file():
        raise EngineError(
            f"{spec_node['name']}: no existe el archivo de configuración "
            f"{relative_label(path)}; ejecuta primero 'deploy' y crea la configuración."
        )

    try:
        if path.suffix.lower() == ".j2":
            text = render_jinja_config(
                path, spec_node, deployed_node, slug, spec["project"]
            )
        else:
            text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EngineError(f"No se pudo leer {relative_label(path)}: {exc}") from exc

    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    node_os = spec_node["os"]
    if node_os == "cisco_ios":
        lines = []
        for line in raw_lines:
            if line.startswith("!"):
                continue
            normalized = " ".join(line.lower().split())
            if normalized in FORBIDDEN_CISCO_LINES:
                raise EngineError(
                    f"{spec_node['name']}: no incluyas '{line}' en "
                    f"{relative_label(path)}; el motor ya gestiona enable/configure/"
                    "end/write memory."
                )
            lines.append(line)
        if not lines:
            raise EngineError(f"{relative_label(path)} no contiene comandos IOS")
        return {"path": path, "lines": lines}

    lines = []
    for line in raw_lines:
        if line.startswith(("!", "#")):
            continue
        tokens = line.split()
        first = tokens[0].lower()
        if first == "quit":
            raise EngineError(
                f"{spec_node['name']}: {relative_label(path)} contiene 'quit'; "
                "nunca debe enviarse a VPCS porque apaga el nodo."
            )
        if first == "save" and len(tokens) == 1:
            continue
        lines.append(line)
    if not lines:
        raise EngineError(f"{relative_label(path)} no contiene comandos VPCS")
    return {"path": path, "lines": lines}


def start_pending_nodes(client, project_id, spec, api_nodes):
    pending = {}
    failures = {}
    started_any = False

    for spec_node in spec["nodes"]:
        name = spec_node["name"]
        node = api_nodes.get(name)
        if node is None:
            failures[name] = f"no aparece en GET /projects/.../nodes"
            print(f"[{name}] ERROR: {failures[name]}")
            continue
        status = str(node.get("status") or "").lower()
        if status == "started":
            print(f"[{name}] ya está arrancado.")
            continue
        node_id = node.get("node_id")
        if not node_id:
            failures[name] = "la API no devolvió node_id"
            print(f"[{name}] ERROR: {failures[name]}")
            continue
        try:
            print(f"[{name}] estado={status or 'desconocido'}; arrancando nodo...")
            client.post(f"/projects/{project_id}/nodes/{node_id}/start")
        except GNS3Error as exc:
            failures[name] = f"no se pudo arrancar: {exc}"
            print(f"[{name}] ERROR: {failures[name]}")
            continue
        started_any = True
        pending[name] = time.monotonic() + node_boot_timeout(spec_node)

    if not started_any:
        return failures, started_any

    print(f"Esperando {START_SETTLE_SECONDS:g} s tras el arranque...")
    time.sleep(START_SETTLE_SECONDS)
    active = dict(pending)
    while active:
        try:
            current = fetch_nodes_by_name(client, project_id)
        except GNS3Error as exc:
            for name in list(active):
                failures[name] = f"no se pudo consultar el estado: {exc}"
                print(f"[{name}] ERROR: {failures[name]}")
            break
        now = time.monotonic()
        for name in list(active):
            node = current.get(name)
            if node is None:
                failures[name] = "desapareció de la lista de nodos"
                active.pop(name)
                print(f"[{name}] ERROR: {failures[name]}")
                continue
            status = str(node.get("status") or "").lower()
            if status == "started":
                print(f"[{name}] estado=started.")
                active.pop(name)
            elif status == "error":
                failures[name] = "GNS3 informó estado 'error' durante el arranque"
                active.pop(name)
                print(f"[{name}] ERROR: {failures[name]}")
            elif now >= active[name]:
                failures[name] = (
                    f"timeout esperando estado 'started' "
                    f"(último estado={status or 'desconocido'})"
                )
                active.pop(name)
                print(f"[{name}] ERROR: {failures[name]}")
        if active:
            time.sleep(START_POLL_SECONDS)
    return failures, started_any


def push_cisco_node(name, api_node, lines, boot_timeout):
    errors = []
    general = []
    save = None
    console = None
    try:
        host, port = get_console(api_node, name)
        print(
            f"[{name}] consola {host}:{port}; esperando arranque "
            f"(máx. {boot_timeout:g} s)...",
            flush=True,
        )
        console = CiscoConsole.open(
            host,
            port,
            name,
            connect_timeout=CONSOLE_CONNECT_TIMEOUT,
            boot_timeout=boot_timeout,
        )
        console.prepare(errors, command_timeout=COMMAND_TIMEOUT)
        print(
            f"[{name}] enviando {len(lines)} líneas de configuración...",
            flush=True,
        )
        console.configure(lines, errors, command_timeout=COMMAND_TIMEOUT)
        print(f"[{name}] configuración enviada; ejecutando write memory...", flush=True)
        save = console.write_memory(errors, timeout=WRITE_MEMORY_TIMEOUT)
        if save["ok"]:
            print(f"[{name}] write memory confirmado con [OK] y prompt final #.")
        else:
            print(f"[{name}] ERROR: {save['error']}")
    except (TelnetError, GNS3Error, OSError, ValueError) as exc:
        general.append(str(exc))
        print(f"[{name}] ERROR: {exc}")
    finally:
        if console is not None:
            console.close()

    ok = bool(save and save["ok"]) and not errors and not general
    return {
        "ok": ok,
        "ios_errors": errors,
        "general_errors": general,
        "save": save,
    }


def push_vpcs_node(name, api_node, lines, boot_timeout):
    console = None
    try:
        host, port = get_console(api_node, name)
        print(
            f"[{name}] consola VPCS {host}:{port}; esperando arranque "
            f"(máx. {boot_timeout:g} s)...",
            flush=True,
        )
        console = VpcsConsole.open(
            host,
            port,
            name,
            connect_timeout=CONSOLE_CONNECT_TIMEOUT,
            boot_timeout=boot_timeout,
        )
        print(
            f"[{name}] aplicando {len(lines)} comando(s) VPCS...",
            flush=True,
        )
        result = console.apply_config(
            lines,
            dhcp_attempts=DHCP_ATTEMPTS,
            dhcp_timeout=DHCP_TIMEOUT,
            dhcp_retry_pause=DHCP_RETRY_PAUSE,
            command_timeout=COMMAND_TIMEOUT,
            log=print,
        )
        if result["ok"]:
            if result["dhcp"]:
                print(
                    f"[{name}] IP obtenida por DHCP: {result['ip']} "
                    "(save confirmado)."
                )
            else:
                print(f"[{name}] configuración estática aplicada (save confirmado).")
        else:
            print(f"[{name}] ERROR: {result['error']}")
        return result
    except (TelnetError, OSError, ValueError) as exc:
        print(f"[{name}] ERROR: {exc}")
        return {
            "ok": False,
            "ip": None,
            "dhcp": False,
            "saved": False,
            "commands": 0,
            "error": str(exc),
        }
    finally:
        if console is not None:
            console.close()


def print_push_summary(results, failures):
    print("\n=== Resumen de push ===")
    failure = bool(failures)
    for name in sorted(failures):
        print(f"{name}: estado=ERROR | arranque: {failures[name]}")
    for name, result in results.items():
        if result["kind"] == "cisco_ios":
            save = result.get("save")
            if save and save["ok"]:
                saved_text = "sí ([OK])"
            elif save:
                saved_text = f"no ({save.get('error')})"
            else:
                saved_text = "no"
            general = "; ".join(result.get("general_errors", []))
            text = (
                f"{name}: estado={'OK' if result['ok'] else 'ERROR'} | "
                f"errores IOS={len(result.get('ios_errors', []))} | "
                f"configuración guardada={saved_text}"
            )
            if general:
                text += f" | incidencia={general}"
        else:
            text = (
                f"{name}: estado={'OK' if result['ok'] else 'ERROR'} | "
                f"DHCP={'sí' if result.get('dhcp') else 'no'} | "
                f"IP={result.get('ip') or 'N/A'} | "
                f"guardado={'sí' if result.get('saved') else 'no'}"
            )
            if result.get("error"):
                text += f" | error={result['error']}"
        if not result["ok"]:
            failure = True
        print(text)
    return failure


def cmd_push(spec_value):
    spec, _spec_path, slug = load_spec(spec_value)
    deployed = load_deployed(slug)
    if deployed.get("project_name") != spec["project"]:
        raise EngineError(
            f"El proyecto de {relative_label(deployed_path(slug))} "
            f"({deployed.get('project_name')!r}) no coincide con el spec "
            f"({spec['project']!r})."
        )
    deployed_nodes = deployed_nodes_by_name(deployed)
    for spec_node in spec["nodes"]:
        if spec_node["name"] not in deployed_nodes:
            raise EngineError(
                f"Falta el nodo '{spec_node['name']}' en deployed.json; "
                "vuelve a ejecutar 'deploy'."
            )

    prepared = {}
    infra_names = []
    for spec_node in spec["nodes"]:
        if is_infra_node(spec_node):
            infra_names.append(spec_node["name"])
            continue
        config = prepare_node_config(
            spec, slug, spec_node, deployed_nodes[spec_node["name"]]
        )
        if config is not None:
            prepared[spec_node["name"]] = config

    if not prepared and not infra_names:
        print("No hay 'config_file' declarados en el spec; nada que aplicar.")
        return 0

    client = GNS3Client()
    project_id = deployed["project_id"]
    try:
        api_nodes = fetch_nodes_by_name(client, project_id)
    except GNS3Error as exc:
        print(f"ERROR: {exc}")
        return 1

    failures, _started_any = start_pending_nodes(client, project_id, spec, api_nodes)
    try:
        api_nodes = fetch_nodes_by_name(client, project_id)
    except GNS3Error as exc:
        print(f"ERROR: no se pudieron refrescar los nodos: {exc}")
        return 1

    results = {}
    cisco_nodes = [
        node for node in spec["nodes"]
        if node["os"] == "cisco_ios" and node["name"] in prepared
    ]
    vpcs_nodes = [
        node for node in spec["nodes"]
        if node["os"] == "vpcs" and node["name"] in prepared
    ]

    spec_by_name = spec_nodes_by_name(spec)
    for name in infra_names:
        if name in failures:
            continue
        node = api_nodes.get(name)
        status = node.get("status") if node else "desconocido"
        template_type = (
            spec_by_name[name].get("template_type") or "infra"
        )
        print(
            f"[{name}] nodo de infraestructura sin consola "
            f"(template_type={template_type}, status={status}); "
            "no se abre Telnet ni se envía configuración."
        )

    for spec_node in cisco_nodes:
        name = spec_node["name"]
        if name in failures or name not in api_nodes:
            if name not in failures:
                failures[name] = "no aparece en la API tras el arranque"
            results[name] = {
                "kind": "cisco_ios",
                "ok": False,
                "ios_errors": [],
                "general_errors": [failures[name]],
                "save": None,
            }
            continue
        config = prepared[name]
        print(f"\n[{name}] configuración: {relative_label(config['path'])}")
        result = push_cisco_node(
            name, api_nodes[name], config["lines"], node_boot_timeout(spec_node)
        )
        result["kind"] = "cisco_ios"
        results[name] = result

    if spec.get("stp_wait_seconds") is not None:
        stp_wait = float(spec["stp_wait_seconds"])
        if stp_wait > 0:
            print(
                f"\nEsperando {stp_wait:g} s (stp_wait_seconds) antes de "
                "configurar los nodos VPCS..."
            )
            time.sleep(stp_wait)

    for spec_node in vpcs_nodes:
        name = spec_node["name"]
        if name in failures or name not in api_nodes:
            if name not in failures:
                failures[name] = "no aparece en la API tras el arranque"
            results[name] = {
                "kind": "vpcs",
                "ok": False,
                "ip": None,
                "dhcp": False,
                "saved": False,
                "error": failures[name],
            }
            continue
        config = prepared[name]
        print(f"\n[{name}] configuración: {relative_label(config['path'])}")
        result = push_vpcs_node(
            name, api_nodes[name], config["lines"], node_boot_timeout(spec_node)
        )
        result["kind"] = "vpcs"
        results[name] = result

    failure = print_push_summary(results, failures)
    return 1 if failure else 0


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def canonical_ifname(name):
    normalized = name.strip().lower().replace(" ", "").replace("-", "")
    replacements = (
        ("tengigabitethernet", "te"),
        ("gigabitethernet", "gi"),
        ("fastethernet", "fa"),
        ("ethernet", "et"),
        ("eth", "et"),
    )
    for long_name, short_name in replacements:
        if normalized.startswith(long_name):
            return short_name + normalized[len(long_name):]
    return normalized


def parse_interface_brief(output):
    rows = {}
    for line in output.splitlines():
        match = IF_BRIEF_RE.match(line)
        if not match:
            continue
        rows[canonical_ifname(match.group(1))] = {
            "name": match.group(1),
            "ip": match.group(2),
            "status": match.group(3).lower(),
            "protocol": match.group(4).lower(),
        }
    return rows


def count_ping_replies(output, target):
    pattern = re.compile(
        r"bytes from\s+" + re.escape(str(target)) + r"(?=[\s:]|$)",
        re.IGNORECASE,
    )
    return len(pattern.findall(output))


def add_check(checks, name, passed, detail=""):
    checks.append(
        {
            "name": name,
            "status": "PASS" if passed else "FAIL",
            "detail": detail,
        }
    )


def open_cisco_for_verify(node, name):
    host, port = get_console(node, name)
    console = CiscoConsole.open(
        host,
        port,
        name,
        connect_timeout=CONSOLE_CONNECT_TIMEOUT,
        boot_timeout=VERIFY_BOOT_TIMEOUT,
    )
    errors = []
    try:
        console.prepare(errors, command_timeout=COMMAND_TIMEOUT)
    except Exception:
        console.close()
        raise
    return console, errors


def open_vpcs_for_verify(node, name):
    host, port = get_console(node, name)
    return VpcsConsole.open(
        host,
        port,
        name,
        connect_timeout=CONSOLE_CONNECT_TIMEOUT,
        boot_timeout=VERIFY_BOOT_TIMEOUT,
    )


def prep_errors_text(errors):
    lines = []
    for entry in errors:
        lines.extend(entry["ios_lines"])
    return "; ".join(lines) if lines else "error desconocido preparando consola"


def run_cisco_iface_up(check, api_nodes, checks):
    node_name = check["node"]
    interface = check["interface"]
    expected_ip = check.get("expected_ip")
    check_name = f"{node_name} {interface} up/up"
    node = api_nodes.get(node_name)
    if node is None:
        add_check(checks, check_name, False, f"nodo '{node_name}' no encontrado en la API")
        return

    console = None
    try:
        console, prep_errors = open_cisco_for_verify(node, node_name)
        output = console.run_command(
            "show ip interface brief",
            timeout=SHOW_TIMEOUT,
            label=f"{node_name} show ip interface brief",
        )
        if prep_errors:
            add_check(
                checks,
                check_name,
                False,
                f"errores preparando consola: {prep_errors_text(prep_errors)}",
            )
            return
        rows = parse_interface_brief(output)
        row = rows.get(canonical_ifname(interface))
        if row is None:
            add_check(
                checks,
                check_name,
                False,
                f"interfaz no encontrada en 'show ip interface brief'; "
                f"salida: {response_fragment(output)}",
            )
            return
        reasons = []
        if row["status"] != "up" or row["protocol"] != "up":
            reasons.append(
                f"estado={row['status']}/{row['protocol']} (se esperaba up/up)"
            )
        expected_text = None
        if expected_ip is not None:
            expected_text = str(ipaddress.IPv4Address(expected_ip))
            if row["ip"] != expected_text:
                reasons.append(
                    f"IP={row['ip']} (se esperaba {expected_text})"
                )
        detail = f"status={row['status']}/{row['protocol']}, IP={row['ip']}"
        if reasons:
            detail += "; " + "; ".join(reasons)
        add_check(checks, check_name, not reasons, detail)
    except (TelnetError, GNS3Error, OSError, ValueError) as exc:
        add_check(checks, check_name, False, str(exc))
    finally:
        if console is not None:
            console.close()


def run_cisco_cmd(check, api_nodes, checks):
    node_name = check["node"]
    command = check["command"]
    timeout = float(check.get("timeout", DEFAULT_CISCO_CMD_TIMEOUT))
    check_name = f"{node_name}: {command}"
    node = api_nodes.get(node_name)
    if node is None:
        add_check(checks, check_name, False, f"nodo '{node_name}' no encontrado en la API")
        return

    console = None
    try:
        console, prep_errors = open_cisco_for_verify(node, node_name)
        output = console.run_command(
            command, timeout=timeout, label=f"{node_name} {command}"
        )
        if prep_errors:
            add_check(
                checks,
                check_name,
                False,
                f"errores preparando consola: {prep_errors_text(prep_errors)}",
            )
            return

        reasons = []
        ios_errors = extract_ios_errors(output)
        if ios_errors:
            reasons.append("errores IOS: " + " | ".join(ios_errors))

        if check.get("must_contain") is not None:
            for token in _string_or_list(
                check["must_contain"], "must_contain", check_name
            ):
                if token not in output:
                    reasons.append(f"falta texto obligatorio: {token!r}")

        if check.get("must_not_contain") is not None:
            for token in _string_or_list(
                check["must_not_contain"], "must_not_contain", check_name
            ):
                if token in output:
                    reasons.append(f"aparece texto prohibido: {token!r}")

        if check.get("regex") is not None:
            for pattern in _string_or_list(check["regex"], "regex", check_name):
                if re.search(pattern, output, re.MULTILINE) is None:
                    reasons.append(f"no coincide la regex: {pattern!r}")

        if reasons:
            detail = "; ".join(reasons)
            detail += f"; salida: {response_fragment(output)}"
            add_check(checks, check_name, False, detail)
        else:
            add_check(
                checks,
                check_name,
                True,
                f"salida válida ({len(output.splitlines())} líneas)",
            )
    except (TelnetError, GNS3Error, OSError, ValueError, re.error) as exc:
        add_check(checks, check_name, False, str(exc))
    finally:
        if console is not None:
            console.close()


def vpcs_show_ip_for_verify(node, name):
    console = None
    try:
        console = open_vpcs_for_verify(node, name)
        return console.show_ip(
            attempts=VPCS_SHOW_IP_ATTEMPTS,
            retry_pause=VPCS_SHOW_IP_RETRY_PAUSE,
            timeout=SHOW_TIMEOUT,
        )
    finally:
        if console is not None:
            console.close()


def describe_ip_result(info, check, reasons):
    gateway_text = str(info["gateway"]) if info["gateway"] is not None else "no detectado"
    detail = f"IP={info['ip']}, gateway={gateway_text}"
    if reasons:
        return detail + "; " + "; ".join(reasons)
    extras = []
    if check.get("subnet") is not None:
        extras.append(f"subred={check['subnet']}")
    if check.get("expected_ip") is not None:
        extras.append(f"IP esperada={check['expected_ip']}")
    if check.get("gateway") is not None:
        extras.append(f"gateway esperado={check['gateway']}")
    if check.get("excluded_start") is not None or check.get("excluded_end") is not None:
        start = check.get("excluded_start", "-")
        end = check.get("excluded_end", "-")
        extras.append(f"fuera de rango excluido {start}-{end}")
    if extras:
        detail += "; " + "; ".join(extras) + " (OK)"
    return detail


def run_vpcs_ip(check, api_nodes, resolved_cache, checks):
    node_name = check["node"]
    check_name = f"{node_name} show ip"
    node = api_nodes.get(node_name)
    if node is None:
        add_check(checks, check_name, False, f"nodo '{node_name}' no encontrado en la API")
        return

    try:
        info = vpcs_show_ip_for_verify(node, node_name)
    except (TelnetError, GNS3Error, OSError, ValueError) as exc:
        add_check(checks, check_name, False, str(exc))
        return

    if info["ip"] is None:
        add_check(checks, check_name, False, info["error"])
        return

    ip = info["ip"]
    resolved_cache[node_name] = ip
    reasons = []

    if check.get("subnet") is not None:
        network = ipaddress.IPv4Network(check["subnet"], strict=False)
        if ip not in network:
            reasons.append(f"IP {ip} fuera de la subred {network}")

    if check.get("expected_ip") is not None:
        expected = ipaddress.IPv4Address(check["expected_ip"])
        if ip != expected:
            reasons.append(f"IP {ip} distinta de la esperada {expected}")

    if check.get("gateway") is not None:
        expected_gateway = ipaddress.IPv4Address(check["gateway"])
        if info["gateway"] != expected_gateway:
            reasons.append(
                f"gateway {info['gateway'] or 'no detectado'} distinto de "
                f"{expected_gateway}"
            )

    start_value = check.get("excluded_start")
    end_value = check.get("excluded_end")
    if start_value is not None or end_value is not None:
        start = ipaddress.IPv4Address(start_value) if start_value is not None else None
        end = ipaddress.IPv4Address(end_value) if end_value is not None else None
        if (start is None or ip >= start) and (end is None or ip <= end):
            reasons.append(
                f"IP {ip} dentro del rango excluido "
                f"{start_value or '-'} - {end_value or '-'}"
            )

    add_check(checks, check_name, not reasons, describe_ip_result(info, check, reasons))


def run_vpcs_ping(check, api_nodes, resolved_cache, checks, infra_names=None):
    origin_name = check["node"]
    raw_target = check["target"]
    min_replies = check.get("min_replies", 2)
    check_name = f"{origin_name} ping {raw_target}"
    infra_names = infra_names or set()

    target = None
    match = TARGET_REF_RE.match(raw_target)
    if match:
        target_node = match.group(1).strip()
        if target_node in infra_names:
            add_check(
                checks,
                check_name,
                False,
                f"no se pudo resolver {raw_target}: '{target_node}' es un nodo "
                "de infraestructura sin consola (NAT/Cloud)",
            )
            return
        if target_node in resolved_cache:
            target = resolved_cache[target_node]
        else:
            node = api_nodes.get(target_node)
            if node is None:
                add_check(
                    checks,
                    check_name,
                    False,
                    f"no se pudo resolver {raw_target}: nodo '{target_node}' "
                    "no encontrado en la API",
                )
                return
            try:
                info = vpcs_show_ip_for_verify(node, target_node)
            except (TelnetError, GNS3Error, OSError, ValueError) as exc:
                add_check(
                    checks,
                    check_name,
                    False,
                    f"no se pudo resolver {raw_target}: {exc}",
                )
                return
            if info["ip"] is None:
                add_check(
                    checks,
                    check_name,
                    False,
                    f"no se pudo resolver {raw_target}: {info['error']}",
                )
                return
            resolved_cache[target_node] = info["ip"]
            target = info["ip"]
        check_name = f"{origin_name} ping {target}"
    else:
        try:
            target = ipaddress.IPv4Address(raw_target)
        except ipaddress.AddressValueError as exc:
            add_check(checks, check_name, False, f"target inválido: {exc}")
            return

    origin = api_nodes.get(origin_name)
    if origin is None:
        add_check(checks, check_name, False, f"nodo '{origin_name}' no encontrado en la API")
        return

    console = None
    try:
        console = open_vpcs_for_verify(origin, origin_name)
        output = console.run_command(
            f"ping {target}",
            timeout=PING_TIMEOUT,
            label=f"{origin_name} ping {target}",
        )
        replies = count_ping_replies(output, target)
        passed = replies >= min_replies
        detail = f"respuestas={replies} (mínimo {min_replies})"
        if not passed:
            detail += f"; salida: {response_fragment(output)}"
        add_check(checks, check_name, passed, detail)
    except (TelnetError, GNS3Error, OSError, ValueError) as exc:
        add_check(checks, check_name, False, str(exc))
    finally:
        if console is not None:
            console.close()


def finalize_verify(slug, checks, project_name, project_id):
    passed = sum(1 for check in checks if check["status"] == "PASS")
    failed = len(checks) - passed
    overall = "PASS" if checks and failed == 0 else "FAIL"
    report = {
        "project_name": project_name,
        "project_id": project_id,
        "overall_status": overall,
        "total_checks": len(checks),
        "passed": passed,
        "failed": failed,
        "checks": checks,
    }
    print()
    print("=" * 72)
    print("RESUMEN DE VERIFICACIÓN DEL LABORATORIO")
    if project_name:
        print(f"Proyecto: {project_name} ({project_id})")
    print("=" * 72)
    for check in checks:
        line = f"{check['status']}: {check['name']}"
        if check["detail"]:
            line += f" | {check['detail']}"
        print(line)
    print("-" * 72)
    print(
        f"RESULTADO FINAL: {overall} | "
        f"{passed}/{len(checks)} comprobaciones PASS | {failed} FAIL"
    )
    path = verify_report_path(slug)
    try:
        write_json(path, report)
    except OSError as exc:
        print(f"ERROR: no se pudo escribir el informe {path}: {exc}")
        return 1
    print(f"Informe JSON guardado en: {relative_label(path)}")
    return 0 if overall == "PASS" else 1


def cmd_verify(spec_value):
    spec, _spec_path, slug = load_spec(spec_value)
    checks = []
    project_name = spec["project"]
    project_id = None
    if not spec["checks"]:
        add_check(
            checks,
            "Lista de comprobaciones declarativa",
            False,
            "el spec no declara 'checks'; agrega una batería de verificaciones",
        )
        return finalize_verify(slug, checks, project_name, project_id)

    try:
        deployed = load_deployed(slug)
        if deployed.get("project_name") != project_name:
            raise EngineError(
                f"El proyecto de deployed.json ({deployed.get('project_name')!r}) "
                f"no coincide con el spec ({project_name!r})."
            )
        project_id = deployed["project_id"]
        client = GNS3Client()
        api_nodes = fetch_nodes_by_name(client, project_id)
    except (EngineError, GNS3Error, OSError, ValueError) as exc:
        add_check(
            checks,
            "Carga de despliegue y consulta de nodos en GNS3",
            False,
            f"{type(exc).__name__}: {exc}",
        )
        return finalize_verify(slug, checks, project_name, project_id)

    infra_names = {
        node_spec["name"]
        for node_spec in spec["nodes"]
        if is_infra_node(node_spec)
    }
    for node_spec in spec["nodes"]:
        name = node_spec["name"]
        check_name = f"Nodo {name} en estado started"
        node = api_nodes.get(name)
        if node is None:
            add_check(
                checks,
                check_name,
                False,
                f"nodo no encontrado en GET /projects/{project_id}/nodes",
            )
            continue
        status = node.get("status")
        if status == "started":
            detail = "status=started"
            if name in infra_names:
                detail += " (nodo sin consola; no se abre Telnet)"
            add_check(checks, check_name, True, detail)
        else:
            add_check(
                checks,
                check_name,
                False,
                f"status={status!r}; no se arranca el nodo",
            )

    if any(check["status"] == "FAIL" for check in checks):
        print(
            "No se continúa: todos los nodos deben estar en estado 'started'. "
            "No se arrancó ningún nodo."
        )
        return finalize_verify(slug, checks, project_name, project_id)

    print(
        f"Ejecutando {len(spec['checks'])} comprobación(es) declarativa(s) "
        f"en {len(spec['nodes'])} nodo(s)..."
    )
    resolved_cache = {}
    for check in spec["checks"]:
        check_type = check["type"]
        if check["node"] in infra_names:
            add_check(
                checks,
                f"{check['node']}: {check_type}",
                False,
                "nodo de infraestructura sin consola (NAT/Cloud); "
                "solo se valida que esté en estado 'started'",
            )
            continue
        if check_type == "cisco_iface_up":
            run_cisco_iface_up(check, api_nodes, checks)
        elif check_type == "cisco_cmd":
            run_cisco_cmd(check, api_nodes, checks)
        elif check_type == "vpcs_ip":
            run_vpcs_ip(check, api_nodes, resolved_cache, checks)
        elif check_type == "vpcs_ping":
            run_vpcs_ping(
                check, api_nodes, resolved_cache, checks, infra_names=infra_names
            )
        else:
            add_check(
                checks,
                f"Check desconocido: {check_type}",
                False,
                "tipo no soportado",
            )
    return finalize_verify(slug, checks, project_name, project_id)


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def cmd_run(spec_value):
    spec, spec_path, _slug = load_spec(spec_value)
    if not spec["checks"]:
        raise SpecError("'checks' debe ser una lista no vacía para 'run'.")
    stages = ("deploy", "push", "verify")
    results = []
    abort_code = None
    total_started = time.perf_counter()
    script = Path(__file__).resolve()

    for index, stage in enumerate(stages, start=1):
        if abort_code is not None:
            results.append((stage, "SKIP", 0.0, "no ejecutada"))
            continue
        print()
        print("=" * 72)
        print(f"ETAPA {index}/{len(stages)}: {stage}")
        print(f"Spec: {relative_label(spec_path)}")
        print("=" * 72, flush=True)

        started = time.perf_counter()
        try:
            completed = subprocess.run(
                [sys.executable, str(script), stage, "--spec", str(spec_path)],
                cwd=str(ROOT),
                env=os.environ.copy(),
                check=False,
            )
        except OSError as exc:
            elapsed = time.perf_counter() - started
            print(f"[{stage}] FAIL - no se pudo iniciar: {exc} ({elapsed:.2f} s)")
            results.append((stage, "FAIL", elapsed, "error al iniciar"))
            abort_code = 1
            continue

        elapsed = time.perf_counter() - started
        if completed.returncode == 0:
            results.append((stage, "PASS", elapsed, ""))
            print(f"[{stage}] PASS ({elapsed:.2f} s)", flush=True)
        else:
            results.append(
                (stage, "FAIL", elapsed, f"código {completed.returncode}")
            )
            print(
                f"[{stage}] FAIL - código de salida {completed.returncode} "
                f"({elapsed:.2f} s). Se detiene la ejecución.",
                flush=True,
            )
            abort_code = completed.returncode

    total_elapsed = time.perf_counter() - total_started
    print()
    print("=" * 72)
    title = "RESUMEN DE EJECUCIÓN (lab_engine)"
    if abort_code is not None:
        title += " (detenida por error)"
    print(title)
    print("=" * 72)
    for stage, status, duration, note in results:
        detail = f"{duration:.2f} s"
        if note:
            detail += f" ({note})"
        print(f"{stage:<8} {status:<4} {detail}")
    print("-" * 72)
    print(f"Tiempo total: {total_elapsed:.2f} s")
    return abort_code if abort_code is not None else 0


# ---------------------------------------------------------------------------
# status y stop
# ---------------------------------------------------------------------------


def cmd_status(spec_value):
    spec, _spec_path, _slug = load_spec(spec_value)
    client = GNS3Client()
    project = find_project(client, spec["project"])
    if project is None:
        print(f"ERROR: no existe el proyecto '{spec['project']}' en GNS3.")
        return 1
    project_id = project.get("project_id")
    if not project_id:
        print(f"ERROR: el proyecto '{spec['project']}' no tiene project_id.")
        return 1
    print(f"Proyecto: {spec['project']} ({project_id})")
    print(f"Estado del proyecto: {project.get('status') or 'desconocido'}")

    nodes = fetch_nodes_by_name(client, project_id)
    spec_by_name = spec_nodes_by_name(spec)
    ordered_names = [node["name"] for node in spec["nodes"]]
    ordered_names.extend(name for name in sorted(nodes) if name not in ordered_names)
    for name in ordered_names:
        node = nodes.get(name)
        if node is None:
            print(f"  - {name}: status=ausente")
            continue
        spec_node = spec_by_name.get(name, {})
        template_type = (
            spec_node.get("template_type")
            or node.get("template_type")
            or node.get("node_type")
            or "desconocido"
        )
        console = (
            f"{node.get('console_host')}:{node.get('console')}"
            if node.get("console_host") and node.get("console") is not None
            else "N/A"
        )
        print(
            f"  - {name}: status={node.get('status') or 'desconocido'}, "
            f"template_type={template_type}, "
            f"compute_id={node.get('compute_id')}, "
            f"console_host={node.get('console_host')}, "
            f"console={node.get('console')} (consola={console})"
        )
    return 0


def cmd_stop(spec_value):
    spec, _spec_path, _slug = load_spec(spec_value)
    client = GNS3Client()
    project = find_project(client, spec["project"])
    if project is None:
        print(f"ERROR: no existe el proyecto '{spec['project']}' en GNS3.")
        return 1
    project_id = project.get("project_id")
    if not project_id:
        print(f"ERROR: el proyecto '{spec['project']}' no tiene project_id.")
        return 1
    if project.get("status") == "closed":
        print(
            f"El proyecto '{spec['project']}' ya está cerrado; "
            "no hay nodos que detener."
        )
        return 0

    nodes = fetch_project_nodes(client, project_id)
    if not nodes:
        print(f"El proyecto '{spec['project']}' no tiene nodos.")
        return 0

    failures = 0
    stopped_count = 0
    spec_by_name = spec_nodes_by_name(spec)
    for node in nodes:
        if not isinstance(node, dict):
            continue
        name = node.get("name") or node.get("node_id")
        node_id = node.get("node_id")
        status = str(node.get("status") or "").lower()
        spec_node = spec_by_name.get(name, {})
        template_type = str(
            spec_node.get("template_type")
            or node.get("template_type")
            or ""
        ).lower()
        role = str(spec_node.get("role") or node.get("role") or "").lower()
        no_console = template_type in ("nat", "cloud") or role == "infra"
        if not node_id:
            print(f"  - {name}: ERROR sin node_id")
            failures += 1
            continue
        if status == "stopped":
            print(f"  - {name}: ya estaba detenido.")
            continue
        try:
            client.post(f"/projects/{project_id}/nodes/{node_id}/stop")
        except GNS3Error as exc:
            if no_console:
                print(
                    f"  - {name}: parada no soportada para nodo sin consola "
                    f"({template_type or 'infra'}); se ignora el error: {exc}"
                )
                continue
            print(f"  - {name}: ERROR al detener: {exc}")
            failures += 1
            continue
        print(
            f"  - {name}: detenido (estado previo={status or 'desconocido'}, "
            f"project_id={project_id})."
        )
        stopped_count += 1

    print(
        f"\nProyecto '{spec['project']}': {stopped_count} nodo(s) detenido(s), "
        f"{failures} error(es). Solo se actuó sobre project_id={project_id}."
    )
    return 1 if failures else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="lab_engine.py",
        description=(
            "Motor genérico para desplegar, configurar y verificar laboratorios "
            "GNS3 a partir de topologies/<slug>.yaml."
        ),
        epilog=(
            "El esquema exacto del spec está documentado en el docstring de "
            "scripts/lab_engine.py y en AGENTS.md."
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        metavar="{deploy,push,verify,run,status,stop}",
    )
    descriptions = {
        "deploy": "Crea/abre el proyecto y los nodos/enlaces idempotentemente; "
        "guarda docs/runs/<slug>/deployed.json.",
        "push": "Arranca nodos no iniciados, aplica config_file (Cisco y VPCS) "
        "y guarda las configuraciones.",
        "verify": "Verificación de solo lectura; ejecuta checks y guarda "
        "docs/runs/<slug>/verify_report.json.",
        "run": "Encadena deploy, push y verify deteniéndose en el primer fallo.",
        "status": "Lista estado, console_host y consola de los nodos del proyecto.",
        "stop": "Detiene solo los nodos del proyecto indicado por el spec.",
    }
    for name in ("deploy", "push", "verify", "run", "status", "stop"):
        sub = subparsers.add_parser(
            name,
            help=descriptions[name],
            description=descriptions[name],
        )
        sub.add_argument(
            "--spec",
            required=True,
            metavar="topologies/<slug>.yaml",
            help="Ruta al YAML del laboratorio.",
        )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "deploy": cmd_deploy,
        "push": cmd_push,
        "verify": cmd_verify,
        "run": cmd_run,
        "status": cmd_status,
        "stop": cmd_stop,
    }
    try:
        return handlers[args.command](args.spec)
    except (EngineError, GNS3Error, TelnetError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
