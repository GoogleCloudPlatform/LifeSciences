#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Host-side inbound OASE message wakeup relay (`oase-inbound-relay.service`).

Polls `tools.scion_mcp_server.poll_inbound_oase_messages()` for agent-initiated
messages on bound OASE sessions and wakes bound Gemini Agent sessions (or emits
verbatim wakeup records to stdout for external harness subscribers).
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
_REPO_ROOT = os.path.dirname(_SCRIPT_DIR)


def _load_path_bootstrap() -> Any:
    cached = sys.modules.get("tools.mcp_server._path_bootstrap") or sys.modules.get(
        "_oase_path_bootstrap"
    )
    if cached is not None:
        return cached
    for rel in (
        ("tools", "mcp_server", "_path_bootstrap.py"),
        ("mcp_server", "_path_bootstrap.py"),
    ):
        cand = os.path.join(_SCRIPT_DIR, *rel)
        if os.path.isfile(cand):
            spec = importlib.util.spec_from_file_location("_oase_path_bootstrap", cand)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return sys.modules.setdefault("_oase_path_bootstrap", mod)
    return importlib.import_module("tools.mcp_server._path_bootstrap")


_PATH_BOOTSTRAP = _load_path_bootstrap()
_is_safe_env_scicore_dir = _PATH_BOOTSTRAP.is_safe_env_scicore_dir
_sys_path_insert_index_before_site = _PATH_BOOTSTRAP.sys_path_insert_index_before_site


def _bootstrap_bridge_sys_path() -> None:
    _PATH_BOOTSTRAP.bootstrap_bridge_sys_path(_SCRIPT_DIR, _REPO_ROOT)


_bootstrap_bridge_sys_path()

from scicore.timeouts import get as _get_timeout  # noqa: E402
from tools import scion_mcp_server  # noqa: E402

UNIT_NAME = "oase-inbound-relay.service"
MANAGED_MARKER = "# Managed by oase_inbound_relay.py"
DEFAULT_POLL_SECONDS = 15.0
RESTART_SEC = 10
HARDENING_DIRECTIVES = (
    "NoNewPrivileges=yes",
    "PrivateTmp=yes",
    "ProtectSystem=strict",
    "ReadWritePaths=%h %t",
)

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=_get_timeout("local_service_s"),
        check=False,
    )


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "").strip() or os.path.expanduser(
        "~/.config"
    )
    return Path(base) / "systemd" / "user"


def unit_path() -> Path:
    return unit_dir() / UNIT_NAME


def _safe_systemd_token(label: str, value: str) -> str:
    if not value or any(c.isspace() for c in value) or "%" in value or '"' in value:
        raise ValueError(
            f"UNIT_PATH_UNSAFE: {label}={value!r} contains whitespace, '%' or quotes; "
            "move the checkout/interpreter to a path without spaces."
        )
    return value


def _unit_status_for(name: str, runner: Runner = _default_runner) -> dict[str, str]:
    try:
        res = runner(
            [
                "systemctl",
                "--user",
                "show",
                name,
                "-p",
                "LoadState,UnitFileState,ActiveState,SubState,MainPID,FragmentPath",
            ]
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"systemctl_exit": "127", "error": str(exc)}
    out: dict[str, str] = {"systemctl_exit": str(res.returncode)}
    if res.returncode != 0:
        out["error"] = (res.stderr or res.stdout or "").strip()[-300:]
        return out
    for line in (res.stdout or "").splitlines():
        k, _, v = line.partition("=")
        if k:
            out[k.strip()] = v.strip()
    return out


def render_unit(
    python: Path,
    root_dir: Path,
    *,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
) -> str:
    root = Path(root_dir).resolve()
    script = root / "tools" / "oase_inbound_relay.py"
    return "\n".join(
        [
            MANAGED_MARKER + " -- do not edit; rerun install_oase.py.",
            "[Unit]",
            "Description=OASE (Open Agentic Science Engine) inbound verbatim wakeup relay "
            "(polls Scion Hub for agent messages on bound OASE sessions)",
            "",
            "[Service]",
            "Type=simple",
            f"Environment=PYTHONPATH={_safe_systemd_token('pythonpath', str(root))}",
            "Environment=PYTHONUNBUFFERED=1",
            f"ExecStart={_safe_systemd_token('python', str(python))} "
            f"{_safe_systemd_token('relay_script', str(script))} run --poll-seconds {float(poll_seconds):g}",
            "Restart=on-failure",
            f"RestartSec={RESTART_SEC}",
            *HARDENING_DIRECTIVES,
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def _preflight(python: Path, root_dir: Path, runner: Runner) -> list[str]:
    script = Path(root_dir).resolve() / "tools" / "oase_inbound_relay.py"
    if not os.access(python, os.X_OK):
        return [f"RELAY_PYTHON_MISSING: {python} is not executable"]
    if not script.is_file():
        return [f"RELAY_SCRIPT_MISSING: {script} does not exist"]
    res = runner([str(python), str(script), "--help"])
    if res.returncode != 0:
        detail = ((res.stderr or "") + (res.stdout or "")).strip()[-300:]
        return [
            f"RELAY_HELP_FAILED: `{python} {script} --help` exited {res.returncode}: {detail}"
        ]
    return []


def check_service(
    python: Path,
    root_dir: Path,
    *,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    runner: Runner | None = None,
    settle_s: float = 0.0,
) -> dict[str, object]:
    run_fn = runner or _default_runner
    errs: list[str] = []
    path = unit_path()
    expected = render_unit(python, root_dir, poll_seconds=poll_seconds)
    fix_cmd = f"python3 {Path(__file__).resolve()} install --root {Path(root_dir).resolve()} --python {python}"
    if not path.exists():
        errs.append(f"RELAY_UNIT_MISSING: {path}. Fix: {fix_cmd}")
    elif path.read_text(encoding="utf-8") != expected:
        errs.append(
            f"RELAY_UNIT_DRIFT: {path} differs from expected unit. Fix: {fix_cmd}"
        )
    errs.extend(_preflight(python, root_dir, run_fn))

    deadline = time.time() + settle_s
    while True:
        st = _unit_status_for(UNIT_NAME, run_fn)
        if st.get("ActiveState") == "active" or time.time() >= deadline:
            break
        time.sleep(0.25)

    if st.get("systemctl_exit") != "0":
        errs.append(f"SYSTEMD_USER_UNAVAILABLE: {st.get('error')}")
    else:
        if st.get("UnitFileState") != "enabled":
            errs.append(
                f"RELAY_UNIT_NOT_ENABLED: {st.get('UnitFileState')}. "
                f"Fix: systemctl --user enable --now {UNIT_NAME}"
            )
        if st.get("ActiveState") != "active":
            errs.append(
                f"RELAY_UNIT_INACTIVE: {st.get('ActiveState')}/{st.get('SubState')}. "
                f"Fix: systemctl --user restart {UNIT_NAME}"
            )
    return {
        "relay_ready": len(errs) == 0,
        "mode": "STANDALONE_RELAY_SERVICE",
        "unit": str(path),
        "errors": errs,
        "systemd_state": st,
    }


def install_service(
    python: Path,
    root_dir: Path,
    *,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    runner: Runner | None = None,
) -> dict[str, object]:
    run_fn = runner or _default_runner
    errs = _preflight(python, root_dir, run_fn)
    if errs:
        return {
            "relay_ready": False,
            "changed": False,
            "unit": str(unit_path()),
            "errors": errs,
        }

    text = render_unit(python, root_dir, poll_seconds=poll_seconds)
    path = unit_path()
    old = path.read_text(encoding="utf-8") if path.exists() else None
    if old is not None and MANAGED_MARKER not in old:
        return {
            "relay_ready": False,
            "changed": False,
            "unit": str(path),
            "errors": [
                f"UNIT_NOT_MANAGED: {path} exists and was not written by oase_inbound_relay.py"
            ],
        }
    changed = old != text
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    steps = [
        ("daemon-reload",),
        ("enable", UNIT_NAME),
        ("restart", UNIT_NAME) if changed else ("start", UNIT_NAME),
    ]
    for step in steps:
        res = run_fn(["systemctl", "--user", *step])
        if res.returncode != 0:
            detail = ((res.stderr or "") + (res.stdout or "")).strip()[-300:]
            return {
                "relay_ready": False,
                "changed": changed,
                "unit": str(path),
                "errors": [
                    f"SYSTEMCTL_FAILED: systemctl --user {' '.join(step)} exited {res.returncode}: {detail}"
                ],
            }
    chk = check_service(
        python, root_dir, poll_seconds=poll_seconds, runner=run_fn, settle_s=2.0
    )
    return {
        "relay_ready": chk["relay_ready"],
        "changed": changed,
        "mode": chk["mode"],
        "unit": str(path),
        "errors": chk["errors"],
        "systemd_state": chk.get("systemd_state"),
    }


def poll_once(*, session_id: str | None = None) -> dict[str, object]:
    events = scion_mcp_server.poll_inbound_oase_messages(session_id=session_id)
    return {"events": events, "relayed_count": len(events)}


def run_loop(
    *,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    max_iterations: int | None = None,
    session_id: str | None = None,
) -> int:
    interval = max(1.0, float(poll_seconds))
    iteration = 0
    while True:
        iteration += 1
        try:
            summary = poll_once(session_id=session_id)
            events = summary.get("events")
            if isinstance(events, list) and events:
                sys.stdout.write(json.dumps(summary) + "\n")
                sys.stdout.flush()
        except Exception as exc:
            sys.stderr.write(f"[oase-inbound-relay] poll error: {exc}\n")
            sys.stderr.flush()
        if max_iterations is not None and iteration >= max_iterations:
            return 0
        time.sleep(interval)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="OASE inbound verbatim wakeup relay daemon and systemd user service manager."
    )
    ap.add_argument("command", choices=("run", "once", "install", "check", "render"))
    ap.add_argument(
        "--root",
        default=str(Path(_REPO_ROOT).resolve()),
        help="Checkout root directory",
    )
    ap.add_argument(
        "--python", default=sys.executable, help="Python interpreter for ExecStart"
    )
    ap.add_argument(
        "--poll-seconds",
        type=float,
        default=float(
            os.environ.get("OASE_RELAY_POLL_SECONDS") or DEFAULT_POLL_SECONDS
        ),
        help="Polling interval in seconds (default: 15)",
    )
    ap.add_argument(
        "--max-iterations", type=int, default=None, help="Optional loop cap for `run`"
    )
    ap.add_argument("--session-id", default=None, help="Optional session_id filter")
    args = ap.parse_args(argv)

    py = Path(args.python)
    root = Path(args.root).resolve()

    if args.command == "render":
        print(render_unit(py, root, poll_seconds=args.poll_seconds))
        return 0
    if args.command == "once":
        out = poll_once(session_id=args.session_id)
        print(json.dumps(out, indent=2))
        return 0
    if args.command == "run":
        return run_loop(
            poll_seconds=args.poll_seconds,
            max_iterations=args.max_iterations,
            session_id=args.session_id,
        )
    if args.command == "install":
        res = install_service(py, root, poll_seconds=args.poll_seconds)
        print(json.dumps(res, indent=2, default=str))
        return 0 if res.get("relay_ready") else 1
    res = check_service(py, root, poll_seconds=args.poll_seconds)
    print(json.dumps(res, indent=2, default=str))
    return 0 if res.get("relay_ready") else 1


if __name__ == "__main__":
    raise SystemExit(main())
