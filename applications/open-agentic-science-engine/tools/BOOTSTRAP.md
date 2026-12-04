# Bootstrapping an OASE Tools Environment

Authoritative guide for provisioning the `oase` CLI environment (`tools/`) in a container or local workstation. Inside a Scion Hub deployment, the [`bootstrapper`](../templates/bootstrapper/agents.md) agent executes this procedure automatically.

Use the [Fast path](#fast-path) if your container already has the required OS packages; read the sections below if preflight reports missing prerequisites or if provisioning fails.

---

## Fast path

From `applications/open-agentic-science-engine/tools`:

```bash
./bootstrap-preflight.sh        # checks prerequisites (auto-installs on Debian with sudo)
./install.sh                    # ~10-20 min, mostly pip and the fpocket static build
source /scion-volumes/tools/env.sh
oase doctor; echo "doctor exit=$?"
```

Check each exit code:

| Command | `0` | Non-zero |
|---|---|---|
| `bootstrap-preflight.sh` | Ready (auto-remediated if needed) | `1` = missing prerequisites that could not be auto-installed, `2` = could not check |
| `install.sh` | Complete | `1` = fatal error (invalid args, missing venv, or core CLI deps failed), `3` = science stack failed, `4` = a declared binary is missing |
| `oase doctor` | Usable (`PROCEED`) | Broken prerequisite or drift (`STOP`); read the output for the named remedy |

> **Important:** `install.sh` exiting `3` or `4` still leaves a partially working `oase` CLI. Do not treat provisioning as complete on a non-zero exit code.

---

## What provisioning builds

Provisioning creates a single shared environment directory (default `/scion-volumes/tools/`):

```text
/scion-volumes/tools/
├── .venv/               Python venv: the CLI, Hypex deps, and science stack
├── bin/                 External binaries (vina, fpocket) and source-built Hypex tools
├── env.sh               Generated activation script — do not edit manually
└── env-manifest.txt     Manifest hashed into ENV_VERSION
```

In Scion deployments, multiple agents share one environment on a shared volume rather than building separate copies. `ENV_VERSION` is the SHA-256 of `env-manifest.txt` (interpreter, installed Python packages, and hashed binaries in `bin/`) and is stamped into every artifact's provenance sidecar so results remain directly comparable.

Because modifying the shared venv changes `ENV_VERSION` for every agent, **specialists never install packages** — provisioning and updates are handled exclusively during bootstrap or controlled environment updates.

---

## Container prerequisites

`bootstrap-preflight.sh` checks every requirement below and prints the exact `apt-get` command for anything missing. Package names reflect Debian 12 (bookworm):

| Need | Debian package | Why | Without it |
|---|---|---|---|
| `python3` ≥ 3.10 | `python3` | CLI uses PEP 604 runtime annotations | Nothing runs |
| Working `python3 -m venv` | `python3-venv` | Virtual environment creation | `install.sh` fails immediately |
| `Python.h` | `python3-dev` | Required to compile C extensions (e.g. `prody`) | Science stack fails; exit `3` |
| `curl` | `curl` | Downloading Vina release and fpocket source tarball | No binaries |
| CA certificates | `ca-certificates` | HTTPS downloads | TLS errors on every download |
| `tar`, `sha256sum`, `install` | `tar`, `coreutils` | Unpack, checksum-verify, and install binaries | fpocket cannot be built or verified |
| `gcc`, `g++`, `make` | `build-essential` | Compiling `fpocket` from source | No fpocket; exit `4` |
| `libc.a` | `libc6-dev` | Static linking (`-static`) of `fpocket` | Build succeeds, install refuses |
| `libstdc++.a` | `libstdc++-N-dev` | Vendored molfile C++ plugin static link | Static link fails |
| `ldd` | `libc-bin` | Verifying `fpocket` is statically linked | Cannot verify; install refuses |
| `git` | `git` | Recording commit provenance in `oase env stamp` | Artifacts record unpinned provenance |
| Go 1.26.1+ | Deployment image / Go install | Building vendored `hypex` and `elo` Go CLIs | Hypex unavailable; exit `4` |
| `node` ≥ 18, `npm` | Deployment image / `nodejs` + `npm` | Installing KaTeX (`katex@0.16.21`) for site math rendering | Preflight exits `1` (not auto-remediated); site math rendering unavailable |
| `obabel` *(optional)* | `openbabel` | Format conversion for chemistry skills | Warning only; exit stays `0` |

On a minimal Debian container:

```bash
sudo apt-get update && sudo apt-get install -y \
    python3 python3-venv python3-dev \
    build-essential libc6-dev libstdc++-12-dev libc-bin \
    curl ca-certificates tar coreutils git
```

*(The `libstdc++-<N>-dev` suffix tracks the installed `gcc` major version; run `./bootstrap-preflight.sh --no-remediate` to print the exact package name for your base image. Also ensure Go 1.26.1+ and Node.js ≥ 18 with `npm` are present in the image, as `bootstrap-preflight.sh` checks them but does not auto-install them.)*

### Easy-to-miss dependencies

- **`libc6-dev` and `libstdc++-<N>-dev`:** `install.sh` links `fpocket` statically (`-static`) so the binary works across all specialist containers regardless of container shared libraries, and refuses to install a dynamically linked binary.
- **`ca-certificates`:** Minimal container images often include `curl` without root CA certificates, causing TLS errors that look like network failures.
- **`git`:** Required so `oase env stamp` records a reproducible commit SHA verified by `oase doctor`.

### Fail-stop behavior

`bootstrap-preflight.sh` distinguishes remediable vs. blocked conditions:

1. **Missing Debian packages with root or passwordless `sudo`:** auto-remediates via `apt-get install` (`--remediate`, on by default) and re-checks with `--no-remediate`.
2. **Missing packages without `sudo`/root:** prints the exact package list and exits `1` (blocked — do not work around by skipping the science stack or dynamically linking `fpocket`).
3. **Re-check still fails (e.g., non-`x86_64` architecture, unreachable network, insufficient disk):** exits `1` and names the remaining failure.

To run detection only without auto-installing packages:

```bash
./bootstrap-preflight.sh --no-remediate
```

---

## Running `install.sh`

To provision into a shared volume (default):

```bash
cd tools
OASE_VENV=/scion-volumes/tools/.venv \
OASE_BIN=/scion-volumes/tools/bin \
OASE_TOOLS_HOME=/scion-volumes/tools \
  ./install.sh
```

Inside a Scion container with `/scion-volumes/tools` mounted, you can omit all three variables (they default to `/scion-volumes/tools`, `${OASE_TOOLS_HOME}/.venv`, and `${OASE_TOOLS_HOME}/bin`; run `./install.sh --help` to inspect defaults). On a local workstation checkout without `/scion-volumes/tools`, set `OASE_TOOLS_HOME="$PWD"` so the venv, binaries, and `env.sh` land under `tools/`. Expect 10–20 minutes and ~2.5 GB of free disk space.

Useful flags:

| Flag | Purpose |
|---|---|
| `--update` | Reuse an existing venv and refresh Python packages and binaries |
| `--core-only` | Install CLI and Go tools only; skip Hypex Python deps (`prox`) and science stack |
| `--binaries-only` | Rebuild/refresh `bin/` tools and re-stamp without touching Python packages |

Re-running `install.sh` is idempotent and does not change `ENV_VERSION` when packages and binaries are unchanged.

### `fpocket` source build and checks

Because there is no prebuilt upstream binary release, `install.sh` compiles `fpocket` 4.2.2 from a pinned source tarball and enforces four gates before installing:
1. **SHA-256 checksum** matches the pinned tarball digest.
2. **Static link** confirmed via `ldd` (`not a dynamic executable`).
3. **Reference accuracy** validated against upstream's `1UYD` reference input/output (excluding Monte Carlo pocket volume, matching upstream's test suite).
4. **Presence** verified at exit (missing binary exits `4`).

### Vendored Hypex tools

OASE vendors Hypex under `tools/vendor/hypex/`. During a full install, `install.sh` builds `hypex` and `elo` with Go 1.26.1+, copies JSON schemas to `share/hypex/schemas`, installs `prox` and its dependencies from `requirements-hypex.txt` in a separate transaction from the main science stack, and smoke-tests all three commands. See [`docs/hypex-integration.md`](../docs/hypex-integration.md) for details.

---

## Activating the environment

Always source the generated `env.sh` — **not** `.venv/bin/activate`:

```bash
source /scion-volumes/tools/env.sh
```

`env.sh` sets three things that `.venv/bin/activate` does not:
- Prepends `${OASE_BIN}` (`bin/`) to `PATH` so `fpocket`, `vina`, `hypex`, `elo`, and `prox` resolve to the exact hashed binaries recorded in `ENV_VERSION`.
- Exports `OASE_TOOLS_HOME` so the CLI reads this environment's stamp instead of falling back to `unpinned-dev`.
- Sets `PYTHONDONTWRITEBYTECODE=1` to prevent stale `.pyc` conflicts across containers sharing one volume.

Then initialize or select a program directory:

```bash
oase init ~/my-program
export OASE_PROJECT=~/my-program
```

---

## Verifying the installation

```bash
oase doctor; echo "exit=$?"
```

Read the final `PROCEED` / `STOP` verdict and exit code rather than counting warnings — optional capability warnings are expected on a healthy install.

Confirm the environment stamp and external binaries:

```bash
oase env show
fpocket -h 2>&1 | head -1
vina --version
```

Optionally run the repository documentation gates (with the tools environment activated so `check_invocations.py` can import `click`):

```bash
cd /workspace/tools
for g in check_invocations check_artifact_paths check_skill_uris check_threshold_names; do
    python3 "$g.py" >/dev/null 2>&1; echo "$g exit=$?"
done
```

(`0` = clean, `1` = finding reported, `2` = checker could not run, typically because the environment is not activated.)

---

## Updating an existing environment

Changing packages or binaries changes `ENV_VERSION`, partitioning artifacts produced before and after the change. Inspect the impact first:

```bash
oase env plan                   # preview whether ENV_VERSION would change
oase env show                   # display current ENV_VERSION and drift status
oase env diff <before> [after]  # compare two stamped environments
```

---

## When something fails

| Symptom | Likely cause | Remedy |
|---|---|---|
| `install.sh` exits `3` | Science stack failed to build | Install `python3-dev` and `build-essential`, then re-run `install.sh`. |
| `install.sh` exits `4` | A declared binary is missing | Check warnings above the exit (missing toolchain, network, Go version, or static link failure); retry with `--binaries-only`. |
| `fpocket` built, `"refusing to install"` | Linked dynamically | Install `libc6-dev` and `libstdc++-<N>-dev`. |
| `fpocket` `"does not match upstream's reference"` | Reference output mismatch | Do not install; investigate compiler/environment flags. |
| `oase: command not found` after install | Sourced `activate` instead of `env.sh` | Run `source <tools-home>/env.sh`. |
| Artifacts record `unpinned-dev` | `OASE_TOOLS_HOME` unset or environment unstamped | Source `<tools-home>/env.sh` and check `oase env show`. |
| `oase doctor` reports `fpocket` present but unreachable | `bin/` not on `PATH` | Source `<tools-home>/env.sh`. |
| A doc checker exits `2` | Checker could not import dependencies | Source `<tools-home>/env.sh` and re-run. |

---

## Automation notes

In Scion Hub deployments, this procedure is automated by the [`bootstrapper`](../templates/bootstrapper/agents.md) agent template. Two invariants are preserved by that automation:
- **Preflight and install remain separate** so missing container packages fail fast without privilege before a 10–20 minute build starts.
- **Exit codes distinguish `1` vs. `2`** (`"checked and failed"` vs. `"could not run check"`) so unexamined containers are never misreported as healthy or broken.
