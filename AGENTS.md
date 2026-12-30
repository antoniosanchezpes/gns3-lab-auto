# AGENTS.md — Instrucciones permanentes del repositorio

## Rol y flujo autónomo ante un enunciado nuevo

Cuando el usuario pase un enunciado (en el chat o en `enunciados/`), actúa como ingeniero de red y automatización: diséñalo, despliégalo, verifícalo y corrígelo hasta que cumpla todos los requisitos, sin pedir confirmación en cada paso.

1. **Inventario primero.** Lee `docs/gns3_inventory.json` antes de elegir cualquier plantilla. Nunca inventes `template_id` ni uses imágenes antiguas si existe la variante `high_iron` de IOSvL2.
2. **Diseño.** Define direccionamiento sin solapamientos, topología con coordenadas limpias y un nombre de proyecto GNS3 único. Nunca reutilices ni alteres proyectos existentes sin petición expresa.
3. **Spec.** Crea `topologies/<slug>.yaml` con `nodes`, `links` por `port_index` o `port_name` (usa `port_name` siempre en Cloud y cuando el nombre real sea más claro que el índice), `stp_wait_seconds: 35` si hay IOSvL2 con troncales y una batería completa de `checks` que demuestre cada requisito del enunciado. Los nodos NAT/Cloud/`role: infra` no tienen consola; decláralos con `role: infra` y su `template_type`. El esquema exacto está en el docstring de `scripts/lab_engine.py`.
4. **Despliegue.** Ejecuta primero:
   ```powershell
   .\.venv\Scripts\python.exe scripts\lab_engine.py deploy --spec topologies\<slug>.yaml
   ```
   Consulta `docs/runs/<slug>/deployed.json` para conocer los **nombres reales de interfaz**, `template_type`, `role`, `console` y las consolas de cada nodo. Usa esos nombres (nunca los inventes) en configuraciones y enlaces.
5. **Configuraciones.** Escribe `configs/<slug>/<nodo>.cfg` (IOS) o `configs/<slug>/<nodo>.vpc` (VPCS) usando los nombres reales de interfaz. No escribas configuración para nodos `role: infra`/NAT/Cloud. No incluyas `enable`, `configure terminal`, `end` ni `write memory` en los `.cfg`. Si un archivo termina en `.j2`, se renderiza con `node`, `ports` (lista ordenada por `port_index`), `interfaces`, `ports_by_index` y `port_details`.
6. **Aplicar y verificar.**
   ```powershell
   .\.venv\Scripts\python.exe scripts\lab_engine.py push --spec topologies\<slug>.yaml
   .\.venv\Scripts\python.exe scripts\lab_engine.py verify --spec topologies\<slug>.yaml
   ```
   Cuando las configuraciones ya estén listas, `run --spec ...` encadena `deploy → push → verify`.
7. **Bucle de autocorrección.** Si `push` o `verify` falla, lee la salida y `docs/runs/<slug>/verify_report.json`, diagnostica la causa raíz (sintaxis IOS, VLAN/troncal/rutas/ACL, tiempos de STP, consola ocupada, etc.), corrige solo lo necesario y relanza hasta obtener `100% PASS`. Si el bloqueo requiere intervención del usuario (por ejemplo, cerrar una ventana de consola Telnet) o falta una imagen, repórtalo con claridad y no inventes resultados.
8. **Entrega final.** Resume brevemente: nombre del proyecto GNS3 listo para abrir, tabla de nodos/enlaces/IPs, resultado de las verificaciones y rutas creadas.

## Entorno real y seguridad

- Entorno Windows con PowerShell. Usa siempre el Python del entorno virtual: activa `.venv` o invoca `.\.venv\Scripts\python.exe` directamente.
- Variables: `GNS3_URL` (por defecto `http://127.0.0.1:3080/v2`), `GNS3_USER` y `GNS3_PASSWORD` para Basic Auth opcional. No leas `%APPDATA%\GNS3`.
- Nunca imprimas ni escribas credenciales en archivos, informes, README ni Git. No las incluyas en `deployed.json`, `verify_report.json` ni en la salida de los comandos.
- `scripts/gns3_lib.py` y `scripts/lab_engine.py` usan la API v2 y Telnet sobre `socket`; no uses `telnetlib`.
- Los scripts del motor no arrancan nodos durante `verify` ni tocan proyectos distintos al indicado por el `spec`.

## Peculiaridades ya validadas en esta máquina

- **`c7200`** (`dynamips`, `compute_id: local`): puede usar interfaces como `GigabitEthernet0/0` y `Ethernet0/0` (confirma siempre el nombre real en `deployed.json` antes de escribir la configuración); `write memory` puede pedir `[confirm]`, que el cliente Telnet responde con línea vacía. `no ip domain-lookup` evita bloqueos por resolución inversa de nombres en la consola, pero **no** bloquea el reenvío DNS a los clientes: para eso configura `ip dns server`/`ip name-server` o el reenvío correspondiente según el enunciado.
- **`IOSvL2 high_iron`** (`qemu`, `compute_id: vm`): usa `Gi0/0`, `Gi0/1`, etc. Exige `switchport trunk encapsulation dot1q` antes de `switchport mode trunk`; conviene `spanning-tree portfast` en puertos de acceso. Tras configurar troncales, espera unos 35 s de convergencia STP (`stp_wait_seconds`). El arranque en frío tarda aproximadamente 2–4 min.
- **`VPCS`** (`vpcs`): en el inventario su `compute_id` es `null`, pero en el `spec` debe fijarse a `vm` al desplegar. Nunca envíes `quit` por Telnet porque apaga el nodo; el motor ejecuta `save` tras configurar IP estática o DHCP.
- Los errores IOS reales son `% Invalid`, `% Incomplete`, `% Ambiguous` y `% Bad`. Un `%Warning:` no es un error y no debe abortar el `push`.
- En `cisco_cmd`, el comando puede empezar por `show ` o `ping ` y admite `timeout` opcional en segundos (por defecto 20 s; usa 30–45 s para `ping`). `must_contain`/`must_not_contain` son literales sensibles a mayúsculas y `regex` se evalúa con `re.MULTILINE`.

## Nodos NAT y Cloud (datos reales de `docs/gns3_inventory.json`)

- **`NAT`** (`template_type: nat`, ID `df8f4ea9-33b7-3e96-86a2-c39bc9bb649c`): en el inventario su `compute_id` figura `null`; en el `spec` fija siempre `compute_id: vm`, `role: infra` y `template_type: nat`. Es un nodo **sin consola**: `push` no abre Telnet ni le envía configuración, solo lo arranca si no está `started`; `verify` solo comprueba que esté `started`. Es la opción por defecto para Internet real: el router frontera usa `ip address dhcp` en la WAN y PAT (`overload`) hacia la LAN, sin hardcodear la IP WAN; un `ping` externo puede depender del cortafuegos/red del host. Para entornos 100 % offline y reproducibles, usa en su lugar un router ISP simulado con `Loopback` (p. ej. `8.8.8.8/32`) y ruta por defecto hacia él.
- **`Cloud`** (`template_type: cloud`, ID `39e257dc-8412-3174-b6b3-0ee3ed6a43e9`): en el inventario su `compute_id` figura `null`; úsalo solo si el enunciado exige enlazar al host Windows o a la red física real. Declara `template_type: cloud`, `role: infra` y el `compute_id` que corresponda (confirma el compute disponible; p. ej. `vm`). Es un nodo **sin consola** (mismo trato que NAT en `push`, `verify` y `stop`) y en `links` debes usar siempre `port_name` (coincidencia exacta o subcadena sin distinguir mayúsculas contra `port["name"]`; si falta o es ambiguo, `deploy` falla y muestra los puertos disponibles).

## Reglas de protección

- No modifiques, borres ni sobrescribas los archivos base del repositorio ni los laboratorios validados (`lab-roas-nat`, `lab-ha-hsrp-ospf`) sin petición expresa: `templates/`, `scripts/inspect_gns3.py`, `scripts/deploy_lab.py`, `scripts/render_configs.py`, `scripts/push_configs.py`, `scripts/verify_lab.py`, `scripts/run_lab.py`, `README.md`, `docs/gns3_inventory.json`, `docs/deployed_lab.json`, `docs/rendered/` y `docs/verify_report.json`.
- No conectes con GNS3, no instales paquetes y no busques en internet salvo que el usuario lo autorice.
- Los enunciados futuros se guardan en `enunciados/`; las configuraciones, en `configs/<slug>/`. No mezcles archivos de un laboratorio con otro.

## Esquema YAML de referencia (`topologies/<slug>.yaml`)

```yaml
project: ejemplo-roas              # nombre único en GNS3

nodes:
  - name: R1
    template_id: 980eb548-9189-491c-8d86-7a4ccc750e1c  # c7200 (inventario)
    template_name: c7200
    template_type: dynamips
    compute_id: local
    os: cisco_ios                  # cisco_ios | vpcs | infra (NAT/Cloud)
    x: 500
    y: 100
    config_file: configs/ejemplo-roas/R1.cfg.j2
  - name: PC1
    template_id: 19021f99-e36f-394d-b4a1-8aaa902ab9cc  # VPCS (inventario)
    template_name: VPCS
    template_type: vpcs
    compute_id: vm                 # obligatorio en el spec aunque inventario=null
    os: vpcs
    x: 300
    y: 430
    config_file: configs/ejemplo-roas/PC1.vpc
  - name: NAT1
    template_id: df8f4ea9-33b7-3e96-86a2-c39bc9bb649c  # NAT (inventario)
    template_type: nat
    compute_id: vm                 # obligatorio aunque inventario=null
    role: infra                    # sin consola: no se configura por Telnet
    x: 700
    y: 100

links:                             # port_index = índice tras ordenar por (adapter_number, port_number)
  - endpoints:
      - {node: R1, port_index: 0}
      - {node: PC1, port_index: 0}
  - endpoints:                     # port_name: coincidencia exacta o subcadena sin distinguir mayúsculas
      - {node: R1, port_name: "GigabitEthernet0/0"}
      - {node: NAT1, port_name: "nat0"}  # en Cloud usa siempre port_name; confirma el nombre real en deployed.json

stp_wait_seconds: 35               # usar con IOSvL2 y troncales; omitir si no aplica

checks:
  - type: cisco_iface_up           # interfaz o subinterfaz; valida up/up e IP opcional
    node: R1
    interface: GigabitEthernet0/0
    expected_ip: 192.168.10.1
  - type: cisco_cmd                # comandos 'show' o 'ping'; timeout opcional (20 s por defecto)
    node: R1
    command: show ip interface brief
    must_contain: [GigabitEthernet0/0, up]
    must_not_contain: [administratively down]
    regex: ['^GigabitEthernet0/0\s+192\.168\.10\.1\s+YES']
  - type: cisco_cmd                # ping externo con timeout ampliado
    node: R1
    command: ping 8.8.8.8
    timeout: 45
    must_contain: [Success rate is 100 percent]
  - type: vpcs_ip                  # todos los campos salvo node son opcionales
    node: PC1
    subnet: 192.168.10.0/24
    gateway: 192.168.10.1
    excluded_start: 192.168.10.1
    excluded_end: 192.168.10.10
    expected_ip: 192.168.10.11
  - type: vpcs_ping                # target: IP literal o {ip:NOMBRE_NODO}
    node: PC1
    target: "{ip:PC2}"
    min_replies: 2
```

Notas del esquema:

- `project`, `nodes` y `links` son obligatorios. `checks` es obligatorio y no vacío para `verify`/`run` y en el flujo autónomo.
- Cada nodo requiere `name`, `template_id`, `compute_id`, `x`, `y` y `os` (los nodos `role: infra` o `template_type: nat`/`cloud` pueden omitir `os`; el motor los normaliza a `infra`). `boot_timeout` es opcional (300 s para IOS, 90 s para VPCS, 60 s para `infra`). `deploy` guarda `template_type`, `role`, `console` y los nombres reales de puerto en `deployed.json`.
- `config_file` es relativo a la raíz del repositorio y opcional (se ignora en NAT/Cloud/`role: infra`). En `.j2`, usa `{{ ports[0] }}` para la interfaz real del primer `port_index`; por ejemplo `interface {{ ports[0] }}.10`.
- Cada endpoint de `links` indica `port_index` o `port_name`; si se dan ambos, manda `port_name`. `port_name` busca coincidencia exacta (sin distinguir mayúsculas) y luego subcadena; si no hay coincidencia o es ambigua, `deploy` falla listando los puertos disponibles. En Cloud usa siempre `port_name`.
- En `cisco_cmd`, `command` debe empezar por `show ` o `ping `; `timeout` es opcional (20 s por defecto; 30–45 s para `ping`). `must_contain`/`must_not_contain` son literales sensibles a mayúsculas; `regex` admite cadena o lista y se evalúa con `re.MULTILINE`.
- En `vpcs_ip`, el rango excluido es inclusivo. En `vpcs_ping`, `{ip:NOMBRE}` resuelve la IP actual del nodo VPCS mediante `show ip`.
- El informe `docs/runs/<slug>/verify_report.json` devuelve `overall_status: PASS` solo si todas las comprobaciones pasan.

