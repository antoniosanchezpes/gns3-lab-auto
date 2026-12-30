# Práctica: lab-ha-hsrp-ospf

## 1. Objetivo y modo de salida
- Objetivo: desplegar una red corporativa de alta disponibilidad con doble router de borde (HSRP v2 con balanceo por VLAN y tracking de enlace WAN), enrutamiento dinámico OSPFv2 en área 0, DHCP redundante en modo split-scope y segmentación con ACL extendida.
- Salida externa: 100 % offline mediante router `ISP` simulado con dos interfaces Loopback (`8.8.8.8/32` como Internet público y `10.99.99.1/32` como red de gestión remota).

## 2. Equipos / nodos
- `R1` (router Cisco `c7200`)
- `R2` (router Cisco `c7200`)
- `ISP` (router Cisco `c7200`)
- `SW1` (switch Cisco `IOSvL2` variante `high_iron`)
- `PC1` (cliente `VPCS`, VLAN 10 - Administración)
- `PC2` (cliente `VPCS`, VLAN 20 - Usuarios)

## 3. Topología y enlaces
- `R1` <-> `SW1` (troncal 802.1Q, VLANs 10 y 20)
- `R2` <-> `SW1` (troncal 802.1Q, VLANs 10 y 20)
- `R1` <-> `R2` (enlace de respaldo inter-router L3)
- `R1` <-> `ISP` (enlace WAN principal)
- `R2` <-> `ISP` (enlace WAN secundario)
- `SW1` <-> `PC1` (puerto de acceso VLAN 10)
- `SW1` <-> `PC2` (puerto de acceso VLAN 20)

## 4. Direccionamiento, VLANs y servicios

### 4.1. VLANs y Router-on-a-Stick dual
- **VLAN 10 (`ADMIN`):** `192.168.10.0/24`
  - IP virtual HSRP (versión 2, grupo 10): `192.168.10.1`
  - `R1` subinterfaz `.10`: `192.168.10.2/24`
  - `R2` subinterfaz `.10`: `192.168.10.3/24`
- **VLAN 20 (`USERS`):** `192.168.20.0/24`
  - IP virtual HSRP (versión 2, grupo 20): `192.168.20.1`
  - `R1` subinterfaz `.20`: `192.168.20.2/24`
  - `R2` subinterfaz `.20`: `192.168.20.3/24`

### 4.2. Alta disponibilidad HSRP v2 (balanceo + tracking)
- Activar `standby version 2` en todas las subinterfaces de `R1` y `R2`.
- **VLAN 10 (grupo 10):** `R1` Active (`priority 120`, `preempt`) y `R2` Standby (`priority 100`, `preempt`).
- **VLAN 20 (grupo 20):** `R2` Active (`priority 120`, `preempt`) y `R1` Standby (`priority 100`, `preempt`).
- **Tracking WAN:**
  - En `R1`: `track 1 interface <WAN_R1_ISP> line-protocol` aplicado al grupo 10 con `decrement 30`.
  - En `R2`: `track 1 interface <WAN_R2_ISP> line-protocol` aplicado al grupo 20 con `decrement 30`.

### 4.3. Enlaces L3 y OSPFv2 (proceso 1, área 0)
- `R1` <-> `ISP`: `10.0.13.0/30` (`R1`: `.1`, `ISP`: `.2`)
- `R2` <-> `ISP`: `10.0.23.0/30` (`R2`: `.1`, `ISP`: `.2`)
- `R1` <-> `R2`: `10.0.12.0/30` (`R1`: `.1`, `R2`: `.2`)
- `ISP`: `Loopback0` `8.8.8.8/32` y `Loopback1` `10.99.99.1/32`.
- Router-IDs fijos: `R1` = `1.1.1.1`, `R2` = `2.2.2.2`, `ISP` = `3.3.3.3`.
- Subinterfaces LAN de `R1` y `R2` en `passive-interface`.

### 4.4. DHCP redundante (split-scope sin solapamientos)
- Gateway entregado: IP virtual HSRP (`192.168.10.1` / `192.168.20.1`), DNS `8.8.8.8`.
- `R1` asigna `.100–.149`; `R2` asigna `.150–.199`.
- `PC1` y `PC2` obtienen IP mediante `ip dhcp` (VPCS).

### 4.5. Seguridad (ACL extendida)
- `ACL_USERS_IN` aplicada `in` en la subinterfaz `.20` de `R1` y `R2`:
  - Denegar `192.168.20.0/24` hacia `host 10.99.99.1`.
  - Permitir el resto (`permit ip any any`).

## 5. Criterios de verificación obligatorios
1. Los 6 nodos en `started` y todas las interfaces/subinterfaces/Loopbacks `up/up`.
2. `SW1` con dos troncales 802.1Q hacia `R1` y `R2` y puertos de acceso en VLAN 10 y VLAN 20.
3. HSRP v2: `R1` Active en grupo 10 / Standby en 20; `R2` Standby en grupo 10 / Active en 20; `track 1` Up en ambos.
4. OSPFv2: 2 vecinos `FULL` en `R1`, `R2` e `ISP`; rutas `8.8.8.8` y `10.99.99.1` aprendidas por OSPF.
5. `PC1` y `PC2` con IP DHCP en `.100–.199` y gateway HSRP.
6. `PC1` llega a todo; `PC2` llega a `PC1` y `8.8.8.8`, pero `10.99.99.1` queda bloqueado por `ACL_USERS_IN`.
