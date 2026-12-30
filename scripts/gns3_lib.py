#!/usr/bin/env python3
"""Librería común para GNS3: API v2, consolas Cisco IOS y VPCS (solo estándar)."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:3080/v2"
HTTP_TIMEOUT = 30

IAC = 0xFF
DONT = 0xFE
DO = 0xFD
WONT = 0xFC
WILL = 0xFB
SB = 0xFA
SE = 0xF0

ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-_])")
IOS_ERROR_RE = re.compile(r"%(?: Invalid| Incomplete| Ambiguous| Bad)")
IP_RE = re.compile(r"\bIP\s+((?:\d{1,3}\.){3}\d{1,3})\b", re.IGNORECASE)
DHCP_FAIL_RE = re.compile(r"can't find dhcp server|timeout", re.IGNORECASE)
WRITE_CONFIRM_RE = re.compile(r"\[confirm\]|destination filename", re.IGNORECASE)
IP_MASK_RE = re.compile(
    r"^\s*IP(?:/MASK)?\s*:\s*(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?",
    re.IGNORECASE | re.MULTILINE,
)
GATEWAY_RE = re.compile(
    r"^\s*GATEWAY\s*:\s*(\d{1,3}(?:\.\d{1,3}){3})",
    re.IGNORECASE | re.MULTILINE,
)


class GNS3Error(RuntimeError):
    """Error de comunicación con la API de GNS3."""


class TelnetError(RuntimeError):
    """Error de conexión o de diálogo con una consola Telnet."""


class GNS3Client:
    """Cliente HTTP mínimo para la API v2 de GNS3 con Basic Auth opcional."""

    def __init__(self, base_url=None):
        self.base_url = (base_url or os.environ.get("GNS3_URL", DEFAULT_URL)).rstrip("/")
        self._auth_header = self._build_auth_header()

    @staticmethod
    def _build_auth_header():
        user = os.environ.get("GNS3_USER")
        password = os.environ.get("GNS3_PASSWORD", "")
        if not user:
            return None
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    def request(self, method, path, payload=None, timeout=HTTP_TIMEOUT):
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
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace").strip()
            detail = f" - {body}" if body else ""
            raise GNS3Error(
                f"{method} {path}: HTTP {exc.code} {exc.reason}{detail}"
            ) from exc
        except urllib.error.URLError as exc:
            raise GNS3Error(
                f"{method} {path}: no se pudo conectar con {self.base_url}: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise GNS3Error(
                f"{method} {path}: tiempo de espera agotado ({timeout}s)"
            ) from exc

        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GNS3Error(
                f"{method} {path}: respuesta que no es JSON válido: {exc}"
            ) from exc

    def get(self, path, timeout=HTTP_TIMEOUT):
        return self.request("GET", path, timeout=timeout)

    def post(self, path, payload=None, timeout=HTTP_TIMEOUT):
        return self.request("POST", path, payload, timeout=timeout)

    def put(self, path, payload=None, timeout=HTTP_TIMEOUT):
        return self.request("PUT", path, payload, timeout=timeout)

    def delete(self, path, timeout=HTTP_TIMEOUT):
        return self.request("DELETE", path, timeout=timeout)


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


def normalize_command_text(text):
    """Normaliza espacios y mayúsculas para localizar el eco de un comando."""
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
    """Devuelve la salida real: quita el eco del comando y el prompt final."""
    lines = raw.splitlines()
    echo_index = find_echo_line(lines, command)
    if echo_index is not None:
        lines = lines[echo_index + 1:]

    while lines and not lines[-1].strip():
        lines.pop()
    if lines:
        last = lines[-1].strip()
        if any(last.endswith(suffix) for suffix in prompt_suffixes):
            lines.pop()
    return "\n".join(lines).strip()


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


def extract_ios_errors(response):
    if not response:
        return []
    matched = []
    for line in response.splitlines():
        if IOS_ERROR_RE.search(line):
            cleaned = line.strip()
            if cleaned and cleaned not in matched:
                matched.append(cleaned)
    if not matched and IOS_ERROR_RE.search(response):
        cleaned = response.strip()
        if cleaned:
            matched.append(cleaned)
    return matched


def record_ios_errors(node_name, command, response, errors, emit=True):
    """Registra (y muestra) solo errores IOS reales; '%Warning:' no es error."""
    matched = extract_ios_errors(response)
    if not matched:
        return None
    fragment = response_fragment(response)
    entry = {
        "line": command,
        "ios_lines": matched,
        "response_fragment": fragment,
    }
    errors.append(entry)
    if emit:
        print(f"[{node_name}] ERROR IOS en la línea: {command}", flush=True)
        for ios_line in matched:
            print(f"  {ios_line}", flush=True)
        print(f"  Fragmento de respuesta: {fragment}", flush=True)
    return entry


def extract_ipv4(text):
    for match in IP_RE.finditer(text):
        candidate = match.group(1)
        try:
            address = ipaddress.IPv4Address(candidate)
        except ipaddress.AddressValueError:
            continue
        if not address.is_unspecified:
            return str(address)
    return None


def first_matching_line(text, pattern):
    for line in text.splitlines():
        if pattern.search(line):
            stripped = line.strip()
            if stripped:
                return stripped
    return ""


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


class TelnetConsole:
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
            raise TelnetError(
                f"Error leyendo consola {self.host}:{self.port}: {exc}"
            ) from exc
        if not chunk:
            raise TelnetError(
                f"La consola {self.host}:{self.port} cerró la conexión"
            )
        try:
            clean = self._feed(chunk)
        except OSError as exc:
            raise TelnetError(
                f"Error respondiendo a negociación Telnet en "
                f"{self.host}:{self.port}: {exc}"
            ) from exc
        if not clean:
            return ""
        text = clean.decode("utf-8", errors="ignore")
        return ANSI_RE.sub("", text)

    def drain_buffer(self, timeout=0.2):
        """Lee y descarta cualquier dato pendiente hasta que el socket quede en silencio."""
        while True:
            try:
                self.sock.settimeout(max(0.01, timeout))
                chunk = self.sock.recv(4096)
            except socket.timeout:
                return
            except OSError as exc:
                raise TelnetError(
                    f"Error vaciando consola {self.host}:{self.port}: {exc}"
                ) from exc
            if not chunk:
                raise TelnetError(
                    f"La consola {self.host}:{self.port} cerró la conexión"
                )
            try:
                self._feed(chunk)
            except OSError as exc:
                raise TelnetError(
                    f"Error respondiendo a negociación Telnet en "
                    f"{self.host}:{self.port}: {exc}"
                ) from exc

    def send_line(self, line=""):
        try:
            self.sock.sendall((line + "\r\n").encode("utf-8"))
        except OSError as exc:
            raise TelnetError(
                f"Error escribiendo en consola {self.host}:{self.port}: {exc}"
            ) from exc

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def open_console(host, port, deadline, label, retry_pause=1.0):
    last_error = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f" ({last_error})" if last_error else ""
            raise TelnetError(f"{label}: no se pudo conectar a {host}:{port}{detail}")
        try:
            return TelnetConsole(host, port, timeout=min(3.0, remaining))
        except OSError as exc:
            last_error = exc
            time.sleep(min(retry_pause, max(0.0, deadline - time.monotonic())))


def read_until_prompt(
    client,
    deadline,
    suffixes,
    label,
    echo_command=None,
    require_output=False,
):
    """Lee hasta el prompt, sincronizando por el eco del comando enviado."""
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
                raise TelnetError(
                    f"{label}: se recibió el prompt sin salida del comando "
                    f"'{echo_command}'"
                )
            return cleaned

    detail = response_fragment(buffer)
    if echo_command is not None and not echo_seen:
        reason = f"no se recibió el eco de '{echo_command}'"
    else:
        reason = "timeout esperando prompt"
    suffix_text = f"; salida: {detail}" if detail else ""
    raise TelnetError(f"{label}: {reason}{suffix_text}")


class CiscoConsole:
    """Consola IOS: arranque, enable, terminal length 0, configure y write memory."""

    def __init__(self, telnet, label):
        self.telnet = telnet
        self.label = label
        self.initial_prompt = ""

    @classmethod
    def open(cls, host, port, label, connect_timeout=45.0, boot_timeout=300.0):
        telnet = open_console(host, port, time.monotonic() + connect_timeout, label)
        console = cls(telnet, label)
        try:
            console.initial_prompt = console.wait_for_boot(
                time.monotonic() + boot_timeout
            )
        except Exception:
            telnet.close()
            raise
        return console

    def wait_for_boot(self, deadline):
        buffer = ""
        next_newline = 0.0
        answered = 0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_newline:
                self.telnet.send_line()
                next_newline = now + 3.0
            chunk = self.telnet.recv_text(0.25)
            if not chunk:
                continue
            buffer += chunk

            occurrences = buffer.lower().count("[yes/no]:")
            while answered < occurrences:
                self.telnet.send_line("no")
                answered += 1

            prompt = last_nonempty_line(buffer)
            if prompt.endswith((">", "#")):
                return prompt

        fragment = response_fragment(buffer)
        detail = f"; salida: {fragment}" if fragment else ""
        raise TelnetError(
            f"{self.label}: timeout de arranque esperando prompt Cisco{detail}"
        )

    def run_command(
        self,
        command,
        timeout=20.0,
        prompt_suffix="#",
        label=None,
        drain=True,
        require_output=False,
    ):
        if drain:
            self.telnet.drain_buffer()
        self.telnet.send_line(command)
        return read_until_prompt(
            self.telnet,
            time.monotonic() + timeout,
            (prompt_suffix,),
            label or f"{self.label} {command}",
            echo_command=command,
            require_output=require_output,
        )

    def run_checked(
        self,
        command,
        errors,
        timeout=20.0,
        prompt_suffix="#",
        label=None,
        drain=True,
        require_output=False,
    ):
        output = self.run_command(
            command,
            timeout=timeout,
            prompt_suffix=prompt_suffix,
            label=label,
            drain=drain,
            require_output=require_output,
        )
        record_ios_errors(self.label, command, output, errors)
        return output

    def prepare(self, errors, command_timeout=20.0):
        """Ejecuta enable (si hace falta) y terminal length 0."""
        if self.initial_prompt.endswith(">"):
            self.run_checked("enable", errors, timeout=command_timeout)
            self.initial_prompt = self.initial_prompt[:-1] + "#"
        self.run_checked("terminal length 0", errors, timeout=command_timeout)
        self.telnet.drain_buffer()
        return errors

    def configure(self, lines, errors, command_timeout=20.0):
        """Entra en configure terminal, envía las líneas y termina con end."""
        self.run_checked("configure terminal", errors, timeout=command_timeout)
        for line in lines:
            self.run_checked(line, errors, timeout=command_timeout)
        self.run_checked("end", errors, timeout=command_timeout)

    def write_memory(self, errors, timeout=30.0):
        """Ejecuta write memory; exige [OK] y prompt final #."""
        command = "write memory"
        self.telnet.drain_buffer()
        self.telnet.send_line(command)
        deadline = time.monotonic() + timeout
        buffer = ""
        confirmations_answered = 0

        while time.monotonic() < deadline:
            chunk = self.telnet.recv_text(0.25)
            if not chunk:
                continue
            buffer += chunk
            cleaned = discard_command_echo(buffer, command)

            confirmations = len(WRITE_CONFIRM_RE.findall(cleaned))
            while confirmations_answered < confirmations:
                self.telnet.send_line()
                confirmations_answered += 1

            prompt_ok = last_nonempty_line(cleaned).endswith("#")
            ok_received = "[OK]" in cleaned
            if ok_received and prompt_ok:
                before = len(errors)
                record_ios_errors(self.label, command, cleaned, errors)
                save_errors = errors[before:]
                if save_errors:
                    error = (
                        "write memory devolvió [OK] y prompt final # "
                        "pero con errores IOS"
                    )
                    return {
                        "ok": False,
                        "ok_received": True,
                        "prompt_ok": True,
                        "error": error,
                        "response": cleaned,
                    }
                return {
                    "ok": True,
                    "ok_received": True,
                    "prompt_ok": True,
                    "error": None,
                    "response": cleaned,
                }

        cleaned = discard_command_echo(buffer, command)
        before = len(errors)
        record_ios_errors(self.label, command, cleaned, errors)
        save_errors = errors[before:]
        ok_received = "[OK]" in cleaned
        prompt_ok = last_nonempty_line(cleaned).endswith("#")

        if save_errors:
            error = "write memory devolvió errores IOS"
        elif ok_received and not prompt_ok:
            error = "write memory recibió [OK] pero no el prompt final #"
        elif prompt_ok and not ok_received:
            error = "write memory devolvió prompt # pero sin confirmación [OK]"
        elif not ok_received and not prompt_ok:
            error = "write memory sin confirmación [OK] ni prompt final #"
        else:
            error = "write memory incompleto"
        return {
            "ok": False,
            "ok_received": ok_received,
            "prompt_ok": prompt_ok,
            "error": error,
            "response": cleaned,
        }

    def close(self):
        self.telnet.close()


class VpcsConsole:
    """Consola VPCS: nunca envía 'quit'; soporta configuración estática y DHCP."""

    def __init__(self, telnet, label):
        self.telnet = telnet
        self.label = label

    @classmethod
    def open(cls, host, port, label, connect_timeout=45.0, boot_timeout=90.0):
        telnet = open_console(host, port, time.monotonic() + connect_timeout, label)
        console = cls(telnet, label)
        try:
            console.wait_for_boot(time.monotonic() + boot_timeout)
        except Exception:
            telnet.close()
            raise
        return console

    def wait_for_boot(self, deadline):
        buffer = ""
        next_newline = 0.0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_newline:
                self.telnet.send_line()
                next_newline = now + 2.0
            chunk = self.telnet.recv_text(0.25)
            if not chunk:
                continue
            buffer += chunk
            if last_nonempty_line(buffer).endswith(">"):
                return
        fragment = response_fragment(buffer)
        detail = f"; salida: {fragment}" if fragment else ""
        raise TelnetError(
            f"{self.label}: timeout esperando prompt VPCS '>'{detail}"
        )

    @staticmethod
    def _guard_quit(command):
        tokens = command.strip().split()
        if tokens and tokens[0].lower() == "quit":
            raise ValueError("No se permite enviar 'quit' a una consola VPCS")

    def run_command(
        self,
        command,
        timeout=20.0,
        label=None,
        drain=True,
        require_output=False,
    ):
        self._guard_quit(command)
        if drain:
            self.telnet.drain_buffer()
        self.telnet.send_line(command)
        return read_until_prompt(
            self.telnet,
            time.monotonic() + timeout,
            (">",),
            label or f"{self.label} {command}",
            echo_command=command,
            require_output=require_output,
        )

    def show_ip(self, attempts=2, retry_pause=1.0, timeout=30.0):
        outputs = []
        last_error = None
        ip = None
        gateway = None
        for attempt in range(1, attempts + 1):
            try:
                output = self.run_command(
                    "show ip",
                    timeout=timeout,
                    label=f"{self.label} show ip",
                    require_output=True,
                )
            except (TelnetError, OSError, ValueError) as exc:
                last_error = str(exc)
            else:
                last_error = None
                outputs.append(output)
                ip, gateway = parse_vpcs_show_ip(output)
                if ip is not None:
                    break
            if attempt < attempts:
                time.sleep(retry_pause)

        error = None
        if ip is None:
            last_output = outputs[-1] if outputs else ""
            if last_error:
                error = (
                    f"no se obtuvo una IPv4 válida en 'show ip' tras "
                    f"{attempts} intentos: {last_error}"
                )
                if last_output:
                    error += f"; última salida: {response_fragment(last_output)}"
            elif not last_output.strip():
                error = f"salida vacía de 'show ip' tras {attempts} intentos"
            else:
                error = (
                    f"no se encontró una IPv4 válida en 'show ip' tras "
                    f"{attempts} intentos; salida: "
                    f"{response_fragment(last_output)}"
                )
        return {
            "ip": ip,
            "gateway": gateway,
            "output": outputs[-1] if outputs else "",
            "error": error,
        }

    def _wait_dhcp(self, command, deadline, timeout):
        buffer = ""
        echo_target = normalize_command_text(command)
        echo_seen = False
        while time.monotonic() < deadline:
            chunk = self.telnet.recv_text(0.25)
            if not chunk:
                continue
            buffer += chunk
            if not echo_seen and echo_target in normalize_command_text(buffer):
                echo_seen = True
            if not echo_seen:
                continue
            ip = extract_ipv4(buffer)
            if ip:
                return ip, None
            if DHCP_FAIL_RE.search(buffer):
                line = first_matching_line(buffer, DHCP_FAIL_RE) or response_fragment(
                    buffer
                )
                return None, f"DHCP falló: {line}"
        return None, f"sin asignación DHCP tras {timeout:g} s"

    def request_dhcp(
        self,
        attempts=3,
        timeout=30.0,
        retry_pause=5.0,
        log=None,
    ):
        """Ejecuta 'ip dhcp' con reintentos y devuelve (ip, error, intentos)."""
        command = "ip dhcp"
        last_error = None
        for attempt in range(1, attempts + 1):
            if log:
                log(f"[{self.label}] intento DHCP {attempt}/{attempts}...")
            self.telnet.drain_buffer()
            self.telnet.send_line(command)
            ip, error = self._wait_dhcp(
                command, time.monotonic() + timeout, timeout
            )
            if ip:
                return ip, None, attempt
            last_error = error
            if log:
                log(f"[{self.label}] intento {attempt} fallido: {error}")
                if attempt < attempts:
                    log(
                        f"[{self.label}] reintentando en "
                        f"{retry_pause:g} s..."
                    )
            if attempt < attempts:
                time.sleep(retry_pause)
        return None, f"{last_error} (tras {attempts} intentos)", attempts

    def save(self, timeout=10.0):
        try:
            self.run_command(
                "save",
                timeout=timeout,
                label=f"{self.label} save",
                require_output=False,
            )
            return True
        except (TelnetError, OSError, ValueError):
            return False

    def apply_config(
        self,
        lines,
        dhcp_attempts=3,
        dhcp_timeout=30.0,
        dhcp_retry_pause=5.0,
        command_timeout=20.0,
        save_timeout=10.0,
        log=None,
    ):
        """Aplica comandos estáticos o 'ip dhcp' y termina con save."""
        ip = None
        dhcp_used = False
        commands = 0

        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith(("!", "#")):
                continue
            tokens = line.split()
            first = tokens[0].lower()
            if first == "quit":
                raise ValueError("No se permite enviar 'quit' a una consola VPCS")
            if first == "save" and len(tokens) == 1:
                continue
            if first == "ip" and len(tokens) >= 2 and tokens[1].lower() == "dhcp":
                dhcp_used = True
                ip, error, _ = self.request_dhcp(
                    attempts=dhcp_attempts,
                    timeout=dhcp_timeout,
                    retry_pause=dhcp_retry_pause,
                    log=log,
                )
                commands += 1
                if not ip:
                    return {
                        "ok": False,
                        "ip": None,
                        "dhcp": True,
                        "saved": False,
                        "commands": commands,
                        "error": error,
                    }
                continue
            self.run_command(line, timeout=command_timeout)
            commands += 1

        if commands == 0:
            return {
                "ok": False,
                "ip": None,
                "dhcp": dhcp_used,
                "saved": False,
                "commands": 0,
                "error": "el archivo no contiene comandos VPCS aplicables",
            }

        saved = self.save(timeout=save_timeout)
        if not saved:
            return {
                "ok": False,
                "ip": ip,
                "dhcp": dhcp_used,
                "saved": False,
                "commands": commands,
                "error": "no se pudo confirmar 'save' en VPCS",
            }
        return {
            "ok": True,
            "ip": ip,
            "dhcp": dhcp_used,
            "saved": True,
            "commands": commands,
            "error": None,
        }

    def close(self):
        self.telnet.close()
