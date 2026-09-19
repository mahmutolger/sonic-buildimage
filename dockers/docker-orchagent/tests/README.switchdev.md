# QEMU VS switchdev startup

Set `ENABLE_SWITCHDEV = y` in `rules/config.user` and rebuild swss-common,
sairedis, swss, their Docker images, and the final VM image. The default is `n`.
The build mode is part of package/image cache dependencies. The compile-time
`SWITCHDEV_FLAG` and image-baked QEMU startup mode come from that same setting.
A runtime environment variable alone cannot change the compiled dataplane.

For VS images, `docker-init.sh` maps the existing data NICs before starting
Supervisor. The mapping matches lane lists in `lanemap.ini` and `port_config.ini`;
it does not assume Ethernet numbering or rewrite either file. Missing adapters
are skipped, preexisting SONiC names are accepted, and collisions fail before
any change. `eth0` is untouched. Administrative state is preserved through the
rename; portmgrd applies CONFIG_DB admin state after portsyncd publishes the
actual interface in STATE_DB. Restarting swss does not rename those ports again.

The switchdev Supervisor and critical-process lists use one manager list.
portsyncd starts after rsyslog; kernel managers start after portsyncd and retry
individual ports until STATE_DB is ready. No all-configured-port readiness gate
is used. SAI orchagent, swssconfig, counters, buffer and copp programs are not
started by this profile. Optional VLAN ARP/ND helpers wait on kernel managers.
VXLAN, SAI neighbor restoration, DualToR tunnel handling, and other unlisted
feature processes are outside this initial QEMU profile.

The syncd **container remains solely for existing host swss peer coordination**.
It runs Supervisor and rsyslog, never the syncd daemon or its startup wrapper.
It has no dataplane role. No kernel manager depends on it. Its critical list
contains rsyslog only. Existing binary early-return guards remain as protection.
Removing that container entirely would require separate host service changes.

Focused validation (no VM mutation):

```sh
python3 -m unittest discover -s dockers/docker-orchagent/tests -v
```

After deployment, verify automatic interface mapping, configured-present port
STATE_DB entries, empty APP_DB, expected manager health, and absence of SAI
processes. Restart portsyncd/swss and reboot the VM. Then test connected endpoint
VLAN traffic and configured routed traffic. Missing management carrier must be
fixed in the GNS3 topology; these source changes do not provide a management IP.
