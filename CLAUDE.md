# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

---

## Session Progress (last updated 2026-07-26)

### Active Work: Switchdev Bypass — SWITCHDEV_FLAG (TESTED & VERIFIED)

**SWITCHDEV_FLAG** compiled, deployed to sonic-vs, verified:
- APP_DB = 0 keys (all writes disabled)
- STATE_DB works (port state, vlan state)
- 20+ daemons running, no crashes
- Kernel ops work (bridge vlan, ip link, ip neigh)
- 5 show commands broken (all have kernel equivalents)

**Changed files**: 5 source (producerstatetable.cpp, consumertablebase.cpp, consumertable.cpp, consumerstatetable.cpp, schema.h), 5 build system, 1 script, 1 doc. See `memory/session-progress.md` for full details.

**Build command**: `./sonic-dev-lab/scripts/build-switchdev-lib.sh`

### Old Work (paused): VLAN Manager & STP Development

**Current changes in `src/sonic-swss` (submodule, dirty):**

| File | Change |
|---|---|
| `cfgmgr/vlanmgrd.cpp` | Added debug log lines in `main()` — 5 `SWSS_LOG_NOTICE` lines with "MAHMUT ... BUILD" markers |
| `Cargo.lock` | Version bumped 3→4; `swss-common` git source line removed |

These are **uncommitted** and sit in the submodule's working tree only (not committed in the submodule, not committed in the parent repo).

### Companion Repo: sonic-dev-lab

Located at `/home/mahmut/sonic_workspace/sonic-dev-lab` (remote: `github.com:mahmutolger/sonic-dev-lab`).

| Path | Content |
|---|---|
| `scripts/` | Build scripts for vlanmgrd and stpd |
| `doc/vlan.md` | 358-line VLAN implementation reference — covers 22 functions, architecture diagram, Redis table relationships, source file map, design patterns (producer-consumer, state verification, dual write, warm restart) |

### Quick Build/Deploy Workflow for sonic-vs

The user's preferred fast iteration loop (avoids full `make all`):

```bash
# 1. Enter the build container
make sonic-slave-bash

# 2. Inside the container, install deps (one-time or after clean)
sudo dpkg -i /sonic/target/debs/bookworm/libnl-3-200_*.deb \
              /sonic/target/debs/bookworm/libnl-3-dev_*.deb \
              /sonic/target/debs/bookworm/libnl-genl-3-200_*.deb \
              /sonic/target/debs/bookworm/libnl-genl-3-dev_*.deb \
              /sonic/target/debs/bookworm/libnl-route-3-200_*.deb \
              /sonic/target/debs/bookworm/libnl-route-3-dev_*.deb \
              /sonic/target/debs/bookworm/libnl-nf-3-200_*.deb \
              /sonic/target/debs/bookworm/libnl-nf-3-dev_*.deb

# 3. Build just the component (example: swss)
make target/debs/bookworm/swss_1.0.0_amd64.deb

# 4. Copy the built binary into sonic-vs docker
docker cp /sonic/target/debs/bookworm/swss_1.0.0_amd64.deb <container_id>:/tmp/
docker exec <container_id> dpkg -i /tmp/swss_1.0.0_amd64.deb
docker exec <container_id> supervisorctl restart vlanmgrd
```

Then inside the sonic-vs container, check logs:
```bash
docker exec -it sonic-vs bash
tail -f /var/log/syslog | grep MAHMUT
```

### Next Steps

1. **Stpd work**: Add debug logs to `stp_main()` function (discussed but not yet done)
2. **Commit strategy**: Move vlanmgrd.cpp changes to a proper branch; decide whether to commit in the submodule or discard after testing
3. **Build scripts**: The `sonic-dev-lab/scripts/` already has build helpers — use those for repeatable builds
4. **VLAN doc**: `sonic-dev-lab/doc/vlan.md` is pushed; reference it for architecture questions

---

## Build System Architecture

## Build System Architecture

The build system has three layers that run inside a Docker container (sonic-slave):

1. **`Makefile`** (top-level) — entry point that delegates targets to `Makefile.work` for each enabled Debian version (jessie, stretch, buster, bullseye, bookworm, trixie). Older versions are disabled by default (`NOJESSIE=1`, `NOSTRETCH=1`, etc.).

2. **`Makefile.work`** — prepares the sonic-slave Docker image, then runs `slave.mk` inside it. Handles Docker-in-Docker setup, cross-compilation configuration (`CROSS_BUILD_ENVIRON`), multiarch QEMU, worktree git fixups, and memory limits (`SONIC_BUILD_MEMORY`). The slave image tag is a content-hash of its Dockerfile and sources.list, so it auto-rebuilds when dependencies change.

3. **`slave.mk`** — the actual build logic. Loads `rules/config`, `rules/config.user` (gitignored, for local overrides), `rules/functions`, then includes ALL `rules/*.mk` and `platform/$(PLATFORM)/rules.mk`. This is where targets, dependencies, and build rules are defined.

### Recipe System

Every component is defined by a recipe (`.mk` file in `rules/`). Each recipe registers its target into one of these **target groups** (defined in `slave.mk`):

| Target group | Purpose |
|---|---|
| `SONIC_DPKG_DEBS` | Standard Debian packages built via `dpkg-buildpackage` |
| `SONIC_MAKE_DEBS` | Packages with custom Makefiles |
| `SONIC_PYTHON_STDEB_DEBS` | Python packages built with `stdeb` |
| `SONIC_DERIVED_DEBS` | Derived/sub-packages from a main deb (defined with `add_derived_package`) |
| `SONIC_COPY_DEBS` / `SONIC_COPY_FILES` | Pre-built artifacts copied from the host |
| `SONIC_ONLINE_DEBS` / `SONIC_ONLINE_FILES` | Artifacts downloaded from URLs |
| `SONIC_SIMPLE_DOCKER_IMAGES` | Docker images from static Dockerfiles |
| `SONIC_DOCKER_IMAGES` | Docker images with dynamically generated Dockerfiles from Jinja2 templates (`.j2`) |
| `SONIC_PYTHON_WHEELS` | Python wheels |

A recipe sets `_SRC_PATH`, `_DEPENDS` (build-time), `_RDEPENDS` (runtime), and other metadata on its target variable, then appends itself to the appropriate group. Derived packages (dev, dbgsym, Python bindings) use `add_derived_package`.

### Dependency Files

Each `.mk` file has a parallel `.dep` file (e.g., `swss.mk` + `swss.dep`). The `.dep` file handles URL-based dependencies and hash verification for downloaded artifacts.

### Docker Image Build Pattern

Docker images use Jinja2 templates (`Dockerfile.j2`). The template receives the list of debs/wheels from the recipe and generates `COPY` + `install` steps. Docker images form a layer hierarchy — each `_LOAD_DOCKERS` pulls in a base image (e.g., `docker-database` loads `docker-config-engine-trixie`).

## Key Directories

- **`rules/`** — ~330+ recipe files (`.mk` + `.dep` pairs) defining every component
- **`src/`** — Git submodules and source directories for all SONiC components
- **`dockers/`** — Dockerfile templates (`.j2`) and supporting files for each container image
- **`platform/`** — Vendor-specific build rules, submodules, and platform code (broadcom, mellanox, marvell-*, vs, etc.)
- **`device/`** — Per-device configuration, plugins, and platform-specific scripts (organized by vendor)
- **`installer/`** — ONIE installer image creation scripts
- **`files/`** — Configuration files, init scripts, and templates baked into the final image
- **`scripts/`** — Build helper scripts (SBOM generation, version control, build info, log processing)
- **`sonic-slave-*/`** — Build container Dockerfile definitions per Debian release (trixie, bookworm, bullseye, etc.)
- **`target/`** — All build output: `debs/$(BLDENV)/`, `python-wheels/$(BLDENV)/`, `files/$(BLDENV)/`, and final `.bin` installer images

## Build Commands

```bash
# First-time setup
make init                  # Initialize submodules and build environment
make configure PLATFORM=vs # Configure for a specific ASIC platform

# Full build
make SONIC_BUILD_JOBS=4 all                    # Build everything
make SONIC_BUILD_JOBS=4 BUILD_SKIP_TEST=y all  # Skip tests for faster iteration
make SONIC_BUILD_JOBS=4 target/sonic-vs.img.gz # Build only the VS installer image

# Build individual components
make target/debs/bookworm/swss_1.0.0_amd64.deb    # Single .deb package
make target/docker-database.gz                     # Single Docker image
make target/debs/bookworm/swss_1.0.0_amd64.deb-clean  # Clean a single target

# Debug/development
make sonic-slave-bash   # Enter interactive shell inside the build container
make sonic-slave-build  # Force rebuild the sonic-slave Docker image
make list               # Print all available build targets
make clean              # Clean build artifacts
make distclean           # Clean + remove platform configuration

# List all targets
make list
```

## Important Conventions

### Commit Format
```
[component/folder]: Description intent of your changes

[List of changes]

Signed-off-by: Your Name your@email.com
```
All commits MUST include `Signed-off-by:` — this is a DCO requirement.

### Source Management
- **Do NOT modify files in `src/` directly** — each directory there is a git submodule. Changes must go to the respective submodule repository, then the submodule pointer is updated in this repo.
- Python 2 packages are disabled by default in Bullseye+ builds (`ENABLE_PY2_MODULES = n`).

### Build Configuration
- `rules/config` — default build configuration (commented-out options)
- `rules/config.user` — gitignored; place persistent local overrides here
- `SONIC_BUILD_JOBS` — parallelism within the build (auto-detected from CPU/RAM, clamped to [1,8])
- `SONIC_CONFIG_MAKE_JOBS` — parallelism per package (`nproc`)
- Debian build environment is selected by `BLDENV` (currently defaults: bookworm and trixie are active)

### Feature Flags
Use `ENABLE_*` for features that change behavior of included components, and `INCLUDE_*` for features that add or remove entire components. Many are gated in `rules/config`.

### Docker-in-Docker Modes
- **Default (DinD)**: `--privileged` container runs its own dockerd; images tagged `sonic:latest`
- **Native (DooD)**: `SONIC_CONFIG_USE_NATIVE_DOCKERD_FOR_BUILD=y` — mounts host Docker socket; images tagged `$(USER):$(SLAVE_TAG)` to avoid conflicts. Faster but requires special FROM handling in Dockerfiles.

### Debian Version Management
The `IMAGE_DISTRO` variable (currently `trixie`) controls which Debian version's packages go into the final image. Build slaves exist per Debian version. Older versions (jessie, stretch, buster, bullseye) are disabled by default via `NO*` flags.

## Gotchas

- `root` or `sudo` make is not supported — add user to `docker` group
- The `overlay` kernel module must be loaded (`sudo modprobe overlay`)
- Submodule `.git` files reference relative paths by default; the `make init` target rewrites them
- Building from a git worktree requires additional bind-mounts (handled automatically by `Makefile.work`)
- Full builds require 100+ GiB disk and 2-6 hours
- `SONIC_BUILD_MEMORY` constrains OOM kills to the build container rather than killing host processes
- When changing `sonic-slave-*/Dockerfile.j2`, the slave auto-rebuilds via content-hash tag change
