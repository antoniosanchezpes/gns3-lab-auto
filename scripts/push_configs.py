#!/usr/bin/env python3
"""Arranca los nodos, aplica las configuraciones por Telnet y ejecuta DHCP en VPCS."""

import base64
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOYED_PATH = ROOT / "docs" / "deployed_lab.json"
CONFIG_PATHS = {
    "R1": ROOT / "docs" / "rendered" / "R1.cfg",
    "SW1": ROOT / "docs" / "rendered" / "SW1.cfg",
}

REQUIRED_NODES = ("R1", "SW1", "PC1", "PC2")
BOOT_TIMEOUTS = {"R1": 120, "SW1": 240}

DEFAULT_URL = "http://127.0.0.1:3080/v2"
HTTP_TIMEOUT = 30
START_SETTLE_SECONDS = 3
BOOT_NEWLINE_INTERVAL = 3.0
PC_CONNECT_TIMEOUT = 60
PC_NEWLINE_INTERVAL = 2.0
PC_DHCP_TIMEOUT = 30
COMMAND_TIMEOUT = 20
WRITE_MEMORY_TIMEOUT = 30
STP_WAIT_SECONDS = 35
DHCP_MAX_ATTEMPTS = 3
DHCP_RETRY_PAUSE_SECONDS = 5.0

IAC = 0xFF
DONT = 0xFE
DO = 0xFD
WONT = 0xFC
WILL = 0xFB
SB = 0xFA
SE = 0xF0

IOS_ERROR_RE = re.compile(r"%(?: Invalid| Incomplete| Ambiguous| Bad)")
IP_RE = re.compile(r"\bIP\s+((?:\d{1,3}\.){3}\d{1,3})\b")
DHCP_FAIL_RE = re.compile(r"can't find dhcp server|timeout", re.IGNORECASE)
WRITE_CONFIRM_RE = re.compile(r"\[confirm\]|destination filename", re.IGNORECASE)


class GNS3Error(RuntimeError):
    """Error de comunicación con la API de GNS3."""


class TelnetError(RuntimeError):
    """Error de conexión o de diálogo con una consola Telnet."""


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

    def post(self, path, payload=None):
        return self.request("POST", path, payload)


def load_deployed():
    try:
        deployed = json.loads(DEPLOYED_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"No existe {DEPLOYED_PATH}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON inválido en {DEPLOYED_PATH}: {exc}") from exc

    if not isinstance(deployed, dict) or not deployed.get("project_id"):
        raise ValueError("docs/deployed_lab.json no contiene project_id")
    nodes = deployed.get("nodes")
    if not isinstance(nodes, list):
        raise ValueError("docs/deployed_lab.json no contiene una lista 'nodes'")
    deployed_names = {node.get("name") for node in nodes if isinstance(node, dict)}
    missing = [name for name in REQUIRED_NODES if name not in deployed_names]
    if missing:
        raise ValueError(f"Faltan nodos en deployed_lab.json: {', '.join(missing)}")
    return deployed["project_id"]


def fetch_nodes(client, project_id):
    nodes = client.get(f"/projects/{project_id}/nodes")
    if not isinstance(nodes, list):
        raise GNS3Error("GET de nodos no devolvió una lista")
    return {node["name"]: node for node in nodes if isinstance(node, dict) and node.get("name")}


def get_console(node, name):
    host = node.get("console_host")
    port = node.get("console")
    if not host or port is None:
        raise ValueError(f"{name}: la API no devolvió console_host/console")
    try:
        return str(host), int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: puerto de consola inválido: {port!r}") from exc


class TelnetClient:
    """Cliente Telnet mínimo sobre socket, con limpieza de negociación IAC."""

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
            raise TelnetError(f"Error leyendo consola {self.host}:{self.port}: {exc}") from exc
        if not chunk:
            raise TelnetError(f"La consola {self.host}:{self.port} cerró la conexión")
        try:
            clean = self._feed(chunk)
        except OSError as exc:
            raise TelnetError(
                f"Error respondiendo a negociación Telnet en {self.host}:{self.port}: {exc}"
            ) from exc
        if not clean:
            return ""
        return clean.decode("utf-8", errors="ignore")

    def send_line(self, line=""):
        try:
            self.sock.sendall((line + "\r\n").encode("utf-8"))
        except OSError as exc:
            raise TelnetError(f"Error escribiendo en consola {self.host}:{self.port}: {exc}") from exc

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def last_nonempty_line(text):
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def response_fragment(text, limit=400):
    fragment = " ".join(text.split())
    if len(fragment) > limit:
        fragment = fragment[:limit] + "..."
    return fragment


def open_console(host, port, deadline, label):
    last_error = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f" ({last_error})" if last_error else ""
            raise TelnetError(f"{label}: no se pudo conectar a {host}:{port}{detail}")
        try:
            return TelnetClient(host, port, timeout=min(3.0, remaining))
        except OSError as exc:
            last_error = exc
            time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))


def wait_for_cisco_prompt(client, deadline, label):
    buffer = ""
    next_newline = 0.0
    answered = 0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_newline:
            client.send_line()
            next_newline = now + BOOT_NEWLINE_INTERVAL
        chunk = client.recv_text(0.25)
        if not chunk:
            continue
        buffer += chunk

        occurrences = buffer.count("[yes/no]:")
        while answered < occurrences:
            client.send_line("no")
            answered += 1

        prompt = last_nonempty_line(buffer)
        if prompt.endswith((">", "#")):
            return prompt

    fragment = response_fragment(buffer)
    detail = f"; salida: {fragment}" if fragment else ""
    raise TelnetError(f"{label}: timeout de arranque esperando prompt Cisco{detail}")


def read_until_prompt(client, deadline, prompt_suffix, label, also_contains=None):
    buffer = ""
    while time.monotonic() < deadline:
        chunk = client.recv_text(0.25)
        if not chunk:
            continue
        buffer += chunk
        if also_contains and also_contains in buffer:
            return buffer
        if last_nonempty_line(buffer).endswith(prompt_suffix):
            return buffer

    fragment = response_fragment(buffer)
    detail = f"; salida: {fragment}" if fragment else ""
    raise TelnetError(f"{label}: timeout esperando '{prompt_suffix}'{detail}")


def send_and_wait(client, command, timeout, prompt_suffix, label, also_contains=None):
    client.send_line(command)
    return read_until_prompt(
        client,
        time.monotonic() + timeout,
        prompt_suffix,
        label,
        also_contains=also_contains,
    )


def discard_command_echo(text, command):
    """Elimina del texto la línea de eco del comando enviado."""
    command_lower = command.lower()
    kept = []
    for line in text.splitlines():
        stripped = line.strip()
        lower = stripped.lower()
        if lower == command_lower:
            continue
        if lower.endswith(command_lower):
            prefix = stripped[: -len(command)].rstrip()
            if prefix.endswith(("#", ">")):
                continue
        kept.append(line)
    return "\n".join(kept)


def save_configuration(client, name, result):
    command = "write memory"
    client.send_line(command)
    deadline = time.monotonic() + WRITE_MEMORY_TIMEOUT
    buffer = ""
    confirmations_answered = 0

    while time.monotonic() < deadline:
        chunk = client.recv_text(0.25)
        if not chunk:
            continue
        buffer += chunk
        cleaned = discard_command_echo(buffer, command)

        confirmations = len(WRITE_CONFIRM_RE.findall(cleaned))
        while confirmations_answered < confirmations:
            client.send_line()
            confirmations_answered += 1

        prompt_ok = last_nonempty_line(cleaned).endswith("#")
        ok_received = "[OK]" in cleaned
        if ok_received and prompt_ok:
            record_ios_errors(name, command, cleaned, result)
            result["save_confirmed"] = True
            result["saved"] = True
            print(f"[{name}] write memory confirmado con [OK] y prompt final #.")
            return

    cleaned = discard_command_echo(buffer, command)
    record_ios_errors(name, command, cleaned, result)
    ok_received = "[OK]" in cleaned
    prompt_ok = last_nonempty_line(cleaned).endswith("#")
    result["save_confirmed"] = ok_received
    result["saved"] = ok_received

    if ok_received and not prompt_ok:
        message = f"{name}: write memory recibió [OK] pero no el prompt final #"
    elif prompt_ok and not ok_received:
        message = f"{name}: write memory devolvió prompt # pero sin confirmación [OK]"
    elif not ok_received and not prompt_ok:
        message = f"{name}: write memory sin confirmación [OK] ni prompt final #"
    else:
        message = f"{name}: write memory incompleto"
    result["general_errors"].append(message)
    print(f"[{name}] ERROR: {message}")


def get_stp_wait_seconds():
    raw = os.environ.get("GNS3_STP_WAIT_SECONDS")
    if raw is None or not raw.strip():
        return float(STP_WAIT_SECONDS)
    try:
        return max(0.0, float(raw))
    except ValueError:
        print(
            f"AVISO: GNS3_STP_WAIT_SECONDS={raw!r} no es válido; "
            f"se usan {STP_WAIT_SECONDS} s."
        )
        return float(STP_WAIT_SECONDS)


def record_ios_errors(node_name, command, response, result):
    if not response:
        return
    matched = []
    for line in response.splitlines():
        if IOS_ERROR_RE.search(line):
            cleaned = line.strip()
            if cleaned and cleaned not in matched:
                matched.append(cleaned)
    if not matched and IOS_ERROR_RE.search(response):
        matched.append(response.strip())

    if not matched:
        return

    fragment = response_fragment(response)
    result["ios_errors"].append(
        {"line": command, "ios_lines": matched, "response_fragment": fragment}
    )
    print(f"[{node_name}] ERROR IOS en la línea: {command}")
    for ios_line in matched:
        print(f"  {ios_line}")
    print(f"  Fragmento de respuesta: {fragment}")


def read_config_lines(path):
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ValueError(f"No existe el archivo de configuración: {path}") from exc
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError(f"El archivo de configuración está vacío: {path}")
    return lines


def push_cisco_config(name, node, result):
    client = None
    try:
        host, port = get_console(node, name)
        boot_timeout = BOOT_TIMEOUTS[name]
        boot_deadline = time.monotonic() + boot_timeout
        client = open_console(host, port, boot_deadline, name)
        print(f"[{name}] consola {host}:{port}; esperando arranque (máx. {boot_timeout} s)...")

        prompt = wait_for_cisco_prompt(client, boot_deadline, name)
        if prompt.endswith(">"):
            response = send_and_wait(client, "enable", COMMAND_TIMEOUT, "#", f"{name} enable")
            record_ios_errors(name, "enable", response, result)

        response = send_and_wait(
            client, "terminal length 0", COMMAND_TIMEOUT, "#", f"{name} terminal length 0"
        )
        record_ios_errors(name, "terminal length 0", response, result)

        response = send_and_wait(
            client, "configure terminal", COMMAND_TIMEOUT, "(config)#", f"{name} configure terminal"
        )
        record_ios_errors(name, "configure terminal", response, result)

        config_lines = read_config_lines(CONFIG_PATHS[name])
        print(f"[{name}] enviando {len(config_lines)} líneas de configuración...")
        for line in config_lines:
            response = send_and_wait(
                client, line, COMMAND_TIMEOUT, "#", f"{name} línea '{line}'"
            )
            record_ios_errors(name, line, response, result)

        response = send_and_wait(client, "end", COMMAND_TIMEOUT, "#", f"{name} end")
        record_ios_errors(name, "end", response, result)

        print(f"[{name}] configuración enviada; ejecutando write memory...")
        save_configuration(client, name, result)
    except (TelnetError, OSError, ValueError) as exc:
        result["general_errors"].append(str(exc))
        print(f"[{name}] ERROR: {exc}")
    finally:
        if client is not None:
            client.close()


def wait_for_vpcs_prompt(client, deadline, label):
    buffer = ""
    next_newline = 0.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_newline:
            client.send_line()
            next_newline = now + PC_NEWLINE_INTERVAL
        chunk = client.recv_text(0.25)
        if not chunk:
            continue
        buffer += chunk
        if last_nonempty_line(buffer).endswith(">"):
            return buffer

    fragment = response_fragment(buffer)
    detail = f"; salida: {fragment}" if fragment else ""
    raise TelnetError(f"{label}: timeout esperando prompt VPCS '>'{detail}")


def extract_ipv4(text):
    for match in IP_RE.finditer(text):
        candidate = match.group(1)
        parts = candidate.split(".")
        try:
            octets = [int(part) for part in parts]
        except ValueError:
            continue
        if len(octets) == 4 and all(0 <= octet <= 255 for octet in octets) and candidate != "0.0.0.0":
            return candidate
    return None


def first_matching_line(text, pattern):
    for line in text.splitlines():
        if pattern.search(line):
            stripped = line.strip()
            if stripped:
                return stripped
    return ""


def wait_for_dhcp(client, deadline):
    buffer = ""
    while time.monotonic() < deadline:
        chunk = client.recv_text(0.25)
        if not chunk:
            continue
        buffer += chunk

        ip = extract_ipv4(buffer)
        if ip:
            return ip, None
        if DHCP_FAIL_RE.search(buffer):
            line = first_matching_line(buffer, DHCP_FAIL_RE) or response_fragment(buffer)
            return None, f"DHCP falló: {line}"

    return None, f"sin asignación DHCP tras {PC_DHCP_TIMEOUT} s"


def configure_pc(name, node, result):
    client = None
    try:
        host, port = get_console(node, name)
        deadline = time.monotonic() + PC_CONNECT_TIMEOUT
        client = open_console(host, port, deadline, name)
        wait_for_vpcs_prompt(client, deadline, name)

        print(f"[{name}] consola VPCS {host}:{port} lista; solicitando IP por DHCP...")
        ip = None
        last_error = None
        for attempt in range(1, DHCP_MAX_ATTEMPTS + 1):
            print(f"[{name}] intento DHCP {attempt}/{DHCP_MAX_ATTEMPTS}...")
            client.send_line("ip dhcp")
            ip, error = wait_for_dhcp(client, time.monotonic() + PC_DHCP_TIMEOUT)
            if ip:
                break
            last_error = error
            print(f"[{name}] intento {attempt} fallido: {error}")
            if attempt < DHCP_MAX_ATTEMPTS:
                print(f"[{name}] reintentando en {DHCP_RETRY_PAUSE_SECONDS:g} s...")
                time.sleep(DHCP_RETRY_PAUSE_SECONDS)

        if not ip:
            result["error"] = f"{last_error} (tras {DHCP_MAX_ATTEMPTS} intentos)"
            print(f"[{name}] {result['error']}")
            return

        result["ip"] = ip
        client.send_line("save")
        result["saved"] = True
        try:
            read_until_prompt(client, time.monotonic() + 5.0, ">", f"{name} save")
        except TelnetError:
            pass
        print(f"[{name}] IP obtenida por DHCP: {ip} (save enviado)")
    except (TelnetError, OSError, ValueError) as exc:
        result["error"] = str(exc)
        print(f"[{name}] ERROR: {exc}")
    finally:
        if client is not None:
            client.close()


def new_results():
    return {
        name: {
            "ios_errors": [],
            "saved": False,
            "save_confirmed": False,
            "general_errors": [],
            "ip": None,
            "error": None,
        }
        for name in REQUIRED_NODES
    }


def print_summary(results):
    print("\n=== Resumen final ===")
    failure = False

    for name in ("R1", "SW1"):
        result = results[name]
        general = "; ".join(result["general_errors"])
        ok = result["saved"] and not result["ios_errors"] and not general
        failure = failure or not ok
        if result["saved"] and result["save_confirmed"]:
            saved_text = "sí ([OK])"
        elif result["saved"]:
            saved_text = "sí"
        else:
            saved_text = "no (sin confirmación [OK])"
        text = (
            f"{name}: estado={'OK' if ok else 'ERROR'} | "
            f"errores IOS={len(result['ios_errors'])} | "
            f"configuración guardada={saved_text}"
        )
        if general:
            text += f" | incidencia={general}"
        print(text)

    for name in ("PC1", "PC2"):
        result = results[name]
        details = []
        if result["error"]:
            details.append(result["error"])
        if result["general_errors"]:
            details.append("; ".join(result["general_errors"]))
        error_text = " | ".join(details)
        ok = bool(result["ip"]) and result["saved"] and not error_text and not result["ios_errors"]
        failure = failure or not ok
        text = (
            f"{name}: estado={'OK' if ok else 'ERROR'} | "
            f"errores IOS={len(result['ios_errors'])} | "
            f"configuración guardada={'sí' if result['saved'] else 'no'} | "
            f"IP={result['ip'] or 'sin asignar'}"
        )
        if error_text:
            text += f" | error={error_text}"
        print(text)

    return failure


def main():
    results = new_results()

    try:
        project_id = load_deployed()
        client = GNS3Client()
        nodes = fetch_nodes(client, project_id)
    except (OSError, ValueError, GNS3Error) as exc:
        print(f"ERROR: {exc}")
        return 1

    blocked = set()
    started_any = False
    for name in REQUIRED_NODES:
        node = nodes.get(name)
        if node is None:
            results[name]["general_errors"].append(f"No aparece en GET /projects/{project_id}/nodes")
            blocked.add(name)
            continue

        status = str(node.get("status") or "").lower()
        if status == "started":
            print(f"[{name}] ya está arrancado.")
            continue

        node_id = node.get("node_id")
        if not node_id:
            results[name]["general_errors"].append("La API no devolvió node_id")
            blocked.add(name)
            continue

        try:
            print(f"[{name}] estado={status or 'desconocido'}; arrancando nodo...")
            client.post(f"/projects/{project_id}/nodes/{node_id}/start")
            started_any = True
        except GNS3Error as exc:
            results[name]["general_errors"].append(f"No se pudo arrancar: {exc}")
            blocked.add(name)
            print(f"[{name}] ERROR al arrancar: {exc}")

    if started_any:
        print(f"Esperando {START_SETTLE_SECONDS} s tras el arranque...")
        time.sleep(START_SETTLE_SECONDS)
        try:
            refreshed = fetch_nodes(client, project_id)
            for name in REQUIRED_NODES:
                if name in refreshed:
                    nodes[name] = refreshed[name]
        except GNS3Error as exc:
            for name in REQUIRED_NODES:
                results[name]["general_errors"].append(f"No se pudieron refrescar los nodos: {exc}")

    for name in ("R1", "SW1"):
        if name in blocked or name not in nodes:
            continue
        push_cisco_config(name, nodes[name], results[name])

    if "SW1" in nodes and "SW1" not in blocked:
        stp_wait = get_stp_wait_seconds()
        if stp_wait > 0:
            print(
                f"Esperando {stp_wait:g} s para convergencia STP del troncal "
                "antes de solicitar DHCP en PC1 y PC2..."
            )
            time.sleep(stp_wait)

    for name in ("PC1", "PC2"):
        if name in blocked or name not in nodes:
            continue
        configure_pc(name, nodes[name], results[name])

    failure = print_summary(results)
    return 1 if failure else 0


if __name__ == "__main__":
    raise SystemExit(main())



