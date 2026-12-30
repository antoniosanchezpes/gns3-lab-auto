#!/usr/bin/env python3
"""Consulta la API v2 de GNS3 y guarda el inventario en docs/gns3_inventory.json."""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_BASE = os.environ.get("GNS3_API_URL", "http://127.0.0.1:3080/v2").rstrip("/")
TIMEOUT = 10
ROOT = Path(__file__).resolve().parents[1]
INVENTORY_PATH = ROOT / "docs" / "gns3_inventory.json"

ENDPOINTS = {
    "version": "/version",
    "computes": "/computes",
    "projects": "/projects",
    "templates": "/templates",
}


def build_auth_header() -> dict[str, str]:
    """Cabecera Basic opcional si GNS3_USER/GNS3_PASSWORD están definidos."""
    user = os.environ.get("GNS3_USER")
    password = os.environ.get("GNS3_PASSWORD", "")
    if not user:
        return {}
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def get_json(path: str) -> object:
    url = f"{API_BASE}{path}"
    headers = {"Accept": "application/json", **build_auth_header()}
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"GET {url} -> HTTP {exc.code} {exc.reason}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GET {url} -> {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"GET {url} -> tiempo de espera agotado ({TIMEOUT}s)") from exc

    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GET {url} -> respuesta que no es JSON válido: {exc}") from exc


def print_templates_table(templates: list[dict]) -> None:
    columns = ("name", "template_id", "template_type", "compute_id", "console_type")

    def cell(template: dict, key: str) -> str:
        value = template.get(key)
        return "-" if value is None or value == "" else str(value)

    rows = [[cell(template, key) for key in columns] for template in templates]
    widths = [
        max(len(column), *(len(row[index]) for row in rows)) if rows else len(column)
        for index, column in enumerate(columns)
    ]

    def format_row(values: list[str]) -> str:
        return "| " + " | ".join(value.ljust(widths[i]) for i, value in enumerate(values)) + " |"

    print(format_row(list(columns)))
    print("|-" + "-|-".join("-" * width for width in widths) + "-|")
    for row in rows:
        print(format_row(row))


def main() -> int:
    responses: dict[str, object] = {}
    for key, path in ENDPOINTS.items():
        try:
            responses[key] = get_json(path)
        except RuntimeError as exc:
            print(f"ERROR: no se pudo consultar la API de GNS3: {exc}", file=sys.stderr)
            return 1

    inventory = {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "api_base": API_BASE,
        **responses,
    }

    INVENTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    INVENTORY_PATH.write_text(
        json.dumps(inventory, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    templates = responses["templates"]
    if not isinstance(templates, list):
        print("ERROR: /templates no devolvió una lista", file=sys.stderr)
        return 1

    print(f"Inventario guardado en: {INVENTORY_PATH}")
    print()
    print_templates_table(templates)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
