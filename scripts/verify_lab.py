#!/usr/bin/env python3
"""Verifica en modo solo lectura el laboratorio Router-on-a-Stick y genera un informe."""

import base64
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TOPOLOGY_PATH = ROOT / "topologies" / "roas_piloto.yaml"
DEPLOYED_PATH = ROOT / "docs" / "deployed_lab.json"
REPORT_PATH = ROOT / "docs" / "verify_report.json"

DEFAULT_URL = "http://127.0.0.1:3080/v2"
HTTP_TIMEOUT = 30
REQUIRED_NODES = ("R1", "SW1", "PC1", "PC2")
CONSOLE_CONNECT_TIMEOUT = 45
SHOW_TIMEOUT = 30
PING_TIMEOUT = 30
PROMPT_NEWLINE_INTERVAL = 2.0
DRAIN_TIMEOUT = 0.2
VPCS_SHOW_IP_ATTEMPTS = 2
VPCS_SHOW_IP_RETRY_PAUSE = 1.0

IAC = 0xFF
DONT = 0xFE
DO = 0xFD
WONT = 0xFC
WILL = 0xFB
SB = 0xFA
SE = 0xF0

ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-_])")
IP_MASK_RE = re.compile(
    r"^\s*IP(?:/MASK)?\s*:\s*(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?",
    re.IGNORECASE | re.MULTILINE,
)
GATEWAY_RE = re.compile(
    r"^\s*GATEWAY\s*:\s*(\d{1,3}(?:\.\d{1,3}){3})",
    re.IGNORECASE | re.MULTILINE,
)
IF_BRIEF_RE = re.compile(
    r"^\s*(\S+)\s+(\S+)\s+(?:YES|NO)\s+\S+\s+"
    r"(up|down|administratively down)\s+(up|down)\s*$",
    re.IGNORECASE,
)
VLAN_ROW_RE = re.compile(r"^\s*(\d+)\s+(\S+)\s+(\S+)(?:\s+(.*))?$")


class GNS3Error(RuntimeError):
    """Error de comunicación con la API de GNS3."""


class VerifyError(RuntimeError):
    """Error de conexión, consola o formato de salida."""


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
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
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
            raise GNS3Error(f"{method} {path}: tiempo de espera agotado ({HTTP_TIMEOUT}s)") from exc

        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GNS3Error(f"{method} {path}: respuesta que no es JSON válido: {exc}") from exc

    def get(self, path):
        return self.request("GET", path)


def load_inputs():
    try:
        topology = yaml.safe_load(TOPOLOGY_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise VerifyError(f"No existe la topología: {TOPOLOGY_PATH}") from exc
    except yaml.YAMLError as exc:
        raise VerifyError(f"YAML inválido en {TOPOLOGY_PATH}: {exc}") from exc
    try:
        deployed = json.loads(DEPLOYED_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise VerifyError(f"No existe el despliegue: {DEPLOYED_PATH}") from exc
    except json.JSONDecodeError as exc:
        raise VerifyError(f"JSON inválido en {DEPLOYED_PATH}: {exc}") from exc

    if not isinstance(topology, dict) or not isinstance(deployed, dict):
        raise VerifyError("La topología y el despliegue deben ser objetos")
    if not deployed.get("project_id"):
        raise VerifyError("docs/deployed_lab.json no contiene project_id")
    return topology, deployed


def build_vlans(raw_vlans):
    vlans = []
    for vlan in raw_vlans:
        net = ipaddress.IPv4Network(vlan["subnet"], strict=False)
        vlans.append(
            {
                "vlan_id": int(vlan["vlan_id"]),
                "network": net,
                "gateway": ipaddress.IPv4Address(vlan["gateway"]),
                "excluded_start": ipaddress.IPv4Address(vlan["excluded"]["start"]),
                "excluded_end": ipaddress.IPv4Address(vlan["excluded"]["end"]),
            }
        )
    return vlans


def build_pc_vlans(topology):
    pc_vlans = {}
    for node in topology.get("nodes", []):
        name = node.get("name")
        if name in ("PC1", "PC2") and "vlan_id" in node:
            pc_vlans[name] = int(node["vlan_id"])
    missing = [name for name in ("PC1", "PC2") if name not in pc_vlans]
    if missing:
        raise VerifyError(f"Falta vlan_id para: {', '.join(missing)}")
    return pc_vlans


def find_trunk_interfaces(links):
    result = {}
    for node_name in ("R1", "SW1"):
        matches = []
        for link in links:
            endpoints = link.get("endpoints", [])
            by_name = {endpoint.get("node"): endpoint for endpoint in endpoints}
            if "R1" in by_name and "SW1" in by_name:
                interface_name = by_name[node_name].get("interface_name")
                if interface_name:
                    matches.append(interface_name)
        if len(matches) != 1:
            raise VerifyError(
                f"Se esperaba una interfaz de {node_name} en el enlace R1-SW1; encontradas: {matches}"
            )
        result[node_name] = matches[0]
    return result["R1"], result["SW1"]


def find_access_ports(links, pc_vlans):
    result = {}
    for link in links:
        endpoints = link.get("endpoints", [])
        sw1_endpoint = next(
            (endpoint for endpoint in endpoints if endpoint.get("node") == "SW1"), None
        )
        if sw1_endpoint is None:
            continue
        for endpoint in endpoints:
            pc_name = endpoint.get("node")
            if pc_name in pc_vlans:
                interface_name = sw1_endpoint.get("interface_name")
                if interface_name:
                    result[pc_name] = {
                        "interface": interface_name,
                        "vlan_id": pc_vlans[pc_name],
                    }
    missing = [name for name in ("PC1", "PC2") if name not in result]
    if missing:
        raise VerifyError(f"Faltan puertos de acceso de SW1 para: {', '.join(missing)}")
    return result


def fetch_nodes(client, project_id):
    nodes = client.get(f"/projects/{project_id}/nodes")
    if not isinstance(nodes, list):
        raise GNS3Error("GET de nodos no devolvió una lista")
    return {node["name"]: node for node in nodes if isinstance(node, dict) and node.get("name")}


def get_console(node, name):
    host = node.get("console_host")
    port = node.get("console")
    if not host or port is None:
        raise VerifyError(f"{name}: la API no devolvió console_host/console")
    try:
        return str(host), int(port)
    except (TypeError, ValueError) as exc:
        raise VerifyError(f"{name}: puerto de consola inválido: {port!r}") from exc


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


def last_nonempty_line(text):
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def fragment(text, limit=240):
    compact = " ".join(text.split())
    if len(compact) > limit:
        compact = compact[:limit] + "..."
    return compact


def parse_vpcs_show_ip(output):
    ip = None
    gateway = None
    match = IP_MASK_RE.search(output)
    if match:
        try:
            candidate = ipaddress.IPv4Address(match.group(1))
            if not candidate.is_unspecified:
                ip = candidate
        except ipaddress.AddressValueError:
            pass
    match = GATEWAY_RE.search(output)
    if match:
        try:
            candidate = ipaddress.IPv4Address(match.group(1))
            if not candidate.is_unspecified:
                gateway = candidate
        except ipaddress.AddressValueError:
            pass
    return ip, gateway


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


def parse_vlan_list(tokens):
    vlans = set()
    for token in " ".join(tokens).split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            start, end = token.split("-", 1)
            if start.strip().isdigit() and end.strip().isdigit():
                vlans.update(range(int(start), int(end) + 1))
        elif token.isdigit():
            vlans.add(int(token))
    return vlans


def parse_trunk_output(output, trunk_interface):
    target = canonical_ifname(trunk_interface)
    active = False
    forwarding = set()
    section = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()

        if lower.startswith("port") and "mode" in lower and "encapsulation" in lower:
            section = "header"
            continue
        if lower.startswith("port") and "vlans" in lower:
            if "forwarding" in lower:
                section = "forwarding"
            elif "allowed" in lower:
                section = "allowed"
            else:
                section = "other"
            continue

        parts = line.split()
        if not parts or canonical_ifname(parts[0]) != target:
            continue
        if section == "header" and len(parts) >= 5:
            encapsulation = parts[2].lower()
            status = parts[3].lower()
            if status == "trunking" and encapsulation.startswith("802.1q"):
                active = True
        elif section == "forwarding":
            forwarding |= parse_vlan_list(parts[1:])

    return active, forwarding


def extract_vlan_ports(text):
    ports = []
    for token in re.split(r"[,\s]+", text):
        token = token.strip()
        if re.match(r"^[A-Za-z]+[0-9]", token):
            ports.append(canonical_ifname(token))
    return ports


def parse_vlan_brief(output):
    ports_by_vlan = {}
    current_vlan = None
    for raw_line in output.splitlines():
        match = VLAN_ROW_RE.match(raw_line)
        if match:
            current_vlan = int(match.group(1))
            ports = ports_by_vlan.setdefault(current_vlan, set())
            ports.update(extract_vlan_ports(match.group(4) or ""))
            continue
        if current_vlan is not None and raw_line[:1].isspace():
            ports_by_vlan[current_vlan].update(extract_vlan_ports(raw_line))
    return ports_by_vlan


def count_ping_replies(output, target):
    pattern = re.compile(
        r"bytes from\s+" + re.escape(str(target)) + r"(?=[\s:]|$)",
        re.IGNORECASE,
    )
    return len(pattern.findall(output))


def contains_ip(text, ip):
    pattern = re.compile(r"(?<![\d.])" + re.escape(str(ip)) + r"(?![\d.])")
    return pattern.search(text) is not None


class TelnetClient:
    """Cliente Telnet mínimo sobre socket con limpieza de IAC y ANSI."""

    def __init__(self, host, port, timeout=3.0):
        self.host = host
        self.port = port
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self._state = "data"
        self._negotiation = None

    def _send_raw(self, data):
        self.sock.sendall(data)

    def _feed(self, data):
        output = bytearray()
        for byte in data:
            if self._state == "data":
                if byte == IAC:
                    self._state = "iac"
                else:
                    output.append(byte)
            elif self._state == "iac":
                if byte == IAC:
                    output.append(IAC)
                    self._state = "data"
                elif byte in (DO, DONT, WILL, WONT):
                    self._negotiation = byte
                    self._state = "option"
                elif byte == SB:
                    self._state = "sb"
                else:
                    self._state = "data"
            elif self._state == "option":
                option = byte
                if self._negotiation == DO:
                    self._send_raw(bytes((IAC, WONT, option)))
                elif self._negotiation == WILL:
                    self._send_raw(bytes((IAC, DONT, option)))
                self._state = "data"
            elif self._state == "sb":
                if byte == IAC:
                    self._state = "sb_iac"
            elif self._state == "sb_iac":
                if byte == SE:
                    self._state = "data"
                elif byte == IAC:
                    self._state = "sb"
                else:
                    self._state = "sb"
        return bytes(output)

    def recv_text(self, timeout=0.25):
        try:
            self.sock.settimeout(max(0.01, timeout))
            chunk = self.sock.recv(4096)
        except socket.timeout:
            return ""
        except OSError as exc:
            raise VerifyError(f"Error leyendo consola {self.host}:{self.port}: {exc}") from exc
        if not chunk:
            raise VerifyError(f"La consola {self.host}:{self.port} cerró la conexión")
        try:
            clean = self._feed(chunk)
        except OSError as exc:
            raise VerifyError(
                f"Error respondiendo a negociación Telnet en {self.host}:{self.port}: {exc}"
            ) from exc
        if not clean:
            return ""
        text = clean.decode("utf-8", errors="ignore")
        return ANSI_RE.sub("", text)

    def drain_buffer(self, timeout=DRAIN_TIMEOUT):
        """Lee y descarta cualquier dato pendiente hasta que el socket quede en silencio."""
        while True:
            try:
                self.sock.settimeout(max(0.01, timeout))
                chunk = self.sock.recv(4096)
            except socket.timeout:
                return
            except OSError as exc:
                raise VerifyError(
                    f"Error vaciando consola {self.host}:{self.port}: {exc}"
                ) from exc
            if not chunk:
                raise VerifyError(f"La consola {self.host}:{self.port} cerró la conexión")
            try:
                self._feed(chunk)
            except OSError as exc:
                raise VerifyError(
                    f"Error respondiendo a negociación Telnet en {self.host}:{self.port}: {exc}"
                ) from exc

    def send_line(self, line=""):
        try:
            self.sock.sendall((line + "\r\n").encode("utf-8"))
        except OSError as exc:
            raise VerifyError(f"Error escribiendo en consola {self.host}:{self.port}: {exc}") from exc

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def open_console(host, port, deadline, label):
    last_error = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f" ({last_error})" if last_error else ""
            raise VerifyError(f"{label}: no se pudo conectar a {host}:{port}{detail}")
        try:
            return TelnetClient(host, port, timeout=min(3.0, remaining))
        except OSError as exc:
            last_error = exc
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def wait_for_prompt(client, deadline, suffixes, label):
    buffer = ""
    next_newline = 0.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_newline:
            client.send_line()
            next_newline = now + PROMPT_NEWLINE_INTERVAL
        chunk = client.recv_text(0.25)
        if not chunk:
            continue
        buffer += chunk
        if last_nonempty_line(buffer).endswith(suffixes):
            return buffer
    detail = fragment(buffer)
    suffix_text = f"; salida: {detail}" if detail else ""
    raise VerifyError(f"{label}: timeout esperando prompt{suffix_text}")


def normalize_command_text(text):
    """Normaliza espacios y mayúsculas para comparar el eco de un comando."""
    return re.sub(r"\s+", " ", text).strip().lower()


def find_echo_line(lines, command):
    target = normalize_command_text(command)
    if not target:
        return None
    for index, line in enumerate(lines):
        normalized = normalize_command_text(line)
        if normalized == target or normalized.endswith(target):
            return index
    for index, line in enumerate(lines):
        normalized = normalize_command_text(line)
        if normalized and target in normalized:
            return index
    return None


def strip_command_echo_and_prompt(raw, command, prompt_suffixes):
    """Devuelve solo la salida real: sin el eco del comando ni el prompt final."""
    lines = raw.splitlines()
    echo_index = find_echo_line(lines, command)
    if echo_index is not None:
        lines = lines[echo_index + 1:]

    for index in range(len(lines) - 1, -1, -1):
        stripped = lines[index].strip()
        if not stripped:
            continue
        prompt_suffix = next(
            (suffix for suffix in prompt_suffixes if stripped.endswith(suffix)),
            None,
        )
        if prompt_suffix is not None:
            lines[index] = stripped[: -len(prompt_suffix)].rstrip()
        break
    return "\n".join(lines).strip()


def read_until_prompt(
    client,
    deadline,
    suffixes,
    label,
    echo_command=None,
    require_output=False,
):
    buffer = ""
    echo_target = (
        normalize_command_text(echo_command) if echo_command is not None else None
    )
    echo_seen = echo_target is None

    while time.monotonic() < deadline:
        chunk = client.recv_text(0.25)
        if not chunk:
            continue
        buffer += chunk

        if not echo_seen and echo_target in normalize_command_text(buffer):
            echo_seen = True
        if not echo_seen:
            continue

        if last_nonempty_line(buffer).endswith(suffixes):
            if echo_command is None:
                return buffer
            cleaned = strip_command_echo_and_prompt(buffer, echo_command, suffixes)
            if require_output and not cleaned:
                raise VerifyError(
                    f"{label}: se recibió el prompt sin salida del comando "
                    f"'{echo_command}'"
                )
            return cleaned

    detail = fragment(buffer)
    if echo_command is not None and not echo_seen:
        reason = f"no se recibió el eco de '{echo_command}'"
    else:
        reason = "timeout esperando prompt"
    suffix_text = f"; salida: {detail}" if detail else ""
    raise VerifyError(f"{label}: {reason}{suffix_text}")


def run_command(
    client,
    command,
    prompt_suffix,
    label,
    timeout=SHOW_TIMEOUT,
    require_output=False,
):
    client.drain_buffer()
    client.send_line(command)
    return read_until_prompt(
        client,
        time.monotonic() + timeout,
        (prompt_suffix,),
        label,
        echo_command=command,
        require_output=require_output,
    )


def connect_cisco(node, name):
    host, port = get_console(node, name)
    deadline = time.monotonic() + CONSOLE_CONNECT_TIMEOUT
    client = open_console(host, port, deadline, name)
    try:
        initial = wait_for_prompt(client, deadline, (">", "#"), name)
        if last_nonempty_line(initial).endswith(">"):
            run_command(client, "enable", "#", f"{name} enable")
        run_command(client, "terminal length 0", "#", f"{name} terminal length 0")
        client.drain_buffer()
    except Exception:
        client.close()
        raise
    return client


def connect_vpcs(node, name):
    host, port = get_console(node, name)
    deadline = time.monotonic() + CONSOLE_CONNECT_TIMEOUT
    client = open_console(host, port, deadline, name)
    try:
        wait_for_prompt(client, deadline, (">",), name)
    except Exception:
        client.close()
        raise
    return client


def add_check(checks, name, passed, detail=""):
    checks.append(
        {
            "name": name,
            "status": "PASS" if passed else "FAIL",
            "detail": detail,
        }
    )


def add_pc_address_failures(checks, name, vlan, reason):
    add_check(checks, f"{name} show ip", False, reason)
    add_check(checks, f"{name} IP en subred VLAN {vlan['vlan_id']}", False, reason)
    add_check(
        checks, f"{name} IP fuera de rango excluido VLAN {vlan['vlan_id']}", False, reason
    )
    add_check(checks, f"{name} gateway VLAN {vlan['vlan_id']}", False, reason)


def verify_vpcs_address(name, node, vlan, checks):
    info = {"ip": None, "gateway": None}
    client = None
    outputs = []
    last_error = None
    ip = None
    gateway = None
    try:
        client = connect_vpcs(node, name)
        for attempt in range(1, VPCS_SHOW_IP_ATTEMPTS + 1):
            try:
                output = run_command(
                    client,
                    "show ip",
                    ">",
                    f"{name} show ip",
                    require_output=True,
                )
            except (VerifyError, OSError, ValueError) as exc:
                last_error = str(exc)
            else:
                last_error = None
                outputs.append(output)
                ip, gateway = parse_vpcs_show_ip(output)
                if ip is not None:
                    break
            if attempt < VPCS_SHOW_IP_ATTEMPTS:
                time.sleep(VPCS_SHOW_IP_RETRY_PAUSE)
    except (VerifyError, OSError, ValueError) as exc:
        add_pc_address_failures(checks, name, vlan, str(exc))
        return info
    finally:
        if client is not None:
            client.close()

    info["ip"] = ip
    info["gateway"] = gateway
    if ip is None:
        last_output = outputs[-1] if outputs else ""
        if last_error:
            reason = (
                f"no se obtuvo una IPv4 válida en 'show ip' tras "
                f"{VPCS_SHOW_IP_ATTEMPTS} intentos: {last_error}"
            )
            if last_output:
                reason += f"; última salida: {fragment(last_output)}"
        elif not last_output.strip():
            reason = (
                f"salida vacía de 'show ip' tras {VPCS_SHOW_IP_ATTEMPTS} intentos"
            )
        else:
            reason = (
                f"no se encontró una IPv4 válida en 'show ip' tras "
                f"{VPCS_SHOW_IP_ATTEMPTS} intentos; salida: {fragment(last_output)}"
            )
        add_pc_address_failures(checks, name, vlan, reason)
        return info

    gateway_text = str(gateway) if gateway is not None else "no detectado"
    add_check(checks, f"{name} show ip", True, f"IP={ip}, gateway={gateway_text}")

    in_subnet = ip in vlan["network"]
    add_check(
        checks,
        f"{name} IP en subred VLAN {vlan['vlan_id']}",
        in_subnet,
        f"IP={ip}; subred esperada={vlan['network']}",
    )

    in_excluded = vlan["excluded_start"] <= ip <= vlan["excluded_end"]
    add_check(
        checks,
        f"{name} IP fuera de rango excluido VLAN {vlan['vlan_id']}",
        not in_excluded,
        f"IP={ip}; rango excluido={vlan['excluded_start']}-{vlan['excluded_end']}",
    )

    gateway_ok = gateway is not None and gateway == vlan["gateway"]
    add_check(
        checks,
        f"{name} gateway VLAN {vlan['vlan_id']}",
        gateway_ok,
        f"esperado={vlan['gateway']}; obtenido={gateway_text}",
    )
    return info


def verify_pc1_pings(pc1_node, pc2_ip, vlans, checks):
    gateway_targets = [
        (
            f"PC1 ping gateway VLAN {vlan['vlan_id']} ({vlan['gateway']})",
            str(vlan["gateway"]),
        )
        for vlan in vlans
    ]
    if pc2_ip is not None:
        pc2_check = f"PC1 ping PC2 ({pc2_ip})"
        all_targets = gateway_targets + [(pc2_check, str(pc2_ip))]
    else:
        pc2_check = "PC1 ping PC2"
        all_targets = list(gateway_targets)

    client = None
    try:
        client = connect_vpcs(pc1_node, "PC1")
    except (VerifyError, OSError, ValueError) as exc:
        for check_name, _ in all_targets:
            add_check(checks, check_name, False, str(exc))
        if pc2_ip is None:
            add_check(checks, pc2_check, False, "IP actual de PC2 no disponible")
        return

    try:
        for check_name, target in all_targets:
            try:
                output = run_command(
                    client,
                    f"ping {target}",
                    ">",
                    f"PC1 ping {target}",
                    timeout=PING_TIMEOUT,
                )
            except (VerifyError, OSError, ValueError) as exc:
                add_check(checks, check_name, False, str(exc))
                continue
            replies = count_ping_replies(output, target)
            passed = replies >= 2
            detail = f"respuestas={replies} (mínimo 2)"
            if not passed:
                detail += f"; salida: {fragment(output)}"
            add_check(checks, check_name, passed, detail)
    finally:
        client.close()

    if pc2_ip is None:
        add_check(checks, pc2_check, False, "IP actual de PC2 no disponible")


def r1_interface_check_name(interface):
    return f"R1 {interface} up/up"


def r1_subinterface_ip_check_name(subinterface, gateway):
    return f"R1 {subinterface} IP gateway {gateway}"


def r1_binding_check_name(pc_name):
    return f"R1 DHCP binding {pc_name}"


def add_r1_interface_failures(checks, trunk_interface, subinterfaces, reason):
    add_check(checks, r1_interface_check_name(trunk_interface), False, reason)
    for vlan, subinterface in subinterfaces:
        add_check(checks, r1_interface_check_name(subinterface), False, reason)
        add_check(
            checks,
            r1_subinterface_ip_check_name(subinterface, vlan["gateway"]),
            False,
            reason,
        )


def add_r1_binding_failures(checks, reason):
    for pc_name in ("PC1", "PC2"):
        add_check(checks, r1_binding_check_name(pc_name), False, reason)


def verify_r1(node, trunk_interface, vlans, pc_infos, checks):
    subinterfaces = [
        (vlan, f"{trunk_interface}.{vlan['vlan_id']}") for vlan in vlans
    ]
    client = None
    try:
        client = connect_cisco(node, "R1")
    except (VerifyError, OSError, ValueError) as exc:
        reason = str(exc)
        add_r1_interface_failures(checks, trunk_interface, subinterfaces, reason)
        add_r1_binding_failures(checks, reason)
        return

    try:
        try:
            brief = run_command(
                client,
                "show ip interface brief",
                "#",
                "R1 show ip interface brief",
            )
        except (VerifyError, OSError, ValueError) as exc:
            add_r1_interface_failures(checks, trunk_interface, subinterfaces, str(exc))
        else:
            rows = parse_interface_brief(brief)
            trunk_row = rows.get(canonical_ifname(trunk_interface))
            trunk_check = r1_interface_check_name(trunk_interface)
            if trunk_row is None:
                add_check(
                    checks,
                    trunk_check,
                    False,
                    f"interfaz no encontrada en 'show ip interface brief'; salida: {fragment(brief)}",
                )
            else:
                trunk_ok = (
                    trunk_row["status"] == "up" and trunk_row["protocol"] == "up"
                )
                add_check(
                    checks,
                    trunk_check,
                    trunk_ok,
                    f"status={trunk_row['status']}, protocol={trunk_row['protocol']}",
                )

            for vlan, subinterface in subinterfaces:
                row = rows.get(canonical_ifname(subinterface))
                up_check = r1_interface_check_name(subinterface)
                ip_check = r1_subinterface_ip_check_name(
                    subinterface, vlan["gateway"]
                )
                if row is None:
                    add_check(
                        checks,
                        up_check,
                        False,
                        f"subinterfaz no encontrada en 'show ip interface brief'; salida: {fragment(brief)}",
                    )
                    add_check(checks, ip_check, False, "subinterfaz no encontrada")
                    continue
                up_ok = row["status"] == "up" and row["protocol"] == "up"
                add_check(
                    checks,
                    up_check,
                    up_ok,
                    f"status={row['status']}, protocol={row['protocol']}",
                )
                expected_ip = str(vlan["gateway"])
                ip_ok = row["ip"] == expected_ip
                add_check(
                    checks,
                    ip_check,
                    ip_ok,
                    f"esperada={expected_ip}; obtenida={row['ip']}",
                )

        try:
            bindings = run_command(
                client,
                "show ip dhcp binding",
                "#",
                "R1 show ip dhcp binding",
            )
        except (VerifyError, OSError, ValueError) as exc:
            add_r1_binding_failures(checks, str(exc))
        else:
            for pc_name in ("PC1", "PC2"):
                ip = pc_infos.get(pc_name, {}).get("ip")
                check_name = r1_binding_check_name(pc_name)
                if ip is None:
                    add_check(
                        checks,
                        check_name,
                        False,
                        f"IP actual de {pc_name} no disponible",
                    )
                    continue
                present = contains_ip(bindings, ip)
                detail = (
                    f"IP={ip} {'presente' if present else 'ausente'} "
                    "en 'show ip dhcp binding'"
                )
                if not present:
                    detail += f"; salida: {fragment(bindings)}"
                add_check(checks, check_name, present, detail)
    finally:
        client.close()


def sw1_trunk_check_name(interface):
    return f"SW1 {interface} trunk activo 802.1q"


def sw1_forwarding_check_name(interface, vlan_id):
    return f"SW1 {interface} reenvía VLAN {vlan_id}"


def sw1_access_check_name(port, vlan_id, pc_name):
    return f"SW1 {port} en VLAN {vlan_id} ({pc_name})"


def add_sw1_trunk_failures(checks, trunk_interface, vlan_ids, reason):
    add_check(checks, sw1_trunk_check_name(trunk_interface), False, reason)
    for vlan_id in vlan_ids:
        add_check(
            checks,
            sw1_forwarding_check_name(trunk_interface, vlan_id),
            False,
            reason,
        )


def add_sw1_access_failures(checks, access_items, reason):
    for pc_name, port, vlan_id in access_items:
        add_check(checks, sw1_access_check_name(port, vlan_id, pc_name), False, reason)


def verify_sw1(node, trunk_interface, access_ports, vlans, checks):
    vlan_ids = [vlan["vlan_id"] for vlan in vlans]
    access_items = [
        (pc_name, access_ports[pc_name]["interface"], access_ports[pc_name]["vlan_id"])
        for pc_name in ("PC1", "PC2")
    ]
    client = None
    try:
        client = connect_cisco(node, "SW1")
    except (VerifyError, OSError, ValueError) as exc:
        reason = str(exc)
        add_sw1_trunk_failures(checks, trunk_interface, vlan_ids, reason)
        add_sw1_access_failures(checks, access_items, reason)
        return

    try:
        try:
            trunk_output = run_command(
                client,
                "show interfaces trunk",
                "#",
                "SW1 show interfaces trunk",
            )
        except (VerifyError, OSError, ValueError) as exc:
            add_sw1_trunk_failures(checks, trunk_interface, vlan_ids, str(exc))
        else:
            active, forwarding = parse_trunk_output(trunk_output, trunk_interface)
            trunk_check = sw1_trunk_check_name(trunk_interface)
            if active:
                add_check(
                    checks,
                    trunk_check,
                    True,
                    "modo trunking, encapsulación 802.1q",
                )
            else:
                add_check(
                    checks,
                    trunk_check,
                    False,
                    "no se detectó estado trunking 802.1q; "
                    f"salida: {fragment(trunk_output)}",
                )
            for vlan_id in vlan_ids:
                forwarded = vlan_id in forwarding
                detail = (
                    f"VLANs reenviadas={sorted(forwarding)}; esperada={vlan_id}"
                )
                if not forwarded:
                    detail += f"; salida: {fragment(trunk_output)}"
                add_check(
                    checks,
                    sw1_forwarding_check_name(trunk_interface, vlan_id),
                    forwarded,
                    detail,
                )

        try:
            vlan_output = run_command(
                client,
                "show vlan brief",
                "#",
                "SW1 show vlan brief",
            )
        except (VerifyError, OSError, ValueError) as exc:
            add_sw1_access_failures(checks, access_items, str(exc))
        else:
            ports_by_vlan = parse_vlan_brief(vlan_output)
            for pc_name, port, vlan_id in access_items:
                port_key = canonical_ifname(port)
                actual_vlans = sorted(
                    vlan
                    for vlan, ports in ports_by_vlan.items()
                    if port_key in ports
                )
                passed = port_key in ports_by_vlan.get(vlan_id, set())
                detail = (
                    f"puerto={port}; VLAN esperada={vlan_id}; "
                    f"VLANs detectadas={actual_vlans or 'ninguna'}"
                )
                if not passed:
                    detail += f"; salida: {fragment(vlan_output)}"
                add_check(
                    checks,
                    sw1_access_check_name(port, vlan_id, pc_name),
                    passed,
                    detail,
                )
    finally:
        client.close()


def write_report(report):
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def print_summary(report):
    print()
    print("=" * 72)
    print("RESUMEN DE VERIFICACIÓN DEL LABORATORIO")
    if report["project_name"]:
        print(f"Proyecto: {report['project_name']} ({report['project_id']})")
    print("=" * 72)
    for check in report["checks"]:
        line = f"{check['status']}: {check['name']}"
        if check["detail"]:
            line += f" | {check['detail']}"
        print(line)
    print("-" * 72)
    print(
        f"RESULTADO FINAL: {report['overall_status']} | "
        f"{report['passed']}/{report['total_checks']} comprobaciones PASS | "
        f"{report['failed']} FAIL"
    )


def finalize(checks, project_name=None, project_id=None):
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
    print_summary(report)
    try:
        write_report(report)
    except OSError as exc:
        print(f"ERROR: no se pudo escribir el informe {REPORT_PATH}: {exc}")
        return 1
    try:
        report_label = REPORT_PATH.relative_to(ROOT).as_posix()
    except ValueError:
        report_label = str(REPORT_PATH)
    print(f"Informe JSON guardado en {report_label}")
    return 0 if overall == "PASS" else 1


def main():
    checks = []
    project_name = None
    project_id = None

    try:
        topology, deployed = load_inputs()
        project_name = deployed.get("project_name") or topology.get("project")
        project_id = deployed["project_id"]
        vlans = build_vlans(topology["vlans"])
        vlans_by_id = {vlan["vlan_id"]: vlan for vlan in vlans}
        pc_vlans = build_pc_vlans(topology)
        for pc_name, vlan_id in pc_vlans.items():
            if vlan_id not in vlans_by_id:
                raise VerifyError(
                    f"{pc_name}: vlan_id {vlan_id} no existe en 'vlans' de la topología"
                )
        r1_trunk, sw1_trunk = find_trunk_interfaces(deployed.get("links", []))
        access_ports = find_access_ports(deployed.get("links", []), pc_vlans)
        api = GNS3Client()
        nodes = fetch_nodes(api, project_id)
    except (
        GNS3Error,
        VerifyError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
    ) as exc:
        add_check(
            checks,
            "Carga de topología, despliegue y consulta de nodos en GNS3",
            False,
            f"{type(exc).__name__}: {exc}",
        )
        return finalize(checks, project_name, project_id)

    for name in REQUIRED_NODES:
        node = nodes.get(name)
        check_name = f"Nodo {name} en estado started"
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
            add_check(checks, check_name, True, "status=started")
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
        return finalize(checks, project_name, project_id)

    pc_infos = {}
    for pc_name in ("PC1", "PC2"):
        vlan = vlans_by_id[pc_vlans[pc_name]]
        pc_infos[pc_name] = verify_vpcs_address(
            pc_name, nodes[pc_name], vlan, checks
        )

    verify_pc1_pings(
        nodes["PC1"], pc_infos.get("PC2", {}).get("ip"), vlans, checks
    )
    verify_r1(nodes["R1"], r1_trunk, vlans, pc_infos, checks)
    verify_sw1(nodes["SW1"], sw1_trunk, access_ports, vlans, checks)
    return finalize(checks, project_name, project_id)


if __name__ == "__main__":
    raise SystemExit(main())





