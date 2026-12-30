#!/usr/bin/env python3
"""Ejecuta en orden las etapas del laboratorio y muestra un resumen final."""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

STAGES = (
    ("deploy", "Despliegue de topología", "scripts/deploy_lab.py", "skip_deploy"),
    (
        "render",
        "Renderizado de configuraciones",
        "scripts/render_configs.py",
        "skip_render",
    ),
    (
        "push",
        "Aplicación de configuraciones",
        "scripts/push_configs.py",
        "skip_push",
    ),
    (
        "verify",
        "Verificación del laboratorio",
        "scripts/verify_lab.py",
        "skip_verify",
    ),
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Ejecuta deploy, render, push y verify en orden usando el mismo "
            "intérprete de Python."
        )
    )
    parser.add_argument(
        "--skip-deploy",
        action="store_true",
        help="Omite scripts/deploy_lab.py",
    )
    parser.add_argument(
        "--skip-render",
        action="store_true",
        help="Omite scripts/render_configs.py",
    )
    parser.add_argument(
        "--skip-push",
        action="store_true",
        help="Omite scripts/push_configs.py",
    )
    parser.add_argument(
        "--skip-verify",
        action="store_true",
        help="Omite scripts/verify_lab.py",
    )
    return parser.parse_args(argv)


def make_result(key, label, status, duration, note=""):
    return {
        "key": key,
        "label": label,
        "status": status,
        "duration": duration,
        "note": note,
    }


def print_summary(results, total_elapsed, aborted=False):
    print()
    print("=" * 72)
    title = "RESUMEN DE EJECUCIÓN"
    if aborted:
        title += " (detenida por error)"
    print(title)
    print("=" * 72)
    for result in results:
        detail = f"{result['duration']:.2f} s"
        if result["note"]:
            detail += f" ({result['note']})"
        print(
            f"{result['key']:<8} {result['status']:<4} "
            f"{result['label']:<34} {detail}"
        )
    print("-" * 72)
    print(f"Tiempo total: {total_elapsed:.2f} s")


def main(argv=None):
    args = parse_args(argv)
    total_started = time.perf_counter()

    if all(getattr(args, skip_flag) for _, _, _, skip_flag in STAGES):
        results = [
            make_result(key, label, "SKIP", 0.0, "omitida")
            for key, label, _, _ in STAGES
        ]
        print("Todas las etapas fueron omitidas; no se ejecutó ningún script.")
        print_summary(results, time.perf_counter() - total_started)
        return 0

    env = os.environ.copy()
    results = []
    abort_code = None

    for index, (key, label, script, skip_flag) in enumerate(STAGES, start=1):
        if abort_code is not None:
            results.append(make_result(key, label, "SKIP", 0.0, "no ejecutada"))
            continue

        if getattr(args, skip_flag):
            results.append(make_result(key, label, "SKIP", 0.0, "omitida"))
            flag = skip_flag.replace("_", "-")
            print(f"[{key}] SKIP - etapa omitida por --{flag}.", flush=True)
            continue

        script_path = ROOT / script
        print()
        print("=" * 72)
        print(f"ETAPA {index}/{len(STAGES)}: {label}")
        print(f"Script: {script}")
        print("=" * 72, flush=True)

        started = time.perf_counter()
        try:
            completed = subprocess.run(
                [sys.executable, str(script_path)],
                cwd=str(ROOT),
                env=env,
                check=False,
            )
        except OSError as exc:
            elapsed = time.perf_counter() - started
            print(
                f"[{key}] FAIL - no se pudo iniciar el script: {exc} "
                f"({elapsed:.2f} s)",
                flush=True,
            )
            results.append(
                make_result(key, label, "FAIL", elapsed, "error al iniciar")
            )
            abort_code = 1
            continue

        elapsed = time.perf_counter() - started
        if completed.returncode == 0:
            results.append(make_result(key, label, "PASS", elapsed))
            print(f"[{key}] PASS ({elapsed:.2f} s)", flush=True)
        else:
            results.append(
                make_result(
                    key,
                    label,
                    "FAIL",
                    elapsed,
                    f"código {completed.returncode}",
                )
            )
            print(
                f"[{key}] FAIL - código de salida {completed.returncode} "
                f"({elapsed:.2f} s). Se detiene la ejecución.",
                flush=True,
            )
            abort_code = completed.returncode

    total_elapsed = time.perf_counter() - total_started
    print_summary(results, total_elapsed, aborted=abort_code is not None)
    if abort_code is not None:
        return abort_code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
