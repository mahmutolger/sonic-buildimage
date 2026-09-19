# SONiC STATE_DB — Architecture, Producers, Consumers & Bypass Analysis

> Exhaustive reference. Covers every table, every daemon, every protocol.  
> Last updated: 2026-08-04 (agents consolidated — codebase + wiki + per-protocol search)

---

## 1. What is STATE_DB?

STATE_DB is Redis database **#6** in SONiC's multi-DB architecture. Unlike CONFIG_DB (#4, desired config) and APPL_DB (#0, desired state), STATE_DB stores **observed/actual** state — the "ground truth" reported by the system.

### Database Layout

From `src/sonic-swss-common/common/database_config.json`:

| DB ID | Name              | Separator | Purpose                                   |
|-------|-------------------|-----------|-------------------------------------------|
| 0     | APPL_DB           | `:`       | Desired (intended) state                  |
| 1     | ASIC_DB           | `:`       | ASIC programming commands                 |
| 2     | COUNTERS_DB       | `:`       | Port/queue statistics                     |
| 3     | LOGLEVEL_DB       | `:`       | Dynamic log level control                 |
| 4     | CONFIG_DB         | `\|`      | Persistent configuration                  |
| 5     | PFC_WD_DB         | `:`       | PFC watchdog state                        |
| 6     | **STATE_DB**      | **`\|`**  | **Observed/actual system state**          |
| 7     | SNMP_OVERLAY_DB   | `\|`      | SNMP counter overlay                      |
| 8     | RESTAPI_DB        | `\|`      | REST API state                            |
| 13    | CHASSIS_STATE_DB  | `\|`      | Multi-chassis state                       |
| 14    | APPL_STATE_DB     | `:`       | Application state (dynamic buffer mgr)    |
| 16    | DPU_APPL_STATE_DB | `\|`      | DPU application state                     |
| 17    | DPU_STATE_DB      | `\|`      | DPU state                                 |
| 20    | BMP_STATE_DB      | `\|`      | BGP Monitoring Protocol state             |

### Key Property: STATE_DB Uses `|` Separator

Unlike APPL_DB which uses `:`, STATE_DB uses `|` as its key separator — same as CONFIG_DB. This allows multi-segment keys like `VLAN_MEMBER_TABLE|Vlan1000|Ethernet4`.

---

## 2. Why Does SONiC Need STATE_DB?

### 2.1 The Core Problem — Cross-Container Dependency Resolution

The SONiC wiki states the core role of STATE_DB in one sentence:

> *"This state is used to resolve dependencies between different SONiC subsystems."*

And the enforcement is strict:

> *"If no valid entry is found in STATE_DB for a particular port, no application will be able to make use of it."*

SONiC is modular and containerized — different daemons in different Docker containers manage different functions. A LAG port-channel (defined by the `teamd` submodule) can reference physical ports that may or may not be present. A VLAN (defined through `vlanmgrd`) can reference port-members whose presence is undetermined. STATE_DB is the **cross-container synchronization barrier** that gates these operations. A record appears in STATE_DB **only once an entity is confirmed operational** ("ready"), and no downstream consumer can use it before then.

**Distinction from other DBs:**

| DB | Role |
|---|---|
| **CONFIG_DB** | Captures **intent** — what should exist (user/admin configured) |
| **APPL_DB** | Captures **desired state** — what applications want (high-speed IPC) |
| **ASIC_DB** | Captures **hardware programming** — SAI objects pushed to the ASIC |
| **STATE_DB** | Captures **operational readiness** — what actually exists and is usable |
| **APPL_STATE_DB** (#14) | Captures **successfully-programmed** mirror of APPL_DB (see PINS HLD) |

STATE_DB is not the "realized state of CONFIG_DB" — that's APPL_DB. STATE_DB is the **"yes, this resource is ready"** flag. A critical insight: `fpmsyncd` does NOT touch STATE_DB at all — routes go directly into APPL_DB `ROUTE_TABLE`.

### 2.2 The End-to-End Port State Flow

From ASIC to northbound, here's the complete chain for a port state change:

```
1. ASIC/SDK detects link-down → notifies syncd
2. syncd writes event to ASIC_DB
3. orchagent picks it up, updates APPL_DB, sets kernel host interface DOWN via SAI
4. Kernel generates a netlink message
5. portsyncd (listening on netlink) writes new port state to STATE_DB
6. Subscribers react:
   ├─ intfmgrd: reconciliation (kernel reality vs CONFIG_DB intent)
   ├─ vlanmgrd: gates VLAN bridge config until dependencies ready
   ├─ teamsyncd: monitors LAG operational state
   ├─ lldpmgr: polls STATE_PORT_TABLE every ~5s for port availability
   └─ snmp-agent: caches state for SNMP MIBs (IF-MIB, ENTITY-SENSOR-MIB)
```

### 2.3 Redis Pub/Sub Mechanics

STATE_DB relies on three communication primitives from `libswsscommon`:

| Model | Used For | Semantics |
|---|---|---|
| **ProducerStateTable** (Model 3) | Writing to STATE_DB | Atomic `HSET` + `SADD` to key-set + `PUBLISH`. Only latest state matters; ordering NOT guaranteed. Supports `buffered` batch mode and `apply_temp_view()` for atomic bulk transitions. |
| **ConsumerStateTable** (Model 3) | Reading STATE_DB changes | Lua `SPOP` from key-set + `HGETALL`. Exactly-once delivery per consumer. Supports batching. |
| **SubscriberStateTable** | Subscribing to STATE_DB | Redis **keyspace notifications** — broadcast semantics. Multiple subscribers receive the same event. Used by orchagent → TRANSCEIVER_INFO, etc. |

This differs from ASIC_DB which uses **ProducerTable/ConsumerTable** (Model 2, Redis List-based queue, strictly ordered, used for ASIC programming where operation ordering matters).

### 2.4 Historical Context

- **OCP SONiC call (April 2021)**: Community discussed not overloading STATE_DB with high-frequency events/alarms. The recommendation was a **separate Redis DB for events & alarms**. This led to `EVENT_DB` (Redis DB #19) with `EVENT_HISTORY_TABLE` and `EVENT_CURRENT_ALARM_TABLE`.
- **Port Signal Integrity HLD**: Design was changed to rely on **CONFIG_DB instead of STATE_DB** for detecting speed-change events — an explicit bypass.
- **Warm restart**: Open question "Should stateDB be flushed for warm restart?" — for swss container warm restart, STATE_DB is **kept**; for full system restart, it's **flushed and repopulated** (Ethernet, LAG, VLAN data) since the Linux host environment is restored.
- **APPL_STATE_DB** (PINS HLD, 2021): Introduced as DB #14 — mirrors APPL_DB schema but contains only successfully-programmed entries. Not a replacement for STATE_DB; it complements it by giving applications synchronous state feedback that STATE_DB deliberately doesn't provide.
- **Multi-ASIC**: STATE_DB is split — system-wide tables (PSU, fan, EEPROM, chassis) in **global** DB instance; interface-related tables (`TRANSCEIVER_*`) in **per-ASIC** instances within network namespaces.

### 2.5 The Data Flow (High-Level)

```
Kernel (netlink)  ──► portsyncd  ──► STATE_DB (PORT_TABLE state entries)
                     teamsyncd  ──► STATE_DB (LAG_TABLE)
                     fdbsyncd   ──► STATE_DB (FDB_TABLE)
                     neighsyncd ──► STATE_DB (NEIGH_RESTORE_TABLE)
                     natsyncd   ──► STATE_DB (NAT_RESTORE_TABLE)

ASIC (SAI events)  ──► syncd     ──► STATE_DB (link damping counters)

Configuration mgrs ──► buffermgrd ──► STATE_DB (BUFFER_MAX_PARAM)
                      macsecmgrd ──► STATE_DB (MACSEC_*)

MCLAG (ICC)        ──► mclagsyncd ──► STATE_DB (MCLAG_*)

Platform drivers   ──► psud, syseepromd, etc. ──► STATE_DB (platform info)

                                ▼
                            STATE_DB
                                ▼
┌────────────────┬──────────────┬──────────────┬───────────────┐
│ orchagent      │ show commands│ SNMP agent   │ warm restart  │
│ (primary       │ (sonic-      │ (sonic-      │ framework     │
│  consumer)     │  utilities)  │  snmpagent)  │               │
└────────────────┴──────────────┴──────────────┴───────────────┘
```

---

## 3. Complete STATE_DB Table Inventory

From `src/sonic-swss-common/common/schema.h` (lines 421–500+), **every** STATE_DB table:

### 3.1 Core L2/L3 Tables

| Table Name | Purpose | Producer | Consumer |
|---|---|---|---|
| `STATE_PORT_TABLE` | Port operational/admin state, MTU, speed | portsyncd/linksync, syncd | orchagent (portsorch), show, SNMP |
| `STATE_PORT_OPER_ERR_TABLE` | Port operational error reason | orchagent (portsorch) | show, SNMP |
| `STATE_LAG_TABLE` | LAG operational state | teamsyncd/teamsync | orchagent, show, SNMP |
| `STATE_VLAN_TABLE` | VLAN operational state | orchagent (portsorch) | show, SNMP |
| `STATE_VLAN_MEMBER_TABLE` | VLAN member state | orchagent | show, SNMP |
| `STATE_INTERFACE_TABLE` | IP interface state | orchagent (intfsorch) | show, SNMP |
| `STATE_FDB_TABLE` | FDB (MAC forwarding table) entries | fdbsyncd, orchagent (fdborch) | show, SNMP, mclagsyncd |
| `STATE_WARM_RESTART_TABLE` | Warm restart state per daemon | warm restart framework | all daemons |
| `STATE_WARM_RESTART_ENABLE_TABLE` | Warm restart enable flags | config manager | warm restart framework |
| `STATE_NEIGH_RESTORE_TABLE` | Neighbor entries for warm restart | neighsyncd | orchagent (neighorch) |
| `STATE_NAT_RESTORE_TABLE` | NAT entries for warm restart | natsyncd | orchagent (natorch) |
| `STATE_BGP_STATE_TABLE` | BGP operational state | fpmsyncd | show, telemetry |
| `STATE_ROUTE_TABLE` | Route operational state | orchagent (routeorch) | show, telemetry |
| `STATE_STP_TABLE` | STP port state | stpmgrd | orchagent (stporch), show |

### 3.2 VXLAN / VRF / Tunnel Tables

| Table Name | Purpose |
|---|---|
| `STATE_VRF_TABLE` | VRF operational state |
| `STATE_VRF_OBJECT_TABLE` | VRF SAI object mapping |
| `STATE_VXLAN_TABLE` | VXLAN EVPN state |
| `STATE_VXLAN_TUNNEL_TABLE` | VXLAN tunnel operational state |
| `STATE_NEIGH_SUPPRESS_VLAN_TABLE` | ARP suppression VLAN config |
| `STATE_TUNNEL_DECAP_TABLE` | Tunnel decap state |
| `STATE_TUNNEL_DECAP_TERM_TABLE` | Tunnel decap termination state |
| `STATE_VNET_RT_TUNNEL_TABLE` | VNET route tunnel state |
| `STATE_ADVERTISE_NETWORK_TABLE` | Advertised networks from BGP |
| `STATE_VNET_MONITOR_TABLE` | VNET monitoring state |

### 3.3 MCLAG Tables

| Table Name | Purpose |
|---|---|
| `STATE_MCLAG_TABLE` | MCLAG operational status, role, mac |
| `STATE_MCLAG_LOCAL_INTF_TABLE` | Local MCLAG interfaces |
| `STATE_MCLAG_REMOTE_INTF_TABLE` | Remote MCLAG interfaces |
| `STATE_MCLAG_REMOTE_FDB_TABLE` | Remote FDB from MCLAG peer |

### 3.4 ACL / QoS / Buffer Tables

| Table Name | Purpose |
|---|---|
| `STATE_ACL_TABLE_TABLE` | ACL table state |
| `STATE_ACL_RULE_TABLE` | ACL rule state |
| `STATE_ACL_STAGE_CAPABILITY_TABLE` | ACL stage capability |
| `STATE_BUFFER_MAXIMUM_VALUE_TABLE` | Buffer max values (alpha, xoff, etc.) |
| `STATE_BUFFER_POOL_TABLE` | Buffer pool state |
| `STATE_BUFFER_PROFILE_TABLE` | Buffer profile state |
| `STATE_QUEUE_COUNTER_CAPABILITIES` | Queue stat capabilities |
| `STATE_PORT_COUNTER_CAPABILITIES` | Port stat capabilities |
| `STATE_BUM_STORM_CAPABILITY_TABLE` | BUM storm control capability |
| `STATE_FLOW_COUNTER_CAPABILITY_TABLE` | Flow counter capability |
| `STATE_DEBUG_COUNTER_CAPABILITIES` | Debug counter capabilities |

### 3.5 Mirror / sFlow Tables

| Table Name | Purpose |
|---|---|
| `STATE_MIRROR_SESSION_TABLE` | Mirror/ERSPAN session state |
| `STATE_TAM_DROP_MONITOR_SESSION_TABLE` | TAM drop monitor state |

### 3.6 MACsec Tables

| Table Name | Purpose |
|---|---|
| `STATE_MACSEC_PORT_TABLE` | MACsec port state |
| `STATE_MACSEC_INGRESS_SC_TABLE` | MACsec ingress secure channel |
| `STATE_MACSEC_INGRESS_SA_TABLE` | MACsec ingress secure association |
| `STATE_MACSEC_EGRESS_SC_TABLE` | MACsec egress secure channel |
| `STATE_MACSEC_EGRESS_SA_TABLE` | MACsec egress secure association |
| `STATE_FIPS_MACSEC_POST_TABLE` | FIPS MACsec POST state |

### 3.7 MUX Cable / Smart Cable Tables

| Table Name | Purpose |
|---|---|
| `STATE_MUX_CABLE_TABLE` | MUX cable state |
| `STATE_HW_MUX_CABLE_TABLE` | HW MUX cable state (consumed by MuxStateOrch) |
| `STATE_MUX_LINKMGR_TABLE` | MUX link manager state |
| `STATE_MUX_METRICS_TABLE` | MUX cable metrics |
| `STATE_MUX_CABLE_INFO_TABLE` | MUX cable info |
| `STATE_LINK_PROBE_STATS_TABLE` | Link probe statistics |
| `STATE_PEER_MUX_METRICS_TABLE` | Peer MUX metrics |
| `STATE_PEER_HW_FORWARDING_STATE_TABLE` | Peer HW forwarding state |

### 3.8 BFD / ICMP / TWAMP Tables

| Table Name | Purpose |
|---|---|
| `STATE_BFD_SESSION_TABLE` | BFD session state |
| `STATE_BFD_SOFTWARE_SESSION_TABLE` | Software BFD session state |
| `STATE_ICMP_ECHO_SESSION_TABLE` | ICMP echo session state |
| `STATE_TWAMP_SESSION_TABLE` | TWAMP session state |

### 3.9 Platform / Chassis Tables

| Table Name | Purpose |
|---|---|
| `STATE_SWITCH_CAPABILITY_TABLE` | ASIC/switch capability |
| `STATE_ASIC_TABLE` | ASIC presence and type |
| `STATE_ASIC_SDK_HEALTH_EVENT_TABLE` | ASIC SDK health events |
| `STATE_PERIPHERAL_TABLE` | Fan/PSU/thermal peripherals |
| `STATE_PORT_PERIPHERAL_TABLE` | Port peripheral info |
| `STATE_MGMT_PORT_TABLE` | Management port state |
| `STATE_TRANSCEIVER_INFO_TABLE` | SFP/QSF optical transceiver info |
| `STATE_SYSTEM_NEIGH_TABLE` | System neighbor entries |

### 3.10 COPP Tables

| Table Name | Purpose |
|---|---|
| `STATE_COPP_GROUP_TABLE` | COPP group operational state |
| `STATE_COPP_TRAP_TABLE` | COPP trap operational state |
| `STATE_COPP_TRAP_CAPABILITY_TABLE` | COPP trap capability |

### 3.11 DASH (DPU) Tables

| Table Name | Purpose |
|---|---|
| `STATE_DASH_HA_SET_STATE_TABLE` | DASH HA set state |
| `STATE_DASH_HA_SCOPE_STATE_TABLE` | DASH HA scope state |
| `STATE_DASH_FLOW_SYNC_SESSION_STATE_TABLE` | DASH flow sync session state |

### 3.12 Other Tables

| Table Name | Purpose |
|---|---|
| `STATE_PBH_CAPABILITIES_TABLE` | PBH capabilities |
| `STATE_FG_ROUTE_TABLE` | Fine-grained route (FG NHG) state |
| `STATE_BGP_SESSION_TRACKER_TABLE` | BGP session tracker |
| `STATE_LINK_STATE_TRACKER_TABLE` | Link state tracker |
| `STATE_HIGH_FREQUENCY_TELEMETRY_SESSION_TABLE` | HFT session state |
| `STATE_BGP_PEER_CONFIGURED_TABLE` | BGP peer config state |
| `STATE_PAC_GLOBAL_OPER_TABLE` | PAC global operational |
| `STATE_PAC_PORT_OPER_TABLE` | PAC port operational |
| `STATE_PAC_AUTHENTICATED_CLIENT_OPER_TABLE` | PAC authenticated client |
| `STATE_OPER_VLAN_TABLE` | Oper VLAN state |
| `STATE_OPER_VLAN_MEMBER_TABLE` | Oper VLAN member state |
| `STATE_OPER_FDB_TABLE` | Oper FDB state |
| `STATE_OPER_PORT_TABLE` | Oper port state |
| `STATE_DHCPv6_COUNTER_TABLE` | DHCPv6 counter state |
| `STATE_DHCP_SERVER_IPV4_SERVER_IP` | DHCPv4 server IP state |

---

## 4. Producer Daemons (Write to STATE_DB)

### 4.1 portsyncd (linksync.cpp)

**Daemon**: `portsyncd`  
**Writes to**: `STATE_PORT_TABLE`  
**Source**: Kernel netlink (`RTM_NEWLINK` / `RTM_DELLINK`)  
**What it writes**: `state=ok`, `netdev_oper_status=up/down`, `admin_status=up/down`, `mtu=...`

```
Kernel netlink event ──► onMsg() ──► m_statePortTable.set(key, fields)
```

This is the **primary** path for port operational state in SONiC. portsyncd listens to kernel netlink and publishes port state changes to both APPL_DB and STATE_DB.

### 4.2 teamsyncd (teamsync.cpp)

**Daemon**: `teamsyncd`  
**Writes to**: `STATE_LAG_TABLE`  
**Source**: teamd (LACP daemon) via Unix socket  
**What it writes**: LAG operational state (member ports, speed, etc.)

### 4.3 mclagsyncd (mclaglink.cpp)

**Daemon**: `mclagsyncd`  
**Writes to**: `STATE_MCLAG_TABLE`, `STATE_MCLAG_LOCAL_INTF_TABLE`, `STATE_MCLAG_REMOTE_INTF_TABLE`, `STATE_MCLAG_REMOTE_FDB_TABLE`  
**Source**: ICC (Inter-Chassis Communication) over TCP  
**What it writes**: MCLAG operational state, remote interface state, remote FDB entries

### 4.4 fdbsyncd (fdbsyncd.cpp)

**Daemon**: `fdbsyncd`  
**Writes to**: `STATE_FDB_TABLE`  
**Source**: Kernel netlink FDB notifications (bridge fdb)  
**What it writes**: MAC address entries learned on bridge ports

### 4.5 neighsyncd (neighsyncd.cpp)

**Daemon**: `neighsyncd`  
**Writes to**: `STATE_NEIGH_RESTORE_TABLE` (for warm restart)  
**Source**: Kernel neighbor table (ARP/NDP)  
**What it writes**: Neighbor entries for warm restart recovery

### 4.6 natsyncd (natsyncd.cpp)

**Daemon**: `natsyncd`  
**Writes to**: `STATE_NAT_RESTORE_TABLE` (for warm restart)  
**Source**: Kernel conntrack/NAT table  
**What it writes**: NAT entries for warm restart recovery

### 4.7 syncd (Syncd.cpp)

**Daemon**: `syncd`  
**Writes to**: `STATE_PORT_TABLE` (link damping counters)  
**Source**: SAI link event notifications from ASIC  
**What it writes**: Damping counters, physical/advertised status, penalty, damping active flag

### 4.8 buffermgrd (buffermgrd.cpp)

**Daemon**: `buffermgrd`  
**Writes to**: `STATE_BUFFER_MAXIMUM_VALUE_TABLE`, `STATE_PORT_TABLE`  
**Source**: CONFIG_DB buffer configuration  
**What it writes**: Buffer maximum values per port, buffer statistics capability

### 4.9 macsecmgrd (macsecmgrd.cpp)

**Daemon**: `macsecmgrd`  
**Writes to**: `STATE_FIPS_MACSEC_POST_TABLE`  
**Source**: FIPS POST results  
**What it writes**: MACsec POST state (in-progress, disabled)

### 4.10 host-services (procdockerstatsd, caclmgrd, gnoi)

**Daemon**: `procdockerstatsd`  
**Writes to**: Various STATE_DB tables for process/docker stats, FIPS stats

**Daemon**: `caclmgrd`  
**Writes to**: STATE_DB TACACS-related state

### 4.11 bmpcfgd (bmpcfgd.py)

**Daemon**: `bmpcfgd`  
**Writes to**: `BMP_STATE_DB` (DB #20)  
**Source**: BGP neighbor events  
**What it writes**: `BGP_NEIGHBOR_TABLE`, `BGP_RIB_IN_TABLE`, `BGP_RIB_OUT_TABLE` for BMP monitoring

### 4.12 Warm Restart Framework (warm_restart.cpp)

**Component**: libswsscommon  
**Writes to**: `STATE_WARM_RESTART_TABLE`, `STATE_WARM_RESTART_ENABLE_TABLE`  
**What it writes**: Restore count, warm restart state (reconciled/restored/etc.), enable flags

### 4.13 linkmgrd (DbInterface.cpp, MuxManager.cpp)

**Daemon**: `linkmgrd`  
**Writes to**: `STATE_MUX_LINKMGR_TABLE`, `STATE_MUX_METRICS_TABLE`, `STATE_MUX_CABLE_TABLE`, `STATE_ICMP_ECHO_SESSION_TABLE`, `STATE_SWITCH_CAPABILITY_TABLE`  
**Also subscribes to**: `STATE_HW_MUX_CABLE_TABLE_PEER`, `STATE_MUX_METRICS_TABLE_PEER` (in APPL_STATE_DB)  
**Feature**: Dual-ToR mux / link prober — manages MUX cable state and ICMP echo probe sessions

### 4.14 dhcpmon / dhcp6relay

**Daemon**: `dhcpmon`  
**Writes to**: `DHCPV4_COUNTER_UPDATE`, `DHCPV6_COUNTER_UPDATE` tables in STATE_DB  
**What it writes**: Pause/resume flags for DHCP counter updates, per-interface counter caches

**Daemon**: `dhcp6relay`  
**Writes to**: `DHCPv6_COUNTER_TABLE` (per-VLAN DHCPv6 message counters via `hincrby`)  
**Feature**: DHCPv4/v6 relay counter statistics

### 4.15 sonic-pac (Port Authentication Control)

**Daemon**: `pacoper`, `pacmgr`, `paccfg`, `authmgr`  
**Writes to**: `STATE_PAC_GLOBAL_OPER_TABLE`, `STATE_PAC_PORT_OPER_TABLE`, `STATE_PAC_AUTHENTICATED_CLIENT_OPER_TABLE`  
**Subscribes to**: `STATE_VLAN_TABLE`, `STATE_VLAN_MEMBER_TABLE`  
**Feature**: Policy-based Access Control / MAC Authentication Bypass

### 4.16 bgpmon / bfdmon

**Daemon**: `bgpmon` (`src/sonic-bgpcfgd/bgpmon/bgpmon.py`)  
**Writes to**: `NEIGH_STATE_TABLE|<peer-ip>` (fields `state`, `peerType`) in STATE_DB  
**What it writes**: BGP neighbor operational state (for SNMP/gNMI consumption)

**Daemon**: `bfdmon` (`src/sonic-bgpcfgd/bfdmon/bfdmon.py`)  
**Writes to**: `DPU_BFD_PROBE_STATE` in STATE_DB, `DASH_BFD_PROBE_STATE` in DPU_STATE_DB  
**Feature**: BFD probe state for DASH Smart Switch

### 4.17 Platform Daemons (sonic-platform-daemons)

| Daemon | STATE_DB Tables Written |
|---|---|
| **xcvrd** | `TRANSCEIVER_INFO`, `TRANSCEIVER_DOM_SENSOR`, `TRANSCEIVER_DOM_FLAG*`, `TRANSCEIVER_STATUS*`, `TRANSCEIVER_PM_TABLE`, `TRANSCEIVER_FIRMWARE_INFO`, `TRANSCEIVER_VDM_*` |
| **psud** | `CHASSIS_INFO`, `PSU_INFO`, `FAN_INFO`, `PHYSICAL_ENTITY_INFO` |
| **thermalctld** | `FAN_INFO`, `FAN_DRAWER_INFO`, `PHYSICAL_ENTITY_INFO`, `TEMPERATURE_INFO`, `CHASSIS_INFO` |
| **pcied** | `PCIE_DEVICE`, `PCIE_DEVICES`, `PCIE_DETACH_INFO` |
| **syseepromd** | `EEPROM_INFO` |
| **chassisd** | `CHASSIS_TABLE`/`CHASSIS_INFO`, `CHASSIS_MODULE_TABLE`, midplane tables; also uses `CHASSIS_STATE_DB` |
| **ledd** | LED status tables |
| **sensormond** | Sensor tables |
| **stormond** | `STORAGE_INFO` (FSIO stats) |
| **ycabled** | `TRANSCEIVER_INFO`, `STATE_HW_MUX_CABLE_TABLE`, `MUX_CABLE_INFO`, `MUX_CABLE_TABLE`, `PORT_TABLE`, fwd-state response tables |

### 4.18 host-services (additional)

| Daemon | STATE_DB Tables Read/Written |
|---|---|
| **procdockerstatsd** | `DOCKER_STATS|*`, `PROCESS_STATS|*`, `FIPS_STATS|*` (all with `LastUpdateTime`) |
| **featured** | `FEATURE` table (state field), per-namespace FEATURE tables |
| **caclmgrd** | Subscribes `MUX_CABLE_TABLE`, `DHCP_PACKET_MARK`, `BFD_SESSION_TABLE` |
| **ctrmgrd** | `FEATURE` (container_stable_version), `KUBE_LABELS`, `KUBERNETES_MASTER` |
| **gnoi_shutdown_daemon** | Reads `CHASSIS_MODULE_TABLE` for `gnoi_halt_in_progress` flag |
| **process-reboot-cause** | Reads/writes reboot-cause tables in STATE_DB / CHASSIS_STATE_DB |

### 4.19 Docker Runtime Scripts (Writers)

| Script / Daemon | STATE_DB Tables |
|---|---|
| **TSA/TSB** (docker-fpm-frr) | `ALL_SERVICE_STATUS|tsa_tsb_service` (HDEL `running`) |
| **telemetry.sh** | `DEVICE_METADATA|localhost` (`chassis_serial_number`) |
| **port_index_mapper** (sflow) | `PORT_TABLE` (index/ifindex), `SFLOW_TABLE`, `SFLOW_SESSION_TABLE` |
| **restore_nat_entries** (docker-nat) | `NAT_RESTORE_TABLE|Flags` (`restored` flag) |
| **dhcpservd** (dhcp_lease.py) | `DHCP_SERVER_IPV4_LEASE`, `FDB_TABLE` |
| **lldpmgrd** | Reads `STATE_PORT_TABLE_NAME` (`PORT_TABLE`) |
| **console-monitor** | Reads `CONSOLE_PORT_TABLE` |

### 4.20 Locally-defined STATE_ Table Names (not in schema.h)

These constants are defined directly in their respective source files, not in the central `schema.h`:

| Local Define | Actual Table Name | Defined In |
|---|---|---|
| `STATE_MAC_MOVE_GUARD_TABLE_NAME` | `MAC_MOVE_GUARD` | `orchagent/macmoveguard.h` |
| `STATE_MMG_CAPABILITY_TABLE_NAME` | `MMG_CAPABILITY_TABLE` | `orchagent/macmoveguard.h` |
| `STATE_FABRIC_CAPACITY_TABLE_NAME` | `FABRIC_CAPACITY_TABLE` | `orchagent/fabricportsorch.h` |
| `STATE_PORT_CAPACITY_TABLE_NAME` | `PORT_CAPACITY_TABLE` | `orchagent/fabricportsorch.h` |
| `STATE_PROCESS_HEALTH_TABLE_NAME` | `PROCESS_HEALTH` | `orchagent/saihelper.cpp` |
| `STATE_MUX_SWITCH_CAUSE_TABLE_NAME` | MUX switch cause | `linkmgrd/DbInterface.cpp` |
| — | `LINK_EVENT_DAMPING_STATS` | `syncd/Syncd.cpp` |
| — | `NEIGH_STATE_TABLE|*` | `bgpmon/bgpmon.py` |
| — | `CHASSIS_FABRIC_ASIC_TABLE` | `dockers/docker-orchagent/` |
| — | `CONSOLE_PORT_TABLE` | host-services console-monitor |
| — | `DHCP_SERVER_IPV4_LEASE` | `docker-dhcp-server/` |

---

## 5. Consumer Daemons (Read from STATE_DB)

### 5.1 orchagent (Primary Consumer)

orchagent is the largest consumer of STATE_DB. Each sub-orch reads specific tables:

| Orch | STATE_DB Tables Consumed |
|---|---|
| **SwitchOrch** | `STATE_SWITCH_CAPABILITY_TABLE` |
| **PortsOrch** | `STATE_PORT_TABLE`, `STATE_PORT_OPER_ERR_TABLE`, `STATE_TRANSCEIVER_INFO_TABLE`, `STATE_BUFFER_MAXIMUM_VALUE_TABLE`, `STATE_QUEUE_COUNTER_CAPABILITIES`, `STATE_PORT_COUNTER_CAPABILITIES` |
| **FdbOrch** | `STATE_FDB_TABLE`, `STATE_MCLAG_REMOTE_FDB_TABLE` |
| **BfdOrch** | `STATE_BFD_SESSION_TABLE` |
| **IcmpOrch** | `STATE_ICMP_ECHO_SESSION_TABLE` |
| **StpOrch** | `STATE_STP_TABLE`, `STATE_VLAN_TABLE`, `STATE_VLAN_MEMBER_TABLE` |
| **VxlanTunnelOrch** | `STATE_VXLAN_TUNNEL_TABLE` |
| **MirrorOrch** | `STATE_MIRROR_SESSION_TABLE` |
| **BufferOrch** | `STATE_BUFFER_MAXIMUM_VALUE_TABLE`, `STATE_PORT_TABLE` |
| **CoppOrch** | `STATE_COPP_TRAP_TABLE`, `STATE_COPP_GROUP_TABLE` |
| **MuxCableOrch** | `STATE_MUX_CABLE_TABLE` (APPL_DB driven, but state_db for peer) |
| **MuxStateOrch** | `STATE_HW_MUX_CABLE_TABLE` |
| **MACsecOrch** | `STATE_MACSEC_PORT/INGRESS_SC/INGRESS_SA/EGRESS_SC/EGRESS_SA_TABLE` |
| **TwampOrch** | `STATE_TWAMP_SESSION_TABLE` |
| **HFTelOrch** | `STATE_HIGH_FREQUENCY_TELEMETRY_SESSION_TABLE` |
| **NatOrch** | `STATE_NAT_RESTORE_TABLE` |
| **TunnelDecapOrch** | `STATE_TUNNEL_DECAP_TABLE`, `STATE_TUNNEL_DECAP_TERM_TABLE` |
| **VRFOrch** | `STATE_VRF_OBJECT_TABLE` |
| **MonitorOrch** | `STATE_VNET_MONITOR_TABLE` |
| **BfdMonitorOrch** | `STATE_BFD_SESSION_TABLE` |
| **FgNhgOrch** | `STATE_FG_ROUTE_TABLE` |
| **AclOrch** | `STATE_ACL_TABLE_TABLE`, `STATE_ACL_RULE_TABLE`, `STATE_ACL_STAGE_CAPABILITY_TABLE` |
| **RouteOrch** | (state for warm restart and peer forwarding) |
| **NeighOrch** | `STATE_NEIGH_RESTORE_TABLE`, `STATE_SYSTEM_NEIGH_TABLE` |

**Consumption pattern**: Typically `SubscriberStateTable` — orchagent subscribes to Redis keyspace notifications and processes deltas in real time.

### 5.2 fpmsyncd (routesync.cpp) + BGP State Consumers

**Daemon**: `fpmsyncd`  
**Reads from**: `STATE_BGP_STATE_TABLE`, `STATE_ROUTE_TABLE`, `APPL_STATE_DB`  
**Purpose**: BGP EOI (End-of-Initialization) marker checking; BGP state synchronization

**Daemon**: `staticroutebfd` (`src/sonic-bgpcfgd/staticroutebfd/main.py`)  
**Reads from**: `BFD_SESSION_TABLE|*` in STATE_DB (to write BFD config to APPL_DB)

**Script**: `bgp_eoiu_marker.py`  
**Writes**: `BGP_STATE_TABLE|<IPv4|IPv6>|eoiu` field

### 5.3 show commands (sonic-utilities)

| Command | STATE_DB Tables Read |
|---|---|
| `show kube` | KUBERNETES_MASTER, KUBE_LABELS |
| `show platform` (chassis, psu, etc.) | CHASSIS_INFO, RACK_MANAGER_ALERT_TABLE, LEAK_PROFILE_TABLE, LIQUID_COOLING_INFO_TABLE |
| `show vxlan` | VXLAN_TUNNEL_TABLE |
| `show warm_restart` | WARM_RESTART_TABLE, WARM_RESTART_ENABLE_TABLE |
| `show reboot_cause` | REBOOT_CAUSE table |
| `show interfaces status` | STATE_PORT_TABLE (via dump framework) |
| `show vlan` | STATE_VLAN_TABLE (via dump framework) |
| `show fdb` | STATE_FDB_TABLE (via dump framework) |
| `show lag` | STATE_LAG_TABLE, STATE_LAG_MEMBER_TABLE (via dump framework) |
| `show ip interface` | STATE_INTERFACE_TABLE (via dump framework) |
| `show mac` | STATE_FDB_TABLE |
| `show copp` | STATE_COPP_TRAP_TABLE, STATE_COPP_GROUP_TABLE |
| `show dhcp_relay` | DHCPv6_COUNTER_TABLE, DHCPv4_COUNTER_TABLE |
| `show macsec` | MACSEC_PORT_TABLE, MACSEC_INGRESS_SC/SA, MACSEC_EGRESS_SC/SA, FIPS_MACSEC_POST_TABLE |

**dump framework plugins** (sonic-utilities/dump/plugins/): EVPN, port, portchannel, portchannel_member, interface, vlan, vlan_member, fdb, copp, vxlan_tunnel — all read from STATE_DB alongside other DBs

### 5.4 SNMP Agent (sonic-snmpagent)

| MIB | STATE_DB Tables |
|---|---|
| RFC 1213 (IF-MIB) | STATE_PORT_TABLE (ifOperStatus, ifMtu) |
| RFC 2737 (ENTITY-SENSOR-MIB) | STATE_DB (subscribes to changes) |
| RFC 3433 (ENTITY-SENSOR-MIB) | Sensor tables |
| CISCO-ENTITY-FRU-CONTROL-MIB | CHASSIS_INFO, PSU_INFO |
| CISCO-SWITCH-QOS-MIB | STATE_PORT_TABLE (queue caps) |
| CISCO-BGP4-MIB | NEIGH_STATE_TABLE\|* |

**SNMP STATE_DB tables accessed**: `TRANSCEIVER_INFO`, `TRANSCEIVER_DOM_SENSOR`, `FAN_INFO`, `FAN_DRAWER_INFO`, `PSU_INFO`, `CHASSIS_INFO`, `CHASSIS_MODULE_TABLE`, `PHYSICAL_ENTITY_INFO`, `TEMPERATURE_INFO`, `EEPROM_INFO`, `MGMT_PORT_TABLE`, `NEIGH_STATE_TABLE`

### 5.6 gNMI / Telemetry / Management Consumers

**sonic-gnmi**: Maps `"STATE_DB"` as a journal source for subscribe/poll/on-change reads covering ALL STATE_DB tables. Also RW for GLOME credential metadata. The `swsscommon.go` binding exposes all DB + table constants.

**telemetry-watchdog** (Rust): Queries gNMI target `"STATE_DB"` for telemetry health monitoring.

**sonic-rs-common** (`device_info.rs`): Reads `WARM_RESTART_ENABLE_TABLE|system|container`, `FAST_RESTART_ENABLE_TABLE|system` for warm/fast reboot detection.

**sonic-mgmt-common** (`translib`): Uses STATE_DB for Redis locking; CVL lists STATE_DB.

**tlm_teamd** (`tlm_teamd/main.cpp`): Subscribes `STATE_LAG_TABLE` for teamd telemetry.

### 5.5 Warm Restart Consumers

All daemons that support warm restart check:
- `STATE_WARM_RESTART_ENABLE_TABLE` — is warm restart enabled?
- `STATE_WARM_RESTART_TABLE` — what is the current state? (restore_count, warm restart phase)

The `restart_waiter.cpp` waits for all daemons to reach the "reconciled" state before the system declares warm restart complete.

---

## 6. Critical Cross-Daemon Handshakes via STATE_DB

These are the subtle dependency-resolution patterns where STATE_DB is not just an observability layer but is **required for correct system operation**:

### 6.1 Port Readiness Gate

> *"If no valid entry is found in STATE_DB for a particular port, no application will be able to make use of it."*

Every cfgmgr daemon (vlanmgrd, intfmgrd, teammgrd, nbrmgr, natmgr, sflowmgrd, macsecmgr, etc.) checks `STATE_PORT_TABLE` before configuring a port. The `state=ok` field written by portsyncd is the gate. No STATE_DB entry → port is invisible to the config layer.

### 6.2 Neighbor Programming Handshake

This is a non-obvious but critical handshake between **nbrmgr** and **neighorch**:

1. orchagent programs a neighbor into SAI and writes to `STATE_SYSTEM_NEIGH_TABLE`
2. nbrmgr subscribes to `STATE_SYSTEM_NEIGH_TABLE` and **waits** for orchagent's confirmation
3. Only after seeing the STATE_DB entry does nbrmgr write the kernel neighbor entry

This prevents kernel neighbors from being programmed before the ASIC neighbor entry exists.

### 6.3 VLAN/LAG → Interface Dependency Chain

```
STATE_PORT_TABLE (port ready) → STATE_LAG_TABLE (LAG up) → STATE_VLAN_TABLE (VLAN applied)
                                                                       ↓
                                                              STATE_INTERFACE_TABLE (IP configured)
```

intfmgrd subscribes to `STATE_PORT_TABLE`, `STATE_LAG_TABLE`, and `STATE_VLAN_TABLE` — it won't apply L3 interface config until all L2 dependencies are confirmed.

---

## 7. Features That Do NOT Use STATE_DB (Important Negatives)

| Feature | What It Uses Instead |
|---|---|
| **PFC Watchdog** | `PFC_WD_DB` (Redis DB #5, shared with FLEX_COUNTER_DB). No STATE_DB involvement. |
| **Event/Alarm system** | `EVENT_DB` (Redis DB #19) — created specifically because the OCP community agreed STATE_DB shouldn't be overloaded with high-frequency events. |
| **fpmsyncd (route programming)** | `APPL_DB` directly — routes from zebra/FPM go straight into `APPL_DB:ROUTE_TABLE`; orchagent then programs ASIC_DB. No STATE_DB in the critical path. |
| **LLDP** | `CONFIG_DB` (config) + `APPL_DB` (entries). No STATE_DB usage. |
| **SAG (Source Address Guard)** | `APPL_DB:SAG_TABLE` — schema.h defines `APP_SAG_TABLE_NAME`; no STATE_DB equivalent. |

---

## 8. Can We Bypass STATE_DB? Analysis

### 8.1 Critical State (Hard to Bypass)

| State | Why Critical |
|---|---|
| **Port operational state** | Every consumer needs to know if ports are up/down. Without STATE_PORT_TABLE, orchagent can't react to link events. |
| **FDB (MAC table)** | Needed by fdborch to program ASIC, by SNMP/show to display, by MCLAG for inter-chassis sync. |
| **Warm restart state** | The entire warm restart mechanism depends on STATE_WARM_RESTART_TABLE. |
| **Transceiver info** | SFP diagnostics can only come from platform drivers → STATE_DB. |
| **Switch capability** | orchagent needs to know what the ASIC supports. |

### 8.2 Leaf-Redundant State (Can Be Replaced)

| State | Kernel Equivalent | Replacement |
|---|---|---|
| `STATE_PORT_TABLE` oper status | `ip link show` (netlink IFF_RUNNING) | Read from kernel directly |
| `STATE_FDB_TABLE` | `bridge fdb show` | Read from kernel directly |
| `STATE_VLAN_TABLE` / `STATE_VLAN_MEMBER_TABLE` | `bridge vlan show` | Read from kernel directly |
| `STATE_LAG_TABLE` | `/sys/class/net/bond*/` or teamd state | Read from kernel/teamd socket |
| `STATE_NEIGH_RESTORE_TABLE` | `ip neigh show` | Read from kernel directly |
| `STATE_NAT_RESTORE_TABLE` | `/proc/net/nf_conntrack` | Read from kernel directly |
| `STATE_INTERFACE_TABLE` | `ip addr show` | Read from kernel directly |

### 8.3 SAI-Dependent State (ASIC-specific)

| State | Dependency |
|---|---|
| `STATE_BUFFER_MAXIMUM_VALUE_TABLE` | SAI buffer capabilities |
| `STATE_QUEUE/PORT_COUNTER_CAPABILITIES` | SAI stats capabilities |
| `STATE_SWITCH_CAPABILITY_TABLE` | SAI switch capabilities |
| `STATE_ACL_STAGE_CAPABILITY_TABLE` | SAI ACL capabilities |
| `STATE_COPP_TRAP_CAPABILITY_TABLE` | SAI COPP capabilities |
| `STATE_BUM_STORM_CAPABILITY_TABLE` | SAI storm control capabilities |
| `STATE_DHCPv6_COUNTER_TABLE` | SAI DHCPv6 counters |

These are read during initialization. In switchdev mode, they could be statically provisioned or queried differently.

### 8.4 Feature-Specific State (Conditional)

| State | Feature Required? |
|---|---|
| `STATE_MCLAG_*` | Only if MCLAG is used |
| `STATE_MACSEC_*` | Only if MACsec is enabled |
| `STATE_BFD_*` | Only if BFD is configured |
| `STATE_TWAMP_*` | Only if TWAMP is configured |
| `STATE_DASH_*` | Only for DPU Smart Switch |
| `STATE_VXLAN_TUNNEL_TABLE` | Only if VXLAN/EVPN is used |
| `STATE_MUX_*` | Only for smart cable / MUX cable setups |
| `STATE_PAC_*` | Only for Policy-based Access Control |

### 8.5 Bypass Strategy by Mode

**For a pure switchdev setup** (kernel controls forwarding, no ASIC programming via SAI):

1. **Keep STATE_DB active** — too many consumers depend on it
2. **Populate from kernel** — portsyncd/fdbsyncd/neighsyncd already do this for core tables
3. **Stub the SAI capabilities** — provide static/default values for capability tables
4. **Skip the ASIC-specific tables** — `STATE_BUFFER_*`, debug counters, flow counters, etc. are irrelevant without SAI

**For a minimal deployment** (Layer 2 only, no routing, no MCLAG, no VXLAN):

1. Keep: `STATE_PORT_TABLE`, `STATE_FDB_TABLE`, `STATE_VLAN_TABLE`, `STATE_VLAN_MEMBER_TABLE`, `STATE_LAG_TABLE`
2. Skip everything else

**For the SWITCHDEV_FLAG approach** (as of session-progress):

1. APP_DB already bypassed (0 keys)
2. STATE_DB still active and populated by kernel-path daemons
3. orchagent's SAI path is bypassed, but orchagent still reads STATE_DB
4. Key insight: in switchdev mode, orchagent can become a no-op or lightweight arbiter — STATE_DB consumption continues for observability

---

## 9. Design Patterns

### 9.1 Producer Pattern

```cpp
// portsyncd/linksync.cpp
DBConnector state_db("STATE_DB", 0);
Table m_statePortTable(&state_db, STATE_PORT_TABLE_NAME);

// On kernel event:
vector<FieldValueTuple> fields;
fields.push_back({"state", "ok"});
fields.push_back({"netdev_oper_status", "up"});
m_statePortTable.set(port_name, fields);
```

### 9.2 Consumer Pattern (SubscriberStateTable)

```cpp
// orchagent — listens for STATE_DB changes in real time
TableConnector stateDbSwitchTable(m_stateDb, STATE_SWITCH_CAPABILITY_TABLE_NAME);
// ...
gSwitchOrch = new SwitchOrch(m_applDb, switch_tables, stateDbSwitchTable);
```

### 9.3 Show Command Pattern

```python
# sonic-utilities — read snapshot
state_db = SonicV2Connector(host="127.0.0.1")
state_db.connect(state_db.STATE_DB)
keys = state_db.keys(state_db.STATE_DB, "PORT_TABLE|*")
for key in keys:
    data = state_db.get_all(state_db.STATE_DB, key)
```

### 9.4 Warm Restart Pattern

```cpp
// libswsscommon/warm_restart.cpp
warmStart.m_stateDb = std::make_shared<swss::DBConnector>("STATE_DB", ...);
warmStart.m_stateWarmRestartTable->hset(app, "state", "reconciled");
```

---

## 10. Key Files

### Code Files

| File | Role |
|---|---|
| `src/sonic-swss-common/common/schema.h` | All STATE_* table name definitions (DB IDs, 80+ table constants) |
| `src/sonic-swss-common/common/database_config.json` | Redis DB layout (STATE_DB = #6, `|` separator) |
| `src/sonic-swss-common/common/table.cpp` | TableBase — STATE_DB `|` separator registration |
| `src/sonic-swss-common/common/warm_restart.cpp` | Warm restart using STATE_WARM_RESTART_TABLE |
| `src/sonic-swss-common/common/restart_waiter.cpp` | Waits for all daemons to reach "reconciled" state |
| `src/sonic-swss/portsyncd/linksync.cpp` | Port state (STATE_PORT_TABLE) from kernel netlink |
| `src/sonic-swss/teamsyncd/teamsync.cpp` | LAG state (STATE_LAG_TABLE) from teamd |
| `src/sonic-swss/fdbsyncd/fdbsyncd.cpp` | FDB state (STATE_FDB_TABLE) from kernel bridge FDB |
| `src/sonic-swss/neighsyncd/neighsyncd.cpp` | Neighbor restore (STATE_NEIGH_RESTORE_TABLE) |
| `src/sonic-swss/natsyncd/natsyncd.cpp` | NAT restore (STATE_NAT_RESTORE_TABLE) |
| `src/sonic-sairedis/syncd/Syncd.cpp` | Link damping counters → STATE_DB (`writeDampingCountersToStateDb()`) |
| `src/sonic-swss/mclagsyncd/mclaglink.cpp` | MCLAG state (STATE_MCLAG_*) |
| `src/sonic-swss/orchagent/orchdaemon.cpp` | orchagent STATE_DB consumer setup (all orch <-> state table wiring) |
| `src/sonic-swss/orchagent/portsorch.cpp` | Port state consumer + TRANSCEIVER_INFO subscriber + buffer/queue/port capability writer |
| `src/sonic-swss/cfgmgr/vlanmgrd.cpp` | VLAN manager — gates config on STATE_VLAN/STATE_PORT/STATE_LAG |
| `src/sonic-swss/cfgmgr/intfmgrd.cpp` | Interface manager — reconciliation of kernel vs STATE_DB |
| `src/sonic-swss/cfgmgr/nbrmgr.cpp` | Neighbor manager — waits for STATE_SYSTEM_NEIGH before writing kernel neighbors |
| `src/sonic-swss/cfgmgr/stpmgrd.cpp` | STP manager — reads/writes STATE_STP_TABLE |
| `src/sonic-swss/cfgmgr/aclmgrd.cpp` | ACL manager — writes STATE_ACL_TABLE_TABLE/RULE status |
| `src/linkmgrd/src/DbInterface.cpp` | MUX link manager — writes STATE_MUX_LINKMGR/STATE_ICMP_ECHO/STATE_MUX_CABLE |
| `src/sonic-utilities/show/` | CLI consumers of STATE_DB (12+ commands) |
| `src/sonic-utilities/dump/plugins/` | Dump framework STATE_DB plugins (10+ tables) |
| `src/sonic-snmpagent/` | SNMP consumers — 6 MIBs reading 11+ STATE_DB tables |
| `src/sonic-gnmi/` | gNMI journal source — subscribe/poll/on-change for all STATE_DB |
| `src/sonic-platform-daemons/` | Platform producers — transceiver, PSU, fan, thermal, chassis, EEPROM, PCIe |
| `src/sonic-host-services/scripts/` | Host services — featured, procdockerstatsd, caclmgrd, ctrmgrd |
| `src/sonic-bgpcfgd/bgpmon/bgpmon.py` | BGP neighbor state → NEIGH_STATE_TABLE |
| `src/sonic-bmpcfgd/bmpcfgd/bmpcfgd.py` | BMP state → BMP_STATE_DB |
| `dockers/docker-database/database_config.json.j2` | Multi-instance DB config (STATE_DB, CHASSIS_STATE_DB, DPU_STATE_DB, APPL_STATE_DB) |

### Design Documents

| Document | Content |
|---|---|
| `src/sonic-gnmi/doc/grpc_telemetry.md` | "STATE_DB = Configuration state for object in CONFIG_DB" |
| `orchagent.md` (local) | orchagent STATE_DB wiring — orch classes, table name to orch mapping |
| `syncd.md` (local) | syncd as STATE_DB writer — WarmRestartTable, damping counters |
| `src/sonic-utilities/doc/Command-Reference.md` | CLI reads SWITCH_CAPABILITY, TRANSCEIVER_STATUS, etc. |
| `platform/vpp/docs/HLD/vpp-mirror.md` | SWITCH_CAPABILITY\|switch MIRROR flags in STATE_DB |
| [SONiC Architecture (wiki)](https://github.com/sonic-net/SONiC/wiki/Architecture) | Core STATE_DB role: cross-subsystem dependency resolution |
| [APPL STATE DB & Response Path HLD](https://github.com/sonic-net/SONiC/blob/master/doc/pins/appl_state_db_response_path_hld.md) | APPL_STATE_DB — why it was added, how it differs from STATE_DB |
| [Sub-port Interface HLD](https://github.com/sonic-net/SONiC/blob/master/doc/subport/sonic-sub-port-intf-hld.md) | Sub-interface state in STATE_DB |
| [Transceiver Monitor HLD](https://github.com/sonic-net/SONiC/blob/master/doc/xrcvd/transceiver-monitor-hld.md) | TRANSCEIVER_* tables |
| [Smart-switch HA Design](https://github.com/sonic-net/SONiC/blob/master/doc/smart-switch/high-availability/smart-switch-ha-detailed-design.md) | DPU_STATE_DB, CHASSIS_STATE_DB |
| [Multi-namespace DB Instances](https://github.com/sonic-net/SONiC/blob/master/doc/database/multi_namespace_db_instances.md) | Global vs per-ASIC STATE_DB |
| [Warm Restart HLD](https://github.com/sonic-net/SONiC/blob/master/doc/warm-reboot/swss_warm_restart.md) | STATE_DB flush strategy for warm vs full restart |
