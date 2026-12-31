# Installation and upgrades

[中文](installation.md) · [README](../README_en.md) · [Deployment contract](../deploy/README.md)

**Use the latest stable Release for regular use and production deployments.**
After installation, run `cc-remote update` to upgrade to the latest stable version;
see [subsequent updates](#subsequent-updates). Use a tested source snapshot for
development, debugging or testing unreleased features. Published artifacts follow
their tag's features and protocol and may lag the source branch. This guide selects the installation path;
[deploy/README.md](../deploy/README.md) remains authoritative for staging,
activation, rollback and acceptance. Existing custom services retain their
ownership, private configuration and installation layout.

[Release packages](#release-install) · [Source deployment](#source-install)

<a id="release-install"></a>

## Install from GitHub Releases

Open the [release page](https://github.com/muggle-stack/cc-remote/releases/latest). These steps apply to
versions with a **Quick start** command. For older builds, follow the guide at the corresponding tag.

| Situation | Start here |
|---|---|
| Just trying it | Run the release command on your computer and choose 3 for a [local trial](#local-preview). |
| Hosting a server | Run the release command on the Linux server, choose 1, then enter the domain and web password. |
| Server already available | In Device Center → Add device → Install and pair, copy the installation command to the target computer. Generate the code only when prompted. |
| Already paired | Reuse existing credentials. Check [updates and migration](#subsequent-updates) first. |

The commands on the release page and in Device Center download and verify the pinned bootstrap script.
Python and dependencies require network access on a fresh machine. See [download options](#download-configuration).

### Manual installation

Published releases split Relay and Wrapper into system/architecture-specific
artifacts. Relay contains only the backend and prebuilt Web client; Wrapper
contains only the local control plane. Both bundle `uv` and create a managed
Python 3.13 environment during installation. Users do not need to clone the
repository, install Node, or paste tokens into service definitions.

| Role | System | Architectures | Service |
|---|---|---|---|
| Relay | Ubuntu 22.04+ / Debian 12+ | x86_64, arm64 | systemd + Caddy |
| Wrapper | macOS | Intel, Apple Silicon | per-user LaunchAgent |
| Wrapper | glibc Linux with systemd or an existing Supervisor (Ubuntu 22.04+ / Debian 12+ recommended) | x86_64, arm64 | systemd / Supervisor under the chosen user |

### 1) Download and verify the bootstrap

Confirm the version and release attestation on GitHub. In an empty directory, set
`CC_REMOTE_VERSION` to the published version without the leading `v` and
download the bootstrap and checksums from that release. Continue only if
the verification prints `install.sh: OK`.

```bash
: "${CC_REMOTE_VERSION:?Set the published version first}"
release_base="https://github.com/muggle-stack/cc-remote/releases/download/v${CC_REMOTE_VERSION}"
curl -fLO "$release_base/install.sh"
curl -fLO "$release_base/SHA256SUMS"

# Linux
grep ' install.sh$' SHA256SUMS | sha256sum -c -
# On macOS use:
# grep ' install.sh$' SHA256SUMS | shasum -a 256 -c -
chmod +x install.sh
```

The bootstrap detects OS/CPU, downloads only the selected role artifact, and
checks its SHA-256 before extraction or execution.

### 2) Install Relay on the VPS

Point the domain's A/AAAA record at the VPS, open ports 80/443, then run:

```bash
./install.sh relay --domain remote.example.com
```

On Linux the script requests `sudo` itself. A first install asks interactively
for a web password of at least 16 characters, generates Relay secrets, installs
Caddy/systemd, and performs immutable staging, atomic `current` activation, and
rollback under `/opt/cc-remote/releases/`. An existing
`/opt/cc-remote/.env` is preserved.

To add direct LAN/Tailscale IPv4 access to the same Relay, opt in on the first
install:

```bash
./install.sh relay --domain remote.example.com --allow-private-origins
```

This binds the Relay to `0.0.0.0:8765`; Caddy still serves the public domain
over HTTPS. Port 8765 is then present on every IPv4 interface, so use the host
firewall to admit only trusted LAN/Tailscale peers. Existing installs preserve
`.env`; enable this mode by setting both `RELAY_HOST=0.0.0.0` and
`ALLOW_PRIVATE_ORIGINS=1` there before upgrading with the same option.

Open `https://remote.example.com/`, sign in and choose **Device Center → Add device**.
Wait to generate the code until the computer prompts you.

### 3) Connect the computer running Codex or Claude

Sign in to the engine you plan to use. Codex-only installations do not require Claude Code.
Claude defaults to `~/.local/bin/claude`. Set an absolute `CLAUDE_BIN` in the service configuration for a custom path.

Copy the installation command from Device Center. If you already verified the new bootstrap
on the target computer, you can also run it directly:

```bash
bash install.sh wrapper --relay https://remote.example.com --name "My laptop"
```

Wait for the prompt, generate a single-use code in the browser and paste it in the terminal.
The terminal hides the input. Codes expire after 10 minutes by default. After an invalid or expired code
you have up to three attempts in total. Unattended installs still accept `--pair CODE`. Keep codes out of logs.
Check that the device appears online, then select your engine. Verify registration from a separate terminal with
`cc-remote update --check`.

Run the macOS installer as the logged-in desktop user; it creates a per-user
LaunchAgent. Linux requests `sudo`, while Wrapper and all model/tool descendants
still run as the ordinary user who started installation. The long-lived device
credential is stored only in a mode-`0600` private config:
`~/.cc-remote/device.json` on macOS or `/etc/cc-remote/device.env` on Linux. It
is never embedded in a plist, systemd unit, or release directory.

Codex prepares a local shared connection by default. Terminal and cc-remote
sessions selecting the same account can use the same session service. After
installation or upgrade activation, Wrapper checks each account's CLI, running
server version and actual transport; the installer prints the result. Existing
servers are reused. A private terminal opened before installation must finish
its work and be reopened normally. Missing CLIs, version mismatches and failed
connections are reported without restarting active Codex work. An explicit
`CC_REMOTE_CODEX_DAEMON=off` setting is preserved.
In the default shared mode, connection failure is reported instead of silently
starting a private session server.

These checks send no model messages and use `codex` from the service's PATH.
Shell aliases, extra launch arguments and existing terminal connections still
need [shared-control acceptance](../deploy/README.md#codex-code-shared-control-plane-acceptance).
Select the same `CODEX_HOME` for multiple accounts. Native Claude CLI and Codex
App attachment are separate; this installation does not automatically attach them.

#### Optional DSH Desktop sharing and Web handoff on macOS

If Desktop or the CLI is detected during first interactive pairing, press
Enter to enable sharing or enter `n` to skip it and keep existing settings.
Desktop is optional. Desktop and Web must both run `0.3.0-rc.4` or both run `0.4.0-rc.2`.
Fresh installs default to 0.4.0-rc.2. Follow the [migration checks](dsh-integration.md#upgrading-to-04)
before upgrading an existing DSH store. For a new Web service,
the installer reuses a compatible npm CLI and Node.js when available. Otherwise
it downloads and verifies a private runtime from nodejs.org and registry.npmjs.org.
This leaves global commands and user credentials alone. Sign in through DSH
if necessary. The official side chat plugin remains optional.
For unattended setup, explicitly add `--dsh-handoff`
to the Wrapper command. On an already paired standard installation, run

```bash
bash install.sh wrapper --dsh-handoff
```

The installer reuses a recognized local Web service or creates a loopback-only
user service. Web works independently without Desktop. If Desktop is already
open, finish work and quit and reopen it once. Handoff preserves history and
never resends an interrupted prompt. If readiness or idleness cannot be
confirmed, the installer keeps the old setup. Check the separate DSH result.
Regular upgrades keep the selection. See [requirements and recovery](dsh-integration.md#installer-managed-handoff).

<a id="local-preview"></a>

### Local trial

In a regular macOS or glibc Linux terminal, choose 3 in the release wizard or run
`bash install.sh local` with the verified bootstrap. The terminal displays a random loopback
URL and temporary password. Press Ctrl+C to stop. No administrator rights, pairing, public
domain or permanent service required. The address works on the same computer only.

The trial uses your real files and native CLI accounts. Start it from a trusted working directory.
State lives under `~/.cc-remote/local-preview`. Native sessions and work files survive exit.
The Mac version also downloads the Linux Relay package for static Web assets and a universal
dependency lock. The native Wrapper package supplies the executables.

To prepare a local trial ahead of time, select a new directory and leave it in place:

```bash
bash install.sh local --prepare "$HOME/cc-remote-preview"
bash "$HOME/cc-remote-preview/install.sh" local --offline
```

The second command reuses this computer's cached packages, Python and dependencies.
Model providers may still require internet access. The kit does not supply server OS packages or TLS certificates.

### Subsequent updates

<a id="managed-migration"></a>

Standard Release installs on macOS LaunchAgent and Linux systemd automatically register
in-app updates. Explicit disable policies are preserved. Older installations may prompt
for system authorization. For a manual installation, update from source or rebuild your image
as before. [Review migration options](#migrate-an-older-linux-installation) before changing an existing service.
A server-only update leaves devices untouched.

Installers containing the management command register `cc-remote` at
`~/.local/bin/cc-remote` on macOS and `/usr/local/bin/cc-remote` on Linux.
Add `~/.local/bin` to your macOS `PATH`. After the initial installation, use an
independent terminal or SSH connection:

```bash
cc-remote update --check   # No bundle download or service restart
cc-remote update           # Update this device and use an existing authorized Relay route when configured
```

Use `--version` to select an exact published version; downgrades are refused.
If both roles are installed, select `--role relay` or `--role wrapper`.
Linux requests `sudo` and retains the original Wrapper service user; macOS runs
as the desktop user. Newer releases can cross chat-protocol versions. Device
updates inspect their paired Relay and use an existing authorized SSH route to
update it when configured. Devices can install independently when the Relay is
temporarily unreachable or they lack server-update permission. Server and device
maintenance remain available while their chat versions catch up.

For the first upstream upgrade, run `cc-remote update --relay-ssh operator@relay-host`
(an SSH config alias is also supported). The target is saved for subsequent
updates. This SSH account needs noninteractive sudo access to the managed updater
and systemd. Linux uses the original Wrapper user's SSH identity. Pairing tokens
never grant server administration, and private keys are not copied. A submitted
server transaction is verified before its associated device attempt proceeds.
The server runs an independent systemd job. After a lost connection, the next invocation checks the same recorded
`upstream-update.json` transaction instead of launching another. Inspect the
recorded unit's logs and rollback report on failure.

Update errors identify the failing stage (release download, Relay health/version
check, or SSH submission) and distinguish DNS, TLS, timeouts, SSH authentication
and sudo access problems. Check your network, proxy, certificates or administrator
access as indicated. The updater never changes proxy rules, selects proxy nodes,
or disables TLS verification. Preflight failures report that the existing service
and data were unchanged; rollback results are reported only after actual changes.

The new remote launcher stores private launch receipts under
`/opt/cc-remote/update-jobs/`. First submissions and retries use the same job ID
and lock: a request lost before delivery can be submitted on the next update;
an accepted job is only followed. A receipt whose systemd unit has disappeared
still requires inspection of the original job and rollback state. Older pending
records without server receipts cannot be cleared merely because their unit is
missing. Follow the reported `systemctl`, `journalctl` and public-version checks,
and preserve the original record when reconciling its outcome.

When upgrading from v4.0.1, the old command does not recognize `--relay-ssh`, but
the downloaded installer still checks the Relay before local activation. An
interactive terminal asks for the existing SSH admin host when needed. For
automation, use `CC_REMOTE_RELAY_SSH=operator@relay-host cc-remote update` on Mac,
or `sudo CC_REMOTE_RELAY_SSH=operator@relay-host cc-remote update` on Linux.
Verified connection settings are saved for future upgrades. Direct upgrades with
the new Wrapper installer perform the same check and accept `--relay-ssh` and
`--allow-protocol-change`.

The command verifies SHA-256, archive paths, platform and version before calling
the existing immutable installer with its state snapshot and failed-activation
rollback. Account, pairing and external configuration remain intact; no re-pairing
occurs. The same version does not restart services, concurrent updates are locked
out, and failed activations are not retried automatically. Prebuilt Web assets
and locked dependencies are used; users do not run CI, pytest or Node builds.
Update the Electron application separately.
An activated Wrapper upgrade prints the Codex connection result described above;
`--check` does not configure or run local acceptance checks.
Ordinary updates keep the independent Claude service running. Updates wait for
in-process Claude, BTW and queued work. A managed Claude service SDK change
waits for its own work to drain, then switches the service and Wrapper together
and verifies their handshake. Idle sessions resume from their existing IDs.
Older updaters first need a release with the same SDK and migration support.
For local wire changes and custom service launchers, see the
[Claude service migration procedure](claude-session-service.md).

Starting with v4.0.10, installers record the previous code, service configuration and
private-state snapshot before switching. After acceptance, retain the active
release and one complete previous rollback set. `deploy/cleanup.py` retires only
recorded, proven older generations. References from the independent Claude
service, Codex daemons, process working directories, open files and retained
symlinks keep older artifacts protected; cleanup never restarts tasks. Unknown
provenance, insufficient visibility, failed checks or unresolved transactions
defer deletion with a warning, without undoing a committed upgrade. Running
the same-version `cc-remote update` retries safe cleanup after fresh health and
native Codex configuration checks; `--check` never cleans up.
Records live in `.release-generations.json`, `rollback-config/` and `rollback-data/`
under the installation root. Unknown historical backups are never inferred by name.
**Automatic retention ships in v4.0.10**, including upgrades started by an older
updater. Unresolved indirect service commands, such as shell strings or Python
module invocations, retain additional generations and require an explicitly
reviewed cleanup inventory. v4.0.9 and earlier do not clean up automatically.

The maintenance channel has a separate stable schema, so an incompatible chat
link can still check, start and observe updates. Pin an exact `--version` when
needed. `--allow-protocol-change` remains a compatibility option. Reload Web/PWA
clients after updating. Installed older updaters keep their original behavior.
To adopt this flow once, run the verified new Release's `install.sh` directly, or
use the old CLI's `--allow-protocol-change` option from an independent terminal.

The CLI and in-app updater share `download-cache/` under the installation root.
Downloads bind their source, version, platform and SHA-256, allowing verified
archives and interrupted Range transfers to be reused across attempts. Complete
files are hashed again before use. Success and cancellation remove their cached
files. Failed attempts retain at most 512 MiB and eight entries for 24 hours.
Enabled maintenance checks expired entries hourly and subsequent updates also
sweep them. Extraction directories retain their worker's process identity, so
departed workers' staging is reclaimed under the installation lock.

v4.0.0 and earlier do not install this command. Upgrade once using the procedure
below to a release that includes it. Unregistered source trees and image rebuilds
are not automatically adopted. Existing Supervisor-managed Linux Wrappers can
join the same updater using the procedure below. Immutable Mac layouts can be explicitly registered
with `deploy/install_cli.py --root ... --destination ~/.local/bin/cc-remote
--role wrapper --user ... --service-label ...` after verifying the root and
LaunchAgent match. Future updates preserve that root, label and environment.
Unregistered custom layouts are never automatically adopted.

#### Migrate an older Linux installation

Copying source or manually switching `current` does not register the updater.
v4.0.10 provides an explicit migration entry point. Obtain a v4.0.10 or newer
Release installer, then run as the installation
administrator from an independent terminal:

```bash
./install.sh wrapper --user youruser --adopt-root /absolute/legacy/installation
```

The installer validates the existing `cc-remote-wrapper` systemd service's
user, command, immutable root and environment layout, migrates the Wrapper to
`/opt/cc-remote-wrapper/`, and registers `/usr/local/bin/cc-remote`. It preserves
existing `/etc/cc-remote/` credentials, proxy/account settings and service policy.
Do not supply a new pairing code. The independent Claude service is not restarted
and native sessions are not copied. Custom commands, systemd drop-ins or ambiguous
layouts are refused and need reconciliation under the deployment guide first.
The original tree stays available for rollback/live dependencies; the migration
does not prune it. Later standard updates clean only recorded artifacts inside
the new root. Do not run the old deployment workflow concurrently with migration.

#### Linux Supervisor installation and adoption

v4.0.10 supports an existing Supervisor, including Linux containers without
systemd. First install/adopt using a v4.0.10 or newer bundle, then use the same
`cc-remote update`. The installer does not install systemd, start supervisord,
or rebuild a container image.
Older interfaces, including Supervisor 4.2.1/4.2.4, retain the same preflight
checks. Unapplied changes to the selected service must be reconciled first;
the installer does not skip validation or automatically restart other services.

Use an existing root-owned Supervisor with a local Unix control socket. Specify
its actual configuration explicitly; do not rely on supervisorctl search paths.
Prepare a root-owned 0600 external Wrapper environment file using
`deploy/env.wrapper.example`. When replacing a custom launcher, reconcile its
state/Work directories, cwd, account selection, proxies, `CLAUDE_BIN` and
`CC_REMOTE_CLAUDE_SERVICE_SOCKET` first. Do not copy native login credentials.
Values are literal: no shell evaluation or variable interpolation.

```bash
# Administrator, independent terminal; replace paths with the actual installation.
./install.sh wrapper --user root --home /root \
  --service-manager supervisor --install-root /srv/cc-remote \
  --supervisor-config /etc/supervisor/supervisord.conf \
  --service-file /etc/supervisor/conf.d/cc-remote.conf --service-name wrapper \
  --env-file /etc/cc-remote/wrapper.env --device-file /root/.cc-remote/device.json \
  --adopt-supervisor
```

`--adopt-supervisor` explicitly replaces an existing Wrapper command on the first
adoption. It requires that named program and an immutable `current → releases/<old>`
layout. If the program is in the main config, `--service-file` may equal
`--supervisor-config`: only the selected program section changes; other sections
remain intact. Verify the prepared environment matches the old launcher, especially
private-state and Work paths. Arbitrary scripts are not executed or guessed at.
For inherited variables previously cleared by the launcher, use, for example,
`CC_REMOTE_SUPERVISOR_UNSET_ENV=ALL_PROXY,all_proxy,CLAUDE_CONFIG_DIR,CODEX_HOME`.
Only account selectors, Python environment and proxy variables can be cleared;
preserve existing account selection rather than changing it during adoption.

For a fresh install, omit `--adopt-supervisor`, select an unused dedicated program
file covered by the existing `[include] files=` pattern, and add `--relay ... --pair ...`.
`--user` can name an existing non-root account; root must be requested explicitly.
The trusted bootstrap reads external configuration, then switches to that account
and HOME. Existing JSON pairing stays in place; an external `device.env` is also
supported. Managed roots and startup configuration must be root-owned and protected
from replacement by other users. Writable source trees are not adopted implicitly.

This reuses checksum verification, installation locking, immutable activation,
private-state snapshots and failure rollback. Only the selected Wrapper is
stopped/started; no Supervisor daemon reload, restart-all or independent Claude
service restart occurs. Acceptance registers `/usr/local/bin/cc-remote` and
`installation.json`. Later updates reuse the bound directory, account, HOME,
configuration and manager without extra flags. The retention policy above applies;
incomplete process visibility in a container defers cleanup. Persistence across
image rebuilds and starting Supervisor remain responsibilities of the runtime.

Default roots are `~/Library/Application Support/cc-remote/` on Mac,
`/opt/cc-remote-wrapper/` for Linux devices and `/opt/cc-remote/` on the VPS.
Each keeps immutable versions under `releases/` and selects one with `current`;
private configuration/state stays outside release directories.

To upgrade an older installation, download the new version's `install.sh` and
rerun it. Relay still needs `--domain`; a previously paired Wrapper needs only:

```bash
./install.sh wrapper
```

Complete protocol upgrades for Relay, Web, and every Wrapper in one maintenance
window, then hard-refresh open browser tabs. The installers retain the previous
release and restore both `current` and the service definition if activation
does not become healthy.

### Download configuration

Use `CC_REMOTE_ASSET_DIR=/absolute/path bash install.sh` to load the matching release packages
and `SHA256SUMS` from disk. Each package is verified. This only replaces artifact downloads.
Regular installation may still need network access for OS packages, Python and dependencies.

`CC_REMOTE_RELEASE_BASE_URL` can select a trusted artifact mirror or local `file://`
source containing the matching bundles and `SHA256SUMS`. `UV_DEFAULT_INDEX` and
`UV_PYTHON_INSTALL_MIRROR` configure dependency/runtime downloads. Hash validation
still applies. A failed download before installation can be retried; a lost
connection during activation requires inspecting the original transaction first.

<a id="source-install"></a>

## Production deploy (public VPS relay + wrapper on your machine)

The source-staging path below is recommended for current features and also
supports custom deployments and recovery. Move the relay to the public internet; the wrapper dials it
**outbound** over `wss://`, and phones hit the same domain. The model link is
untouched.

For AI-assisted deployment, use the repository's
[deployment skill](../.agents/skills/cc-remote-deploy/SKILL.md) and
[shared-control acceptance](../deploy/README.md#codex-code-shared-control-plane-acceptance):
each Codex Code account's CLI and Wrapper must connect to the same official
daemon. After deployment, a supported installed Codex App can be offered
[optional attachment](../deploy/README.md#optional-codex-app-attachment). The agent
asks first; declining or deferring leaves the App unchanged and does not block
cc-remote deployment. Existing explicit attachment authorization does not need
another question. Follow the separate [macOS](codex-desktop-launcher.md) or
[Linux](codex-desktop-linux.md) procedure, preserve account boundaries, and
verify CLI, Wrapper and App connections individually.

```
your machine wrapper ──wss:443──▶ Caddy(VPS, auto HTTPS) ──▶ relay(127.0.0.1:8765) ◀──wss:443── phone browser
                                                                └─ serves web/dist (same origin)
```

### Prerequisites

- **VPS**: Ubuntu 22.04+ / Debian 12+ (another supported Debian-family host; source/CI verification uses Python 3.13) with **ports 80 + 443** open (80 for Let's Encrypt, 443 for wss).
- **Domain**: an A record pointing at the VPS IP (Caddy auto-provisions + renews the TLS cert).
- **Your machine**: macOS or glibc Linux, with outbound 443 allowed. Preserve its existing service manager when upgrading.

If you do not have a domain yet, a temporary public-IPv4 + plain-HTTP/WS
escape hatch is also supported: open port 80 on the VPS and allow outbound 80
from the wrapper machine. Caddy still proxies to the loopback-only relay, so
request limits and service hardening remain in place, but there is **no
transport encryption**: the login password, cookie, wrapper token, and all
session content can be read or modified on the network path.

### 1) Generate tokens / password

```bash
openssl rand -hex 32   # WRAPPER_TOKEN (must match on relay + wrapper)
openssl rand -hex 32   # SESSION_SECRET (relay)
# also pick a LOGIN_PASSWORD (web login password)
```

### 2) Test and freeze one source snapshot

Use Node 24. Run the complete gate in [AGENTS.md](../AGENTS.md#commit-and-pr-gate),
then freeze those tested source files and the built web client together. Keep
credentials, private state, `.git`, virtual environments and dependencies outside
the snapshot. Every target must use these same bytes. The web build commands are:

These commands are already part of the full gate; do not rerun them after it passes.

```bash
npm --prefix web ci
npm --prefix web run build   # produces web/dist/
```

Validate the source/Web protocol pair with `deploy/validate_protocol_bundle.py`
as described in the deployment contract. No browser secret is needed for a build.

**Stage every target before changing live services.** The commands below describe
the Relay and Wrapper separately; do not activate Relay until every Wrapper stage
has passed validation. Protocol v90 cannot be mixed with older clients. Stop old
incompatible Wrappers, activate Relay + Web, then activate Wrappers and hard-refresh
browser tabs. Wrapper activation must snapshot Work SQLite and private profile
control state with `deploy/work_registry_snapshot.py`; this is not limited to
upgrades from a particular old protocol. Rollback restores the matching state
before starting old code. Never copy only a live SQLite database without its WAL.

### 3) Upload staging, then publish it as an atomic release

```bash
# dev machine: the normal account writes its own staging directory, not root-owned /opt
rsync -av --delete --exclude='.git' --exclude='.venv' \
  --exclude='web/node_modules' --exclude='.env' \
  /absolute/path/to/tested-snapshot/ "<vps-user>@<vps>:~/cc-remote-upload/"

# VPS: never overlay the running /opt tree with the staging upload
ssh "<vps-user>@<vps>"
sudo mkdir -p /opt/cc-remote
```

The installer copies staging into a new
`/opt/cc-remote/releases/release-*`, builds a release-local venv, and switches
`/opt/cc-remote/current` atomically only after every check passes. The previous
full code, `web/dist`, and venv remain available for rollback; the dirty live
tree is never updated with `rsync --delete`.

### 4) VPS: fill `.env` + run setup

```bash
# on the VPS: .env is the only runtime config shared by releases
sudo test -f /opt/cc-remote/.env || sudo install -m 600 \
  ~/cc-remote-upload/deploy/env.relay.example /opt/cc-remote/.env
sudoedit /opt/cc-remote/.env
# set LOGIN_PASSWORD / SESSION_SECRET / WRAPPER_TOKEN and keep:
# WEB_STATIC_DIR=/opt/cc-remote/current/web/dist

# Activate only after ALL Wrapper stages pass; stop incompatible old Wrappers first.
sudo bash ~/cc-remote-upload/deploy/setup-vps.sh \
  your-domain.com ~/cc-remote-upload
```

For a public-IPv4-only deployment, use this matching configuration and target:

```ini
# /opt/cc-remote/.env
PUBLIC_ORIGIN=http://your-public-ip
ALLOW_INSECURE_HTTP=1
```

```bash
sudo bash ~/cc-remote-upload/deploy/setup-vps.sh \
  your-public-ip ~/cc-remote-upload
```

The installer selects the plain-HTTP Caddy template only when the opt-in is
enabled, the argument is a public IPv4 address, and `PUBLIC_ORIGIN` matches it
exactly. Private, loopback, reserved, and malformed addresses fail closed.

The script installs `python3-venv` + Caddy, creates the `ccremote` service user,
builds an immutable release and its venv, merges Caddy configuration, atomically
switches `current`, and restarts the relay. If restart/readiness fails, `current`,
the Caddyfile, and the systemd unit roll back as one transaction and the previous
release's `/healthz` is verified. Start the v90 wrapper after success.

Verify:

```bash
curl https://your-domain.com/healthz
# Check ok and protocol; Wrapper connectivity is checked after Wrapper activation.
```

In insecure mode, use `curl http://your-public-ip/healthz` instead.

### 5) Stage and activate Wrappers

For a new managed installation, build the Wrapper role package from the same
frozen snapshot. Use a builder and a verified `uv` executable matching the target
OS/architecture; the pinned uv/Python versions are in `deploy/uv-version.txt` and
`deploy/python-version.txt`. The [release workflow](../.github/workflows/release.yml)
shows the complete platform matrix. Example for macOS arm64 (replace all paths
and the Git SHA):

```bash
cd /absolute/path/to/tested-snapshot
python3.13 -m deploy.build_release \
  --output-dir /absolute/path/to/artifacts \
  --role wrapper --os darwin --arch arm64 --native-bridge \
  --uv-bin /absolute/path/to/verified/uv \
  --git-sha FULL_40_CHARACTER_COMMIT_SHA
```

Official Wrapper packages build the Gemini MCP bridge with `cc` on the builder.
The target needs no compiler. The bridge targets macOS 12.0. Linux builders
also need `readelf` to verify that the bridge requires no glibc symbols
newer than 2.35. Omit `--native-bridge` for a Python-only build.
A missing or unusable binary selects Python before any tools are mounted.
Upgrade a separate Gemini service when it is idle to use the new package.

After verifying and unpacking the matching archive on the Wrapper host, use its
installer; it owns the private configuration, service, immutable release and
rollback transaction. It requires the daily Claude CLI noted above:

```bash
bash /absolute/path/to/unpacked-wrapper/deploy/install-wrapper.sh \
  /absolute/path/to/unpacked-wrapper \
  --relay https://remote.example.com \
  --pair XXXXX-XXXXX-XXXXX-XXXXX --name "My laptop"
```

Run this macOS example as the logged-in desktop user. A direct Linux invocation
of the bundled script requires `sudo bash` and `--user youruser`, with `youruser`
replaced by the ordinary account that will run Wrapper.

An existing paired installation omits `--relay`/`--pair`/`--name`. Do not use a
first-install template to replace a custom topology. For an existing manually
managed immutable Wrapper, `deploy/prepare_wrapper_stage.py` validates the stage
and prepares its environment; it **does not activate**. Use its `--help` and the
existing installation's activation transaction. Keep the same service user and
external configuration, snapshot private state while stopped, atomically switch
`current`, validate, and retain the old release for rollback.

When the dependency lock and Python pin match the active release, use
`prepare_wrapper_stage.py --defer-identical` to validate the staged code with
that verified environment. Let the activator materialize the release environment.
Keep throwaway preflight environments in `TemporaryDirectory` scopes. Source
jobs retain their manifests, receipts and one complete rollback set, then retire
completed build bundles, uploads and desktop staging copies through
`deploy/cleanup.py`. Record cleanup failures and finish their recovery using the
original journal. Installation success and deferred cleanup are separate outcomes.

Linux credentials belong in root-only `/etc/cc-remote/wrapper.env` and/or
`/etc/cc-remote/device.env`, not a source `.env`; macOS uses installer-managed
private files under the desktop user. A self-hosted Wrapper must be activated
from an independent controller or one OS-owned job that survives its shutdown.
A dropped SSH/control connection is an unknown result: inspect that original
transaction before retrying.

Office conversion is optional on a Linux Wrapper:

```bash
sudo apt-get update
sudo apt-get install -y libreoffice bubblewrap
```

This is for DOCX/PPTX and other convertible Office formats. **XLSX previews need
neither package** and also work on macOS. Do not install converters on Relay.

#### Pair a Mac or Linux machine from Device Center (recommended)

Skip this section if the installer already paired and started the machine.
These commands are for a manually managed source installation; do not start a
second Wrapper for the same device.

Open **Device Center → Add device → Source environment**. Run the following commands in
the prepared repository. Generate the single-use code at the prompt. It expires after 10 minutes by default.

```bash
.venv/bin/python -m cc_remote.device pair https://your-domain.com --name "My laptop"
.venv/bin/python -m cc_remote.wrapper
```

Interactive pairing stores a mode-`0600` credential in
`~/.cc-remote/device.json`. For a Linux systemd service, write the credential
straight to a root-only EnvironmentFile and restart the wrapper:

```bash
sudo .venv/bin/python -m cc_remote.device pair \
  https://your-domain.com \
  --name "My server" --env-file /etc/cc-remote/device.env
sudo systemctl restart cc-remote-wrapper
```

The relay stores only the credential hash. Device Center shows online/offline
state and supports switching, renaming, and per-device revocation. The legacy
manual `WRAPPER_TOKEN` / `WRAPPER_TOKENS_JSON` path remains compatible.

### 6) Verify the deployment

First complete [deployment acceptance](../deploy/README.md): protocol/build
identity, stable service PIDs/restart counts, public health, every expected
Wrapper, recent error logs, and shared Codex control for every account. Optional
App attachment is reported separately. Then verify the interaction from a phone:

Open the matching `https://your-domain.com/` or `http://your-public-ip/` on
your phone (any network) → log in with `LOGIN_PASSWORD` → send a message. You
should get streaming replies, interrupt, and multi-device sync.

### Behind a corporate HTTP proxy?

The Wrapper's Relay connection prefers explicit `HTTPS_PROXY`, then `HTTP_PROXY`
(including lowercase variants). Lowercase variables override their uppercase
counterparts; an empty lowercase value clears the corresponding uppercase setting.
The connection honors `NO_PROXY` / `no_proxy`. Loopback
addresses always connect directly. System proxies and `ALL_PROXY` are not
automatically selected, so system SOCKS settings cannot redirect this control
connection. Add the settings to `/etc/cc-remote/wrapper.env`:

```ini
HTTPS_PROXY=http://your-proxy:port
NO_PROXY=localhost,127.0.0.1,::1,relay.internal.example
```

(If the proxy does TLS MITM, add its root CA to the system trust store.)
