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

"""Unit tests verifying Cloud Build configs, worker pool support, and error propagation (CWE-252)."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CLOUDBUILD_YAML_PATH = Path(__file__).resolve().parents[3] / "cloudbuild.yaml"
FOLDRUN_ROOT = CLOUDBUILD_YAML_PATH.parent


def _first_effective_line(script: str) -> str:
    """Return the first non-empty, non-comment line in a bash script."""
    for line in script.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def test_cloudbuild_yaml_is_valid():
    """Verify cloudbuild.yaml parses cleanly and contains build steps."""
    assert CLOUDBUILD_YAML_PATH.exists(), f"Missing {CLOUDBUILD_YAML_PATH}"
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    assert "steps" in config
    assert len(config["steps"]) > 0


def test_cloudbuild_inline_bash_steps_enable_strict_error_propagation():
    """Verify every inline bash step in cloudbuild.yaml starts with `set -euo pipefail`."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    missing_strict_mode = []

    for step in config.get("steps", []):
        step_id = step.get("id", "<unnamed>")
        entrypoint = step.get("entrypoint", "")
        args = step.get("args", [])
        if (
            entrypoint in ("bash", "/bin/bash", "sh", "/bin/sh")
            and len(args) >= 2
            and args[0] == "-c"
        ):
            script = args[1]
            first_line = _first_effective_line(script)
            if first_line != "set -euo pipefail":
                missing_strict_mode.append((step_id, first_line))

    assert not missing_strict_mode, (
        "The following Cloud Build inline bash steps do not begin with "
        f"`set -euo pipefail` (CWE-252): {missing_strict_mode}"
    )


def test_cloudbuild_files_do_not_use_deprecated_builder_images():
    """Verify FoldRun cloudbuild.yaml files do not use deprecated builder images."""
    foldrun_root = CLOUDBUILD_YAML_PATH.parent
    cloudbuild_paths = [
        foldrun_root / "cloudbuild.yaml",
        foldrun_root / "src" / "foldrun-analysis-job" / "cloudbuild.yaml",
        foldrun_root / "src" / "foldrun-viewer" / "cloudbuild.yaml",
    ]
    deprecated_prefixes = (
        "gcr.io/cloud-builders/docker",
        "gcr.io/cloud-builders/gcloud",
        "gcr.io/google.com/cloudsdktool/cloud-sdk",
    )

    for path in cloudbuild_paths:
        assert path.exists(), f"Missing {path}"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        for step in config.get("steps", []):
            name = step.get("name", "")
            assert not name.startswith(deprecated_prefixes), (
                f"{path} uses deprecated builder image '{name}'"
            )
            assert name not in ("docker", "docker:latest"), (
                f"{path} should use a tagged CLI docker image (e.g. 'docker:29-cli'), got '{name}'"
            )
            assert "python3.12" not in name, (
                f"{path} still references Python 3.12 builder image '{name}'"
            )


def test_cloudbuild_agent_steps_use_python_313_uv_image():
    """Verify deploy-agent-runtime and register-agent use uv Python 3.13 image."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    steps_by_id = {step.get("id"): step for step in config.get("steps", [])}

    for step_id in ("deploy-agent-runtime", "register-agent"):
        assert step_id in steps_by_id, f"Missing expected Cloud Build step '{step_id}'"
        assert steps_by_id[step_id]["name"] == "ghcr.io/astral-sh/uv:python3.13-bookworm-slim"


def test_cloudbuild_omits_private_pool_incompatible_options():
    """Verify root and standalone Cloud Build configs allow private worker pools unchanged.

    Cloud Build v1 rejects machineType and diskSizeGb on private worker pools, so those
    options are supplied via gcloud CLI flags in deploy-all.sh / deploy.sh for default
    pools rather than hardcoded in YAML.
    """
    disallowed_keys = ("machineType", "diskSizeGb", "pool", "workerPool")
    for rel in (
        "cloudbuild.yaml",
        "src/foldrun-viewer/cloudbuild.yaml",
        "src/foldrun-analysis-job/cloudbuild.yaml",
    ):
        cfg = yaml.safe_load((FOLDRUN_ROOT / rel).read_text(encoding="utf-8"))
        opts = cfg.get("options", {})
        assert opts.get("logging") == "CLOUD_LOGGING_ONLY", f"{rel} missing CLOUD_LOGGING_ONLY"
        for key in disallowed_keys:
            assert key not in opts, (
                f"{rel} sets options.{key}; omit it from YAML so private worker pool builds succeed"
            )

    for rel in ("src/foldrun-viewer/cloudbuild.yaml", "src/foldrun-analysis-job/cloudbuild.yaml"):
        sub_cfg = yaml.safe_load((FOLDRUN_ROOT / rel).read_text(encoding="utf-8"))
        step = sub_cfg["steps"][0]
        assert "DOCKER_BUILDKIT=1" in (step.get("env") or [])
        script = step["args"][1]
        assert _first_effective_line(script) == "set -euo pipefail"
        assert "docker pull" in script
        assert "BUILDKIT_INLINE_CACHE=1" in script
        assert "--cache-from" in script


def test_cloudbuild_all_docker_steps_enable_buildkit_and_inline_cache():
    """Verify every Docker build-push step in root cloudbuild.yaml uses BuildKit + registry cache."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    docker_steps = [
        step for step in config.get("steps", []) if (step.get("id") or "").startswith("build-push-")
    ]
    expected_ids = {
        "build-push-viewer",
        "build-push-analysis",
        "build-push-af2-components",
        "build-push-of3-components",
        "build-push-boltz2-components",
        "build-push-esmfold2-components",
    }
    assert {step["id"] for step in docker_steps} == expected_ids

    for step in docker_steps:
        step_id = step["id"]
        env_list = step.get("env") or []
        script = step["args"][1]
        assert "DOCKER_BUILDKIT=1" in env_list, f"{step_id} missing DOCKER_BUILDKIT=1"
        assert "docker pull " in script and "|| true" in script, (
            f"{step_id} missing cache warm pull"
        )
        assert "BUILDKIT_INLINE_CACHE=1" in script, f"{step_id} missing BUILDKIT_INLINE_CACHE=1"
        assert "--cache-from " in script, f"{step_id} missing --cache-from"


def test_cloud_run_dockerfiles_use_copy_chown_without_recursive_chown():
    """Verify Cloud Run Dockerfiles avoid post-COPY `chown -R` layer duplication of /app/.venv."""
    foldrun_root = CLOUDBUILD_YAML_PATH.parent
    for rel in ("src/foldrun-viewer/Dockerfile", "src/foldrun-analysis-job/Dockerfile"):
        raw = (foldrun_root / rel).read_text(encoding="utf-8")
        effective = "\n".join(
            line for line in raw.splitlines() if not line.lstrip().startswith("#")
        )
        assert "COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv" in effective, (
            f"{rel} should set ownership during COPY --from=builder"
        )
        assert "chown -R" not in effective, f"{rel} should not duplicate layers via chown -R"


def _setup_mock_bin(
    tmp_path: Path, default_project: str = "test-project"
) -> tuple[Path, Path, Path]:
    """Create a mock gcloud binary that records `builds submit` and `run` arguments."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args_log = tmp_path / "gcloud_builds_submit_args.log"
    run_log = tmp_path / "gcloud_run_args.log"

    mock_gcloud = bin_dir / "gcloud"
    mock_gcloud.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "config" && "$2" == "get-value" && "$3" == "project" ]]; then\n'
        f'  printf "%s\\n" "{default_project}"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "config" && "$2" == "get-value" && "$3" == "account" ]]; then\n'
        '  echo "dev@example.com"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "auth" && "$2" == "list" ]]; then\n'
        '  echo "dev@example.com"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "auth" && "$2" == "print-access-token" ]]; then\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "run" && "$2" == "services" && "$3" == "describe" ]]; then\n'
        f'  printf "%s\\n" "$*" >> "{run_log}"\n'
        '  echo "https://foldrun-viewer.example.com"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "run" ]]; then\n'
        f'  printf "%s\\n" "$*" >> "{run_log}"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "builds" && "$2" == "submit" ]]; then\n'
        "  shift 2\n"
        f'  printf "%s\\n" "$@" > "{args_log}"\n'
        "  exit 0\n"
        "fi\n"
        'echo "Unexpected gcloud invocation: $*" >&2\n'
        "exit 99\n",
        encoding="utf-8",
    )
    mock_gcloud.chmod(0o755)
    return bin_dir, args_log, run_log


def _run_deploy_all(
    tmp_path: Path,
    cli_args: list[str],
    extra_env: dict[str, str] | None = None,
    dotenv_content: str | None = None,
    default_project: str = "test-project",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run an isolated copy of deploy-all.sh against a mock gcloud CLI."""
    bin_dir, args_log, _ = _setup_mock_bin(tmp_path, default_project=default_project)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    script_copy = app_dir / "deploy-all.sh"
    shutil.copy2(FOLDRUN_ROOT / "deploy-all.sh", script_copy)
    if dotenv_content is not None:
        (app_dir / ".env").write_text(dotenv_content, encoding="utf-8")

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "FOLDRUN_VIEWER_URL": "https://foldrun-viewer.example.com",
        "AGENT_RUNTIME_ID": "projects/123/locations/us-central1/reasoningEngines/456",
    }
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", str(script_copy), *cli_args],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    recorded = args_log.read_text(encoding="utf-8").splitlines() if args_log.exists() else []
    return result, recorded


def _flag_value(args: list[str], flag: str) -> str | None:
    """Extract value for `--flag value` or `--flag=value` from an argv list."""
    prefix = f"{flag}="
    for idx, token in enumerate(args):
        if token.startswith(prefix):
            return token[len(prefix) :]
        if token == flag and idx + 1 < len(args):
            return args[idx + 1]
    return None


def test_deploy_all_default_pool_passes_region_machine_type_and_disk_size(tmp_path: Path):
    """Default pool build passes explicit `=`-form project/region, E2_HIGHCPU_8, and 200GB disk."""
    result, args = _run_deploy_all(
        tmp_path, ["test-project", "us-central1", "--steps", "build", "--build-target", "agent"]
    )
    assert result.returncode == 0, result.stderr
    assert "--project=test-project" in args
    assert "--region=us-central1" in args
    assert _flag_value(args, "--machine-type") == "e2-highcpu-8"
    assert _flag_value(args, "--disk-size") == "200GB"
    assert _flag_value(args, "--worker-pool") is None


def test_deploy_all_default_pool_honors_env_overrides(tmp_path: Path):
    """Default pool build honors CLOUDBUILD_MACHINE_TYPE, DISK_SIZE (bare int), and REGION."""
    result, args = _run_deploy_all(
        tmp_path,
        ["test-project", "us-central1", "--steps", "build"],
        extra_env={
            "CLOUDBUILD_MACHINE_TYPE": "e2-highcpu-32",
            "CLOUDBUILD_DISK_SIZE": "300",
            "CLOUDBUILD_REGION": "global",
        },
    )
    assert result.returncode == 0, result.stderr
    assert _flag_value(args, "--region") == "global"
    assert _flag_value(args, "--machine-type") == "e2-highcpu-32"
    assert _flag_value(args, "--disk-size") == "300GB"
    assert _flag_value(args, "--worker-pool") is None


def test_deploy_all_worker_pool_flag_derives_region_and_omits_sizing(tmp_path: Path):
    """Cross-project/cross-region --worker-pool derives --region and omits machine/disk flags."""
    pool = "projects/shared-pool-proj/locations/europe-west4/workerPools/prod-pool"
    result, args = _run_deploy_all(
        tmp_path,
        ["test-project", "us-central1", "--steps", "build", "--worker-pool", pool],
    )
    assert result.returncode == 0, result.stderr
    assert _flag_value(args, "--region") == "europe-west4"
    assert _flag_value(args, "--worker-pool") == pool
    assert _flag_value(args, "--machine-type") is None
    assert _flag_value(args, "--disk-size") is None


def test_deploy_all_worker_pool_env_omits_sizing_and_prints_note(tmp_path: Path):
    """CLOUDBUILD_WORKER_POOL env suppresses explicit machine/disk overrides with a NOTE."""
    pool = "projects/test-project/locations/us-east1/workerPools/my-pool"
    result, args = _run_deploy_all(
        tmp_path,
        ["test-project", "us-east1", "--steps", "build"],
        extra_env={
            "CLOUDBUILD_WORKER_POOL": pool,
            "CLOUDBUILD_MACHINE_TYPE": "e2-highcpu-32",
            "CLOUDBUILD_DISK_SIZE": "400GB",
        },
    )
    assert result.returncode == 0, result.stderr
    assert _flag_value(args, "--region") == "us-east1"
    assert _flag_value(args, "--worker-pool") == pool
    assert _flag_value(args, "--machine-type") is None
    assert _flag_value(args, "--disk-size") is None
    assert "NOTE: CLOUDBUILD_MACHINE_TYPE and CLOUDBUILD_DISK_SIZE are omitted" in result.stdout


def test_deploy_all_worker_pool_short_id_expands_with_region(tmp_path: Path):
    """Short pool ID expands to full projects/{project}/locations/{region}/workerPools/{id}."""
    result, args = _run_deploy_all(
        tmp_path,
        ["test-project", "us-west1", "--steps", "build", "--worker-pool", "my-private-pool"],
    )
    assert result.returncode == 0, result.stderr
    expected = "projects/test-project/locations/us-west1/workerPools/my-private-pool"
    assert _flag_value(args, "--region") == "us-west1"
    assert _flag_value(args, "--worker-pool") == expected
    assert _flag_value(args, "--machine-type") is None
    assert _flag_value(args, "--disk-size") is None


def test_deploy_all_worker_pool_equals_syntax(tmp_path: Path):
    """`--worker-pool=VALUE` form works for both full resource paths and short pool IDs."""
    pool = "projects/shared-pool-proj/locations/europe-west4/workerPools/prod-pool"
    full_dir = tmp_path / "full"
    full_dir.mkdir()
    result, args = _run_deploy_all(
        full_dir,
        ["test-project", "us-central1", "--steps", "build", f"--worker-pool={pool}"],
    )
    assert result.returncode == 0, result.stderr
    assert "--region=europe-west4" in args
    assert f"--worker-pool={pool}" in args
    assert _flag_value(args, "--machine-type") is None
    assert _flag_value(args, "--disk-size") is None

    short_dir = tmp_path / "short"
    short_dir.mkdir()
    res_short, short_args = _run_deploy_all(
        short_dir,
        ["test-project", "us-central1", "--steps", "build", "--worker-pool=my-pool"],
        extra_env={"CLOUDBUILD_REGION": "europe-west1"},
    )
    assert res_short.returncode == 0, res_short.stderr
    assert "--region=europe-west1" in short_args
    assert (
        "--worker-pool=projects/test-project/locations/europe-west1/workerPools/my-pool"
        in short_args
    )
    assert _flag_value(short_args, "--machine-type") is None
    assert _flag_value(short_args, "--disk-size") is None


def test_deploy_all_worker_pool_flag_precedence_over_env_and_dotenv(tmp_path: Path):
    """CLI --worker-pool takes precedence over CLOUDBUILD_WORKER_POOL env and .env."""
    cli_pool = "projects/cli-proj/locations/us-central1/workerPools/cli-pool"
    result, args = _run_deploy_all(
        tmp_path,
        ["test-project", "us-central1", "--steps", "build", "--worker-pool", cli_pool],
        extra_env={"CLOUDBUILD_WORKER_POOL": "env-pool"},
        dotenv_content="CLOUDBUILD_WORKER_POOL=dotenv-pool\n",
    )
    assert result.returncode == 0, result.stderr
    assert _flag_value(args, "--worker-pool") == cli_pool


@pytest.mark.parametrize(
    ("cli_args", "extra_env"),
    [
        (["test-project", "us-central1", "--steps", "build", "--worker-pool"], None),
        (["test-project", "us-central1", "--steps", "build", "--worker-pool="], None),
        (["test-project", "us-central1", "--steps", "build", "--worker-pool=--steps"], None),
        (["test-project", "us-central1", "--steps", "build", "--worker_pool", "my-pool"], None),
        (["test-project", "us-central1", "--steps", "build", "--workerpool=my-pool"], None),
        (["test-project", "us-central1", "--steps", "build", "-w", "my-pool"], None),
        (["test-project", "us-central1", "--steps=build"], None),
        (
            ["test-project", "us-central1", "--worker-pool", "--steps", "build"],
            None,
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--worker-pool", "projects/bad"],
            None,
        ),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--worker-pool",
                "projects/../locations/us-central1/workerPools/pool-a",
            ],
            None,
        ),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--worker-pool",
                "projects/-bad/locations/us-central1/workerPools/pool-a",
            ],
            None,
        ),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--worker-pool",
                "projects/p/locations/us-/workerPools/pool-a",
            ],
            None,
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--worker-pool", "Bad_Pool"],
            None,
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--worker-pool", "pööl"],
            {"LC_ALL": "en_US.utf8"},
        ),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--worker-pool",
                "projects/p/locations/us-central1/workerPools/café",
            ],
            {"LC_ALL": "en_US.utf8"},
        ),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--worker-pool",
                "projects/p/locations/global/workerPools/pool-a",
            ],
            None,
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--worker-pool", "pool-a"],
            {"CLOUDBUILD_REGION": "global"},
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--worker-pool", "pool-a"],
            {"CLOUDBUILD_REGION": "GLOBAL"},
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--worker-pool", "pool-a"],
            {"CLOUDBUILD_REGION": "Global"},
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--worker-pool", "pool-a"],
            {"CLOUDBUILD_REGION": "bad/reg"},
        ),
        (
            ["test-project", "us-central1", "--steps", "build"],
            {"CLOUDBUILD_REGION": "--no-source"},
        ),
        (
            ["test-project", "us-central1", "--steps", "build"],
            {"CLOUDBUILD_REGION": "GLOBAL"},
        ),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--worker-pool",
                "projects/p/locations/europe-west4/workerPools/pool-a",
            ],
            {"CLOUDBUILD_REGION": "us-central1"},
        ),
    ],
)
def test_deploy_all_worker_pool_validation_fails_fast(
    tmp_path: Path, cli_args: list[str], extra_env: dict[str, str] | None
):
    """Invalid worker pool strings, global location, or region mismatch fail before submit."""
    result, args = _run_deploy_all(tmp_path, cli_args, extra_env=extra_env)
    assert result.returncode != 0
    assert args == [], f"gcloud builds submit should not have run, got {args}"


@pytest.mark.parametrize(
    "cli_args",
    [
        ["--steps", "build"],
        [
            "--steps",
            "build",
            "--worker-pool=projects/p/locations/us-central1/workerPools/pool-a",
        ],
    ],
)
def test_deploy_all_empty_project_id_fails_fast(tmp_path: Path, cli_args: list[str]):
    """Unset PROJECT_ID fails unconditionally on both default and private worker pool runs."""
    result, args = _run_deploy_all(tmp_path, cli_args, default_project="")
    assert result.returncode != 0
    assert "PROJECT_ID not set" in result.stderr
    assert args == []


def test_standalone_deploy_scripts_avoid_bash4_case_modification():
    """Standalone viewer and analysis deploy.sh avoid Bash 4+ `${var,,}` for macOS Bash 3.2."""
    for rel in ("src/foldrun-viewer/deploy.sh", "src/foldrun-analysis-job/deploy.sh"):
        text = (FOLDRUN_ROOT / rel).read_text(encoding="utf-8")
        assert ",,}" not in text, f"{rel} uses Bash 4+ lowercase parameter expansion"
        assert "^^}" not in text, f"{rel} uses Bash 4+ uppercase parameter expansion"


@pytest.mark.parametrize(
    "rel_script",
    [
        "src/foldrun-viewer/deploy.sh",
        "src/foldrun-analysis-job/deploy.sh",
    ],
)
def test_standalone_deploy_scripts_default_and_private_pool(tmp_path: Path, rel_script: str):
    """Standalone viewer and analysis deploy.sh support default and private worker pools."""
    # Default pool run
    default_dir = tmp_path / "default"
    default_dir.mkdir()
    bin_dir, args_log, run_log = _setup_mock_bin(default_dir)
    app_dir = default_dir / "app"
    script_copy = app_dir / rel_script
    script_copy.parent.mkdir(parents=True)
    shutil.copy2(FOLDRUN_ROOT / rel_script, script_copy)

    base_env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(default_dir),
        "PROJECT_ID": "test-project",
        "REGION": "us-central1",
    }
    res_default = subprocess.run(
        ["bash", str(script_copy)],
        cwd=script_copy.parent,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_default.returncode == 0, res_default.stderr
    default_args = args_log.read_text(encoding="utf-8").splitlines()
    assert "--project=test-project" in default_args
    assert "--region=us-central1" in default_args
    assert _flag_value(default_args, "--machine-type") == "e2-highcpu-8"
    assert _flag_value(default_args, "--worker-pool") is None

    run_calls = run_log.read_text(encoding="utf-8").splitlines()
    assert run_calls, "Expected at least one `gcloud run` command"
    for call in run_calls:
        assert "--project=test-project" in call or "--project test-project" in call, (
            f"{rel_script} invoked `gcloud {call}` without explicit project flag"
        )

    # Private worker pool (cross-region) run
    pool_dir = tmp_path / "pool"
    pool_dir.mkdir()
    pool_bin, pool_log, _ = _setup_mock_bin(pool_dir)
    pool_script = pool_dir / "app" / rel_script
    pool_script.parent.mkdir(parents=True)
    shutil.copy2(FOLDRUN_ROOT / rel_script, pool_script)

    pool = "projects/pool-proj/locations/europe-west4/workerPools/shared-pool"
    res_pool = subprocess.run(
        ["bash", str(pool_script)],
        cwd=pool_script.parent,
        env={
            "PATH": f"{pool_bin}:/usr/bin:/bin",
            "HOME": str(pool_dir),
            "PROJECT_ID": "test-project",
            "REGION": "us-central1",
            "CLOUDBUILD_WORKER_POOL": pool,
            "CLOUDBUILD_MACHINE_TYPE": "e2-highcpu-32",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_pool.returncode == 0, res_pool.stderr
    pool_args = pool_log.read_text(encoding="utf-8").splitlines()
    assert "--project=test-project" in pool_args
    assert "--region=europe-west4" in pool_args
    assert _flag_value(pool_args, "--worker-pool") == pool
    assert _flag_value(pool_args, "--machine-type") is None
    assert "NOTE: CLOUDBUILD_MACHINE_TYPE is omitted" in res_pool.stdout

    # Short pool ID run
    short_dir = tmp_path / "short"
    short_dir.mkdir()
    short_bin, short_log, _ = _setup_mock_bin(short_dir)
    short_script = short_dir / "app" / rel_script
    short_script.parent.mkdir(parents=True)
    shutil.copy2(FOLDRUN_ROOT / rel_script, short_script)

    res_short = subprocess.run(
        ["bash", str(short_script)],
        cwd=short_script.parent,
        env={
            "PATH": f"{short_bin}:/usr/bin:/bin",
            "HOME": str(short_dir),
            "PROJECT_ID": "test-project",
            "REGION": "us-east4",
            "CLOUDBUILD_WORKER_POOL": "local-pool",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_short.returncode == 0, res_short.stderr
    short_args = short_log.read_text(encoding="utf-8").splitlines()
    assert "--region=us-east4" in short_args
    assert (
        _flag_value(short_args, "--worker-pool")
        == "projects/test-project/locations/us-east4/workerPools/local-pool"
    )
    assert _flag_value(short_args, "--machine-type") is None

    # Region mismatch, invalid region, non-ASCII pool ID, and empty PROJECT_ID fail fast
    for case_name, extra_env, default_proj in [
        (
            "mismatch",
            {"CLOUDBUILD_WORKER_POOL": pool, "CLOUDBUILD_REGION": "us-central1"},
            "test-project",
        ),
        (
            "global_upper",
            {"CLOUDBUILD_WORKER_POOL": "local-pool", "CLOUDBUILD_REGION": "GLOBAL"},
            "test-project",
        ),
        ("bad_region", {"CLOUDBUILD_REGION": "bad/reg"}, "test-project"),
        ("non_ascii", {"CLOUDBUILD_WORKER_POOL": "pööl", "LC_ALL": "en_US.utf8"}, "test-project"),
        ("empty_project_default", {"PROJECT_ID": ""}, ""),
        ("empty_project_full_pool", {"PROJECT_ID": "", "CLOUDBUILD_WORKER_POOL": pool}, ""),
    ]:
        bad_dir = tmp_path / f"bad_{case_name}"
        bad_dir.mkdir()
        bad_bin, bad_log, _ = _setup_mock_bin(bad_dir, default_project=default_proj)
        bad_script = bad_dir / "app" / rel_script
        bad_script.parent.mkdir(parents=True)
        shutil.copy2(FOLDRUN_ROOT / rel_script, bad_script)

        case_env = {
            "PATH": f"{bad_bin}:/usr/bin:/bin",
            "HOME": str(bad_dir),
            "PROJECT_ID": "test-project",
            "REGION": "us-central1",
        }
        case_env.update(extra_env)
        res_bad = subprocess.run(
            ["bash", str(bad_script)],
            cwd=bad_script.parent,
            env=case_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_bad.returncode != 0, f"{rel_script} unexpectedly succeeded for {case_name}"
        assert not bad_log.exists(), f"{rel_script} called builds submit for {case_name}"
