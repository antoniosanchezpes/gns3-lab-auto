# gns3-lab-auto

Motor declarativo en Python y protocolo multi-agente (`AGENTS.md`) para desplegar, configurar y verificar laboratorios de redes Cisco en **GNS3 (API v2)** de forma automatizada y reproducible.

Funciona tanto en **modo autónomo con agentes de IA locales** (OpenCode, Claude Code, Codex CLI, GitHub Copilot Agent, Antigravity o Gemini CLI) como en **modo CLI manual** sin IA.

## Laboratorios incluidos

| Laboratorio | Nivel | Topología y protocolos clave | Verificación principal |
| :--- | :--- | :--- | :--- |
| **`lab-roas-nat`** | Intermedio | `R1` (`c7200`), `SW1` (`IOSvL2`), `PC1`/`PC2` (`VPCS`), `NAT1`. Router-on-a-Stick (VLAN 10/20), DHCP en IOS, WAN por DHCP y PAT (`overload`). | Interfaces `up/up`, DHCP bindings, conectividad inter-VLAN y traducciones NAT. |
| **`lab-ha-hsrp-ospf`** | Avanzado | `R1`, `R2`, `ISP` (`c7200`), `SW1` (`IOSvL2`), `PC1`/`PC2` (`VPCS`). HSRP v2 con balanceo por VLAN y `track 1` WAN, OSPFv2 área 0, DHCP split-scope y ACL extendida replicada (`ACL_USERS_IN`). | Batería completa (`62/62 PASS`, `0 FAIL`), failover/failback en vivo y bloqueo de `10.99.99.1` desde VLAN 20. |

## Requisitos previos

- **GNS3 2.2.x** con API v2 activa (y GNS3 VM si utilizas `IOSvL2`, `VPCS` o nodos `NAT`).
- Tus propias plantillas e imágenes importadas en GNS3 (este repositorio **no incluye** imágenes propietarias de Cisco).
- **Python 3.10+** y **Git**.

## Inicio rápido (Windows / PowerShell)

1. **Clonar y preparar el entorno virtual:**
   ```powershell
   git clone https://github.com/antoniosanchezpes/gns3-lab-auto.git
   cd gns3-lab-auto
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. **Configurar variables de conexión a GNS3** *(omite usuario/contraseña si no usas Basic Auth)*:
   ```powershell
   $env:GNS3_URL      = "http://127.0.0.1:3080/v2"
   $env:GNS3_API_URL  = $env:GNS3_URL
   $env:GNS3_USER     = "tu_usuario"
   $env:GNS3_PASSWORD = "tu_password"
   ```

3. **Generar tu inventario local (obligatorio antes del primer despliegue):**
   ```powershell
   .\.venv\Scripts\python.exe scripts\inspect_gns3.py
   ```
   Crea `docs/gns3_inventory.json` con los UUIDs y computes reales de tu servidor GNS3.

4. **Ejecutar un laboratorio:**
   - **Modo autónomo (con agente local):** abre tu agente (`opencode`, `claude`, etc.) desde esta carpeta con `.venv` y las variables cargadas, y pásale un enunciado de `enunciados/` (o pega uno nuevo).
   - **Modo manual (CLI):** revisa/adapta las plantillas y computes en `topologies/` y ejecuta:
     ```powershell
     .\.venv\Scripts\python.exe scripts\lab_engine.py run --spec topologies\lab-roas-nat.yaml
     ```

## Compatibilidad multi-agente (solo en local)

El motor Python (`scripts/lab_engine.py` y `scripts/gns3_lib.py`) es independiente de la IA. Las versiones web en la nube no sirven para ejecutar el ciclo completo porque no tienen acceso a tu servidor GNS3 local (`127.0.0.1:3080`) ni a puertos Telnet.

- **`AGENTS.md`**: regla principal (usada de forma nativa por OpenCode, Codex CLI y Antigravity).
- **`CLAUDE.md`**: importa `@AGENTS.md` para Claude Code.
- **GitHub Copilot (Agent Mode) / Gemini CLI**: pueden trabajar en local siguiendo `AGENTS.md` (o un `GEMINI.md` local con `@AGENTS.md` si evitas duplicarlo en Antigravity).

## Estructura del repositorio

```text
├── AGENTS.md
├── CLAUDE.md
├── LICENSE
├── README.md
├── requirements.txt
├── enunciados/
│   ├── lab-roas-nat.md
│   └── lab-ha-hsrp-ospf.md
├── topologies/
│   ├── lab-roas-nat.yaml
│   └── lab-ha-hsrp-ospf.yaml
├── configs/
│   ├── lab-roas-nat/
│   └── lab-ha-hsrp-ospf/
└── scripts/
    ├── inspect_gns3.py
    ├── lab_engine.py
    └── gns3_lib.py
```

Los archivos locales de cada máquina (`docs/gns3_inventory.json`, `docs/deployed_lab.json`, `docs/runs/`, `.venv/` y `.env`) están excluidos en `.gitignore`.

## Licencia

Distribuido bajo licencia **MIT**. Consulta el archivo `LICENSE`.

