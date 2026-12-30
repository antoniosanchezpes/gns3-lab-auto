# Práctica: lab-roas-nat

## 1. Objetivo y modo de salida
- Objetivo: desplegar una red segmentada en dos VLANs con enrutamiento Router-on-a-Stick, servidor DHCP en Cisco IOS y salida a Internet mediante PAT (`overload`).
- Salida externa: mediante nodo `NAT1` (`NAT` en GNS3 VM) con direccionamiento WAN obtenido dinámicamente por DHCP.

## 2. Equipos / nodos
- `R1` (router frontera Cisco `c7200` en `local`)
- `SW1` (switch Cisco `IOSvL2 high_iron` en `vm`)
- `PC1` (cliente `VPCS` en `vm`, VLAN 10)
- `PC2` (cliente `VPCS` en `vm`, VLAN 20)
- `NAT1` (nodo `NAT` en `vm`)

## 3. Topología y enlaces
- `R1` <-> `SW1` (troncal 802.1Q; confirmar interfaces reales tras `deploy`)
- `R1` <-> `NAT1` (interfaz WAN de `R1` al puerto de `NAT1`)
- `SW1` <-> `PC1` (puerto de acceso VLAN 10)
- `SW1` <-> `PC2` (puerto de acceso VLAN 20)

## 4. Requisitos de configuración
- **VLAN 10:** `192.168.10.0/24`, gateway `192.168.10.1`, DHCP excluyendo `.1` a `.10`, DNS `8.8.8.8`.
- **VLAN 20:** `192.168.20.0/24`, gateway `192.168.20.1`, DHCP excluyendo `.1` a `.10`, DNS `8.8.8.8`.
- **WAN y NAT/PAT en `R1`:** interfaz WAN con `ip address dhcp` (no hardcodear la IP WAN) y PAT (`overload`) para las subredes VLAN 10 y VLAN 20 hacia la interfaz WAN.
- **Clientes:** `PC1` y `PC2` deben obtener IP por DHCP y guardar configuración (`save`).

## 5. Restricciones
- Crear un proyecto GNS3 nuevo llamado `lab-roas-nat` (no modificar ni reutilizar `piloto-cisco-auto` ni los archivos baseline).

## 6. Verificación automática obligatoria
1. Interfaces de `R1` (LAN, subinterfaces `.10`/`.20` y WAN) en `up/up`, con la WAN obtenida por DHCP.
2. Troncal y VLANs de acceso en `SW1`, y `show ip dhcp binding` en `R1`.
3. Conectividad inter-VLAN (`PC1` a ambos gateways y a `PC2`).
4. Salida NAT (`show ip nat translations` y `ping` a `8.8.8.8` desde `PC1`, indicando con claridad si el entorno/cortafuegos del host filtra ICMP externo).
