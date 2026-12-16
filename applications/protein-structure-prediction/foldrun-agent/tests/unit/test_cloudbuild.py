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

"""Unit tests verifying Cloud Build configs, portable scripts/ci/, and deploy scripts."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CLOUDBUILD_YAML_PATH = Path(__file__).resolve().parents[3] / "cloudbuild.yaml"
FOLDRUN_ROOT = CLOUDBUILD_YAML_PATH.parent
CI_SCRIPTS_DIR = FOLDRUN_ROOT / "scripts" / "ci"

POSIX_CI_SCRIPTS = (
    "versions.sh",
    "common.sh",
    "build-image.sh",
    "deploy-cloudrun.sh",
)
BASH_CI_SCRIPTS = (
    "deploy-agent.sh",
    "register-agent.sh",
)
ALL_CI_SCRIPTS = POSIX_CI_SCRIPTS + BASH_CI_SCRIPTS


def _first_effective_line(script: str) -> str:
    """Return the first non-empty, non-comment line in a shell script."""
    for line in script.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def _parse_substitutions_flag(value: str) -> dict[str, str]:
    """Parse a `gcloud builds submit --substitutions` value (supporting `^sep^`)."""
    sep = ","
    body = value
    if value.startswith("^") and len(value) >= 3 and value[2] == "^":
        sep = value[1]
        body = value[3:]
    result: dict[str, str] = {}
    for pair in body.split(sep):
        if not pair:
            continue
        key, _, val = pair.partition("=")
        result[key] = val
    return result


# ==============================================================================
# Cloud Build YAML & scripts/ci/ structural checks
# ==============================================================================


def test_cloudbuild_yaml_is_valid_and_standalone_yamls_removed():
    """Verify root cloudbuild.yaml parses cleanly and duplicate standalone YAMLs are gone."""
    assert CLOUDBUILD_YAML_PATH.exists(), f"Missing {CLOUDBUILD_YAML_PATH}"
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    assert len(config.get("steps", [])) == 11

    for removed in (
        "src/foldrun-viewer/cloudbuild.yaml",
        "src/foldrun-analysis-job/cloudbuild.yaml",
    ):
        assert not (FOLDRUN_ROOT / removed).exists(), f"Duplicate {removed} should stay removed"


def test_cloudbuild_steps_delegate_to_ci_scripts_without_inline_bash():
    """Verify every step in cloudbuild.yaml invokes an existing scripts/ci/*.sh file."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    for step in config["steps"]:
        step_id = step.get("id", "<unnamed>")
        entrypoint = step.get("entrypoint", "")
        args = step.get("args", [])
        assert entrypoint in ("sh", "bash"), f"{step_id} unexpected entrypoint '{entrypoint}'"
        assert args and args[0] != "-c", (
            f"{step_id} should invoke scripts/ci/*.sh directly instead of inline '-c' bash"
        )
        script_path = FOLDRUN_ROOT / args[0]
        assert args[0].startswith("scripts/ci/"), f"{step_id} script outside scripts/ci/: {args[0]}"
        assert script_path.is_file(), f"{step_id} references missing script {script_path}"


def test_cloudbuild_substitutions_strict_parity_and_no_boltz_version():
    """Verify every declared substitution is referenced in steps and _BOLTZ_VERSION is gone."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    declared = set((config.get("substitutions") or {}).keys())
    assert "_BOLTZ_VERSION" not in declared

    referenced: set[str] = set()
    for step in config["steps"]:
        for entry in step.get("env") or []:
            referenced.update(re.findall(r"\$\{(_[A-Z0-9_]+)\}", entry))

    assert declared == referenced, (
        f"Substitution mismatch: unused={sorted(declared - referenced)}, "
        f"undeclared={sorted(referenced - declared)}"
    )

    deploy_analysis = next(s for s in config["steps"] if s["id"] == "deploy-analysis")
    assert "MODEL_ENDPOINT_LOCATION=${_MODEL_ENDPOINT_LOCATION}" in deploy_analysis["env"]


def test_cloudbuild_preserves_parallel_dag():
    """Verify parallel image build DAG and downstream deploy/register dependencies."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    steps_by_id = {step["id"]: step for step in config["steps"]}

    build_ids = {
        "build-push-viewer",
        "build-push-analysis",
        "build-push-batch-launcher",
        "build-push-af2-components",
        "build-push-of3-components",
        "build-push-boltz2-components",
        "build-push-esmfold2-components",
    }
    for bid in build_ids:
        assert steps_by_id[bid]["waitFor"] == ["-"], f"{bid} should run in parallel"

    assert steps_by_id["deploy-viewer"]["waitFor"] == ["build-push-viewer"]
    assert steps_by_id["deploy-analysis"]["waitFor"] == ["build-push-analysis"]
    assert set(steps_by_id["deploy-agent-runtime"]["waitFor"]) == {
        "build-push-batch-launcher",
        "build-push-af2-components",
        "build-push-of3-components",
        "build-push-boltz2-components",
        "build-push-esmfold2-components",
    }
    assert steps_by_id["register-agent"]["waitFor"] == ["deploy-agent-runtime"]


def test_cloudbuild_does_not_use_deprecated_builder_images():
    """Verify cloudbuild.yaml uses tagged modern builder images."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    deprecated_prefixes = (
        "gcr.io/cloud-builders/docker",
        "gcr.io/cloud-builders/gcloud",
        "gcr.io/google.com/cloudsdktool/cloud-sdk",
    )

    for step in config["steps"]:
        name = step.get("name", "")
        assert not name.startswith(deprecated_prefixes), f"Deprecated builder image '{name}'"
        assert name not in ("docker", "docker:latest"), (
            f"Expected tagged CLI docker image (e.g. 'docker:29-cli'), got '{name}'"
        )
        assert "python3.12" not in name, f"References Python 3.12 builder image '{name}'"


def test_cloudbuild_agent_steps_use_python_313_uv_image():
    """Verify deploy-agent-runtime and register-agent use uv Python 3.13 image."""
    config = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    steps_by_id = {step["id"]: step for step in config["steps"]}

    for step_id in ("deploy-agent-runtime", "register-agent"):
        assert (
            steps_by_id[step_id]["name"]
            == "ghcr.io/astral-sh/uv:0.13.5-python3.13-trixie-slim@sha256:331fbb158258608b9391e802305a9a2c9e42d689435c1d98706647122a122ab0"
        )


def test_cloudbuild_omits_private_pool_incompatible_options():
    """Verify cloudbuild.yaml sets CLOUD_LOGGING_ONLY and omits worker-pool-disallowed options."""
    cfg = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    opts = cfg.get("options", {})
    assert opts.get("logging") == "CLOUD_LOGGING_ONLY"
    for key in ("machineType", "diskSizeGb", "pool", "workerPool"):
        assert key not in opts, (
            f"cloudbuild.yaml sets options.{key}; omit it so private worker pool builds succeed"
        )


def test_ci_scripts_headers_strict_mode_permissions_and_portability():
    """Verify scripts/ci/*.sh have Apache 2.0 headers, +x mode, strict mode, and pass sh/bash -n."""
    for name in ALL_CI_SCRIPTS:
        path = CI_SCRIPTS_DIR / name
        assert path.is_file(), f"Missing {path}"
        assert os.access(path, os.X_OK), f"{name} should be executable (+x)"
        text = path.read_text(encoding="utf-8")
        assert "Copyright 2026 Google LLC" in text, f"{name} missing copyright header"
        assert "Apache License, Version 2.0" in text, f"{name} missing Apache 2.0 header"
        assert ",,}" not in text and "^^}" not in text, (
            f"{name} uses Bash 4+ case-modification expansion"
        )

    assert (
        _first_effective_line((CI_SCRIPTS_DIR / "build-image.sh").read_text("utf-8")) == "set -eu"
    )
    assert (
        _first_effective_line((CI_SCRIPTS_DIR / "deploy-cloudrun.sh").read_text("utf-8"))
        == "set -eu"
    )
    for name in BASH_CI_SCRIPTS:
        first = _first_effective_line((CI_SCRIPTS_DIR / name).read_text("utf-8"))
        assert first == "set -euo pipefail", f"{name} missing `set -euo pipefail` (CWE-252)"

    for name in POSIX_CI_SCRIPTS:
        path = CI_SCRIPTS_DIR / name
        sh_res = subprocess.run(
            ["sh", "-n", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert sh_res.returncode == 0, f"{path}: {sh_res.stderr}"

    bash_paths = [
        *(CI_SCRIPTS_DIR / n for n in BASH_CI_SCRIPTS),
        FOLDRUN_ROOT / "deploy-all.sh",
        FOLDRUN_ROOT / "check-status.sh",
        FOLDRUN_ROOT / "src/foldrun-viewer/deploy.sh",
        FOLDRUN_ROOT / "src/foldrun-analysis-job/deploy.sh",
    ]
    for path in bash_paths:
        bash_res = subprocess.run(
            ["bash", "-n", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bash_res.returncode == 0, f"{path}: {bash_res.stderr}"


def test_versions_sh_matches_dockerfile_arg_defaults():
    """Verify scripts/ci/versions.sh stays synchronized with Dockerfile ARG defaults."""
    res = subprocess.run(
        [
            "sh",
            "-c",
            f'. "{CI_SCRIPTS_DIR}/versions.sh" && '
            'printf "%s\\n%s\\n%s\\n" "$AF2_VERSION" "$OF3_VERSION" "$AGENTS_CLI_VERSION"',
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    af2_ver, of3_ver, cli_ver = res.stdout.splitlines()
    assert cli_ver

    af2_df = (FOLDRUN_ROOT / "src/alphafold-components/Dockerfile").read_text("utf-8")
    of3_df = (FOLDRUN_ROOT / "src/openfold3-components/Dockerfile").read_text("utf-8")
    assert f'ARG AF2_VERSION="{af2_ver}"' in af2_df
    assert f'ARG OF3_VERSION="{of3_ver}"' in of3_df


def test_cloud_run_dockerfiles_use_copy_chown_without_recursive_chown():
    """Verify Cloud Run Dockerfiles avoid post-COPY `chown -R` layer duplication of /app/.venv."""
    for rel in ("src/foldrun-viewer/Dockerfile", "src/foldrun-analysis-job/Dockerfile"):
        raw = (FOLDRUN_ROOT / rel).read_text(encoding="utf-8")
        effective = "\n".join(
            line for line in raw.splitlines() if not line.lstrip().startswith("#")
        )
        assert "COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv" in effective, (
            f"{rel} should set ownership during COPY --from=builder"
        )
        assert "chown -R" not in effective, f"{rel} should not duplicate layers via chown -R"


def test_deploy_scripts_are_executable_and_bash32_safe():
    """Verify deploy-all.sh and standalone wrappers are executable and avoid Bash 4+ syntax."""
    deploy_all = FOLDRUN_ROOT / "deploy-all.sh"
    assert os.access(deploy_all, os.X_OK), "deploy-all.sh should be executable (+x)"
    deploy_all_text = deploy_all.read_text(encoding="utf-8")
    assert deploy_all_text.startswith("#!/usr/bin/env bash\n")
    assert ",,}" not in deploy_all_text and "^^}" not in deploy_all_text, (
        "deploy-all.sh uses Bash 4+ case-modification expansion"
    )

    for rel in ("src/foldrun-viewer/deploy.sh", "src/foldrun-analysis-job/deploy.sh"):
        path = FOLDRUN_ROOT / rel
        assert os.access(path, os.X_OK), f"{rel} should be executable (+x)"
        text = path.read_text(encoding="utf-8")
        assert ",,}" not in text and "^^}" not in text, (
            f"{rel} uses Bash 4+ case-modification expansion"
        )
        assert "deploy-all.sh" in text, f"{rel} should delegate to deploy-all.sh"


# ==============================================================================
# Mock binary helpers
# ==============================================================================


def _setup_mock_bin(tmp_path: Path, default_project: str = "test-project") -> dict[str, Path]:
    """Create mock gcloud, docker, and uvx binaries recording JSON argv lines."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    submit_log = tmp_path / "gcloud_builds_submit.log"
    run_log = tmp_path / "gcloud_run.jsonl"
    docker_log = tmp_path / "docker.jsonl"
    uvx_log = tmp_path / "uvx.jsonl"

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
        'if [[ "$1" == "auth" && "$2" == "print-access-token" ]]; then\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "run" && "$2" == "services" && "$3" == "describe" ]]; then\n'
        f'  python3 -c \'import json,sys; open(sys.argv[1],"a").write(json.dumps(sys.argv[2:])+"\\n")\' "{run_log}" "$@"\n'
        '  echo "https://foldrun-viewer.example.com"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "run" ]]; then\n'
        f'  python3 -c \'import json,sys; open(sys.argv[1],"a").write(json.dumps(sys.argv[2:])+"\\n")\' "{run_log}" "$@"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "builds" && "$2" == "submit" ]]; then\n'
        "  shift 2\n"
        f'  printf "%s\\n" "$@" > "{submit_log}"\n'
        "  exit 0\n"
        "fi\n"
        'echo "Unexpected gcloud invocation: $*" >&2\n'
        "exit 99\n",
        encoding="utf-8",
    )
    mock_gcloud.chmod(0o755)

    mock_docker = bin_dir / "docker"
    mock_docker.write_text(
        "#!/usr/bin/env bash\n"
        'python3 -c \'import json,os,sys; open(sys.argv[1],"a").write('
        'json.dumps({"argv":sys.argv[2:],"buildkit":os.environ.get("DOCKER_BUILDKIT")})+"\\n")\' '
        f'"{docker_log}" "$@"\n'
        'if [[ "$1" == "pull" && "${MOCK_PULL_FAIL:-false}" == "true" ]]; then\n'
        "  exit 1\n"
        "fi\n",
        encoding="utf-8",
    )
    mock_docker.chmod(0o755)

    mock_uvx = bin_dir / "uvx"
    mock_uvx.write_text(
        "#!/usr/bin/env bash\n"
        'python3 -c \'import json,os,sys; open(sys.argv[1],"a").write('
        'json.dumps({"argv":sys.argv[2:],"cwd":os.getcwd(),"gcp_proj":os.environ.get("GOOGLE_CLOUD_PROJECT")})+"\\n")\' '
        f'"{uvx_log}" "$@"\n',
        encoding="utf-8",
    )
    mock_uvx.chmod(0o755)

    return {
        "bin_dir": bin_dir,
        "submit_log": submit_log,
        "run_log": run_log,
        "docker_log": docker_log,
        "uvx_log": uvx_log,
    }


def _read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def _copy_isolated_app(root: Path, dotenv_content: str | None = None) -> Path:
    """Copy deploy-all.sh, scripts/ci/, standalone wrappers, and empty foldrun-agent/ into root."""
    app_dir = root / "app"
    app_dir.mkdir(parents=True)
    shutil.copy2(FOLDRUN_ROOT / "deploy-all.sh", app_dir / "deploy-all.sh")
    shutil.copytree(CI_SCRIPTS_DIR, app_dir / "scripts" / "ci")
    (app_dir / "foldrun-agent").mkdir()
    for rel in ("src/foldrun-viewer/deploy.sh", "src/foldrun-analysis-job/deploy.sh"):
        dst = app_dir / rel
        dst.parent.mkdir(parents=True)
        shutil.copy2(FOLDRUN_ROOT / rel, dst)
    if dotenv_content is not None:
        (app_dir / ".env").write_text(dotenv_content, encoding="utf-8")
    return app_dir


def _run_deploy_all(
    tmp_path: Path,
    cli_args: list[str],
    extra_env: dict[str, str] | None = None,
    dotenv_content: str | None = None,
    default_project: str = "test-project",
) -> tuple[subprocess.CompletedProcess[str], list[str], dict[str, Path]]:
    """Run an isolated copy of deploy-all.sh against mock gcloud/docker/uvx."""
    mocks = _setup_mock_bin(tmp_path, default_project=default_project)
    app_dir = _copy_isolated_app(tmp_path, dotenv_content=dotenv_content)

    env = {
        "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "FOLDRUN_VIEWER_URL": "https://foldrun-viewer.example.com",
        "AGENT_RUNTIME_ID": "projects/123/locations/us-central1/reasoningEngines/456",
    }
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", str(app_dir / "deploy-all.sh"), *cli_args],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    submit_log = mocks["submit_log"]
    recorded = submit_log.read_text("utf-8").splitlines() if submit_log.exists() else []
    return result, recorded, mocks


def _flag_value(args: list[str], flag: str) -> str | None:
    """Extract value for `--flag value` or `--flag=value` from an argv list."""
    prefix = f"{flag}="
    for idx, token in enumerate(args):
        if token.startswith(prefix):
            return token[len(prefix) :]
        if token == flag and idx + 1 < len(args):
            return args[idx + 1]
    return None


# ==============================================================================
# Direct scripts/ci/*.sh unit tests
# ==============================================================================


@pytest.mark.parametrize(
    ("target", "image_name", "dockerfile", "context", "expected_arg_prefix"),
    [
        ("viewer", "foldrun-viewer", "src/foldrun-viewer/Dockerfile", ".", None),
        ("analysis", "foldrun-analysis-job", "src/foldrun-analysis-job/Dockerfile", ".", None),
        (
            "launcher",
            "batch-launcher",
            "src/batch-launcher/Dockerfile",
            ".",
            None,
        ),
        (
            "af2",
            "alphafold-components",
            "src/alphafold-components/Dockerfile",
            ".",
            "AF2_VERSION=",
        ),
        (
            "of3",
            "openfold3-components",
            "src/openfold3-components/Dockerfile",
            ".",
            "OF3_VERSION=",
        ),
        (
            "boltz2",
            "boltz2-components",
            "src/boltz2-components/Dockerfile",
            ".",
            None,
        ),
        (
            "esmfold2",
            "esmfold2-components",
            "src/esmfold2-components/Dockerfile",
            ".",
            None,
        ),
    ],
)
def test_build_image_script_all_targets(
    tmp_path: Path,
    target: str,
    image_name: str,
    dockerfile: str,
    context: str,
    expected_arg_prefix: str | None,
):
    """Verify build-image.sh builds and pushes each target with BuildKit inline cache."""
    assert (FOLDRUN_ROOT / dockerfile).is_file()
    assert (FOLDRUN_ROOT / context).is_dir()

    mocks = _setup_mock_bin(tmp_path)
    res = subprocess.run(
        ["sh", str(CI_SCRIPTS_DIR / "build-image.sh"), target],
        cwd=tmp_path,  # Verify script resolves FOLDRUN_ROOT regardless of caller cwd
        env={
            "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
            "PROJECT_ID": "test-project",
            "REGION": "us-central1",
            "AR_REPO": "foldrun-repo",
            "BUILD_TARGET": target,
            "MOCK_PULL_FAIL": "true",  # Cache miss must not abort the build
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    calls = _read_jsonl(mocks["docker_log"])
    assert [c["argv"][0] for c in calls] == ["pull", "build", "push"]
    expected_ref = f"us-central1-docker.pkg.dev/test-project/foldrun-repo/{image_name}:latest"
    assert calls[0]["argv"] == ["pull", expected_ref]
    assert calls[1]["buildkit"] == "1"
    build_argv = calls[1]["argv"]
    assert "BUILDKIT_INLINE_CACHE=1" in build_argv
    assert "--cache-from" in build_argv and expected_ref in build_argv
    assert "-f" in build_argv and build_argv[build_argv.index("-f") + 1] == dockerfile
    assert build_argv[-1] == context
    assert not any(tok.startswith("BOLTZ_VERSION=") for tok in build_argv)
    if expected_arg_prefix:
        assert any(tok.startswith(expected_arg_prefix) for tok in build_argv)
    else:
        assert not any(tok.startswith(("AF2_VERSION=", "OF3_VERSION=")) for tok in build_argv)
    assert calls[2]["argv"] == ["push", expected_ref]


def test_build_image_script_skip_no_push_custom_registry_and_errors(tmp_path: Path):
    """Verify target skipping, PUSH=false, custom REGISTRY/IMAGE_TAG/CACHE_TAG, and errors."""
    mocks = _setup_mock_bin(tmp_path)
    base_env = {"PATH": f"{mocks['bin_dir']}:/usr/bin:/bin"}

    # Unselected target skips cleanly without requiring PROJECT_ID/REGION
    skip_res = subprocess.run(
        ["sh", str(CI_SCRIPTS_DIR / "build-image.sh"), "of3"],
        env={**base_env, "BUILD_TARGET": "viewer"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert skip_res.returncode == 0
    assert _read_jsonl(mocks["docker_log"]) == []

    # Custom REGISTRY + IMAGE_TAG + CACHE_TAG + PUSH=false
    custom_res = subprocess.run(
        ["sh", str(CI_SCRIPTS_DIR / "build-image.sh"), "viewer"],
        env={
            **base_env,
            "REGISTRY": "ghcr.io/my-org/foldrun/",
            "IMAGE_TAG": "abc1234",
            "CACHE_TAG": "main",
            "PUSH": "false",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert custom_res.returncode == 0, custom_res.stderr
    calls = _read_jsonl(mocks["docker_log"])
    assert [c["argv"][0] for c in calls] == ["pull", "build"]
    assert calls[0]["argv"] == ["pull", "ghcr.io/my-org/foldrun/foldrun-viewer:main"]
    assert "ghcr.io/my-org/foldrun/foldrun-viewer:abc1234" in calls[1]["argv"]

    # Unknown target fails even when BUILD_TARGET would skip it
    bad_target = subprocess.run(
        ["sh", str(CI_SCRIPTS_DIR / "build-image.sh"), "unknown"],
        env={**base_env, "BUILD_TARGET": "viewer"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_target.returncode != 0

    # Invalid PUSH value fails
    bad_push = subprocess.run(
        ["sh", str(CI_SCRIPTS_DIR / "build-image.sh"), "viewer"],
        env={**base_env, "REGISTRY": "ghcr.io/my-org", "PUSH": "maybe"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_push.returncode != 0


def test_deploy_cloudrun_script_viewer_and_analysis(tmp_path: Path):
    """Verify deploy-cloudrun.sh updates viewer and analysis with Terraform-aligned env vars."""
    mocks = _setup_mock_bin(tmp_path)
    env = {
        "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
        "PROJECT_ID": "test-project",
        "REGION": "europe-west4",
        "AR_REPO": "custom-repo",
        "BUCKET_NAME": "test-project-foldrun-data",
        "MODEL_ENDPOINT_LOCATION": "us-central1",
        "IMAGE_TAG": "v2.0",
    }

    res_v = subprocess.run(
        ["sh", str(CI_SCRIPTS_DIR / "deploy-cloudrun.sh"), "viewer"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_v.returncode == 0, res_v.stderr

    res_a = subprocess.run(
        ["sh", str(CI_SCRIPTS_DIR / "deploy-cloudrun.sh"), "analysis"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_a.returncode == 0, res_a.stderr

    calls = _read_jsonl(mocks["run_log"])
    assert len(calls) == 2
    assert calls[0][:3] == ["run", "deploy", "foldrun-viewer"]
    assert "--quiet" in calls[0]
    assert "--project=test-project" in calls[0]
    assert "--region=europe-west4" in calls[0]
    assert (
        "--image=europe-west4-docker.pkg.dev/test-project/custom-repo/foldrun-viewer:v2.0"
        in calls[0]
    )
    assert (
        "--set-env-vars=PROJECT_ID=test-project,BUCKET_NAME=test-project-foldrun-data,"
        "REGION=europe-west4" in calls[0]
    )

    assert calls[1][:4] == ["run", "jobs", "update", "foldrun-analysis-job"]
    assert "--quiet" in calls[1]
    assert "--project=test-project" in calls[1]
    assert "--region=europe-west4" in calls[1]
    assert (
        "--image=europe-west4-docker.pkg.dev/test-project/custom-repo/foldrun-analysis-job:v2.0"
        in calls[1]
    )
    assert (
        "--set-env-vars=GCS_BUCKET=test-project-foldrun-data,GOOGLE_CLOUD_PROJECT=test-project,"
        "GOOGLE_CLOUD_LOCATION=us-central1,GOOGLE_GENAI_USE_ENTERPRISE=1,"
        "PIPELINE_JOB_LOCATION=europe-west4" in calls[1]
    )


def test_deploy_and_register_agent_scripts(tmp_path: Path):
    """Verify deploy-agent.sh and register-agent.sh honor SKIP_AGENT, JSON escaping, and pins."""
    mocks = _setup_mock_bin(tmp_path)
    app_dir = _copy_isolated_app(tmp_path)
    base_env = {
        "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
        "PROJECT_ID": "test-project",
        "REGION": "us-central1",
        "BUCKET_NAME": "test-project-foldrun-data",
        "DATABASES_BUCKET": "test-project-foldrun-gdbs",
        "NETWORK_ID": "projects/test-project/global/networks/foldrun-network",
        "AGENT_SA_EMAIL": "foldrun-agent-sa@test-project.iam.gserviceaccount.com",
        "PIPELINES_SA_EMAIL": "pipelines-sa@test-project.iam.gserviceaccount.com",
        "AGENT_RUNTIME_ID": 'projects/123/locations/us-central1/reasoningEngines/456"quoted',
        "AF3_ENDPOINT_LOCATION": "GLOBAL",
        "IMAGE_TAG": "sha-999",
        "GEMINI_ENTERPRISE_APP_ID": "app-123",
    }

    # SKIP_AGENT=true skips both scripts
    for script in ("deploy-agent.sh", "register-agent.sh"):
        res = subprocess.run(
            ["bash", str(app_dir / "scripts/ci" / script)],
            env={**base_env, "SKIP_AGENT": "true"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
    assert _read_jsonl(mocks["uvx_log"]) == []

    # Active run writes valid JSON and propagates IMAGE_TAG + AGENTS_CLI_VERSION
    res_dep = subprocess.run(
        ["bash", str(app_dir / "scripts/ci/deploy-agent.sh")],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_dep.returncode == 0, res_dep.stderr
    meta = json.loads((app_dir / "foldrun-agent/deployment_metadata.json").read_text("utf-8"))
    assert meta == {
        "remote_agent_runtime_id": base_env["AGENT_RUNTIME_ID"],
        "deployment_target": "agent_runtime",
    }

    res_reg = subprocess.run(
        ["bash", str(app_dir / "scripts/ci/register-agent.sh")],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_reg.returncode == 0, res_reg.stderr

    uvx_calls = _read_jsonl(mocks["uvx_log"])
    assert len(uvx_calls) == 2
    assert uvx_calls[0]["argv"][0].startswith("google-agents-cli@")
    assert uvx_calls[0]["argv"][1] == "deploy"
    env_flag = _flag_value(uvx_calls[0]["argv"], "--update-env-vars")
    assert env_flag is not None
    assert (
        "BATCH_LAUNCHER_IMAGE=us-central1-docker.pkg.dev/test-project/foldrun-repo/batch-launcher:sha-999"
        in env_flag
    )
    assert "alphafold-components:sha-999" in env_flag
    assert "openfold3-components:sha-999" in env_flag
    assert "boltz2-components:sha-999" in env_flag
    assert "esmfold2-components:sha-999" in env_flag
    assert "AF3_ENDPOINT_LOCATION=us-central1" in env_flag
    assert "GCP_PROJECT_ID=test-project" in env_flag
    assert "VPC_NETWORK=projects/test-project/global/networks/foldrun-network" in env_flag
    assert "FILESTORE_ID=" not in env_flag
    assert "STORAGE_BACKEND=" not in env_flag
    assert "BATCH_MSA_SA_EMAIL=batch-msa-sa@test-project.iam.gserviceaccount.com" in env_flag

    assert uvx_calls[1]["argv"][1:3] == ["publish", "gemini-enterprise"]
    assert uvx_calls[1]["gcp_proj"] == "test-project"
    assert "--gemini-enterprise-app-id=app-123" in uvx_calls[1]["argv"]


@pytest.mark.parametrize(
    ("build_target", "image_tag", "expected_keys", "omitted_keys"),
    [
        (
            "launcher",
            "v2.3.4",
            {"BATCH_LAUNCHER_IMAGE"},
            {
                "ALPHAFOLD_COMPONENTS_IMAGE",
                "OPENFOLD3_COMPONENTS_IMAGE",
                "BOLTZ2_COMPONENTS_IMAGE",
                "ESMFOLD2_COMPONENTS_IMAGE",
            },
        ),
        (
            "of3",
            "v9.9.9",
            {"OPENFOLD3_COMPONENTS_IMAGE"},
            {
                "BATCH_LAUNCHER_IMAGE",
                "ALPHAFOLD_COMPONENTS_IMAGE",
                "BOLTZ2_COMPONENTS_IMAGE",
                "ESMFOLD2_COMPONENTS_IMAGE",
            },
        ),
        (
            "af2,boltz2",
            "sha-abc",
            {"ALPHAFOLD_COMPONENTS_IMAGE", "BOLTZ2_COMPONENTS_IMAGE"},
            {
                "BATCH_LAUNCHER_IMAGE",
                "OPENFOLD3_COMPONENTS_IMAGE",
                "ESMFOLD2_COMPONENTS_IMAGE",
            },
        ),
        (
            "viewer",
            "sha-abc",
            set(),
            {
                "BATCH_LAUNCHER_IMAGE",
                "ALPHAFOLD_COMPONENTS_IMAGE",
                "OPENFOLD3_COMPONENTS_IMAGE",
                "BOLTZ2_COMPONENTS_IMAGE",
                "ESMFOLD2_COMPONENTS_IMAGE",
            },
        ),
        (
            "agent",
            "v1.2.3",
            set(),
            {
                "BATCH_LAUNCHER_IMAGE",
                "ALPHAFOLD_COMPONENTS_IMAGE",
                "OPENFOLD3_COMPONENTS_IMAGE",
                "BOLTZ2_COMPONENTS_IMAGE",
                "ESMFOLD2_COMPONENTS_IMAGE",
            },
        ),
        (
            "of3",
            "latest",
            {
                "BATCH_LAUNCHER_IMAGE",
                "ALPHAFOLD_COMPONENTS_IMAGE",
                "OPENFOLD3_COMPONENTS_IMAGE",
                "BOLTZ2_COMPONENTS_IMAGE",
                "ESMFOLD2_COMPONENTS_IMAGE",
            },
            set(),
        ),
    ],
)
def test_deploy_agent_partial_build_target_preserves_unbuilt_custom_tags(
    tmp_path: Path,
    build_target: str,
    image_tag: str,
    expected_keys: set[str],
    omitted_keys: set[str],
):
    """Non-latest IMAGE_TAG updates only component images selected in BUILD_TARGET."""
    mocks = _setup_mock_bin(tmp_path)
    app_dir = _copy_isolated_app(tmp_path)
    res = subprocess.run(
        ["bash", str(app_dir / "scripts/ci/deploy-agent.sh")],
        env={
            "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
            "PROJECT_ID": "test-project",
            "REGION": "us-central1",
            "BUCKET_NAME": "test-project-foldrun-data",
            "DATABASES_BUCKET": "test-project-foldrun-gdbs",
            "NETWORK_ID": "projects/test-project/global/networks/foldrun-network",
            "AGENT_SA_EMAIL": "foldrun-agent-sa@test-project.iam.gserviceaccount.com",
            "PIPELINES_SA_EMAIL": "pipelines-sa@test-project.iam.gserviceaccount.com",
            "BUILD_TARGET": build_target,
            "IMAGE_TAG": image_tag,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    uvx_calls = _read_jsonl(mocks["uvx_log"])
    assert len(uvx_calls) == 1
    env_flag = _flag_value(uvx_calls[0]["argv"], "--update-env-vars")
    assert env_flag is not None
    env_map = dict(pair.split("=", 1) for pair in env_flag.split(","))
    for key in expected_keys:
        assert key in env_map and env_map[key].endswith(f":{image_tag}")
    for key in omitted_keys:
        assert key not in env_map, f"{key} should be omitted for partial target '{build_target}'"


# ==============================================================================
# deploy-all.sh (Cloud Build + local runner) & standalone wrapper tests
# ==============================================================================


def test_deploy_all_default_pool_and_substitution_parity(tmp_path: Path):
    """Default pool build passes `=`-form project/region, sizing, and exact YAML substitutions."""
    result, args, _ = _run_deploy_all(
        tmp_path,
        [
            "test-project",
            "us-central1",
            "--steps",
            "build",
            "--build-target",
            "agent",
            "--image-tag=v1.2.3",
            "--skip-agent",
        ],
    )
    assert result.returncode == 0, result.stderr
    assert "--project=test-project" in args
    assert "--region=us-central1" in args
    assert _flag_value(args, "--machine-type") == "e2-highcpu-8"
    assert _flag_value(args, "--disk-size") == "200GB"
    assert _flag_value(args, "--worker-pool") is None

    subs_raw = _flag_value(args, "--substitutions")
    assert subs_raw is not None
    subs = _parse_substitutions_flag(subs_raw)
    cfg = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    assert set(subs.keys()) == set(cfg["substitutions"].keys())
    assert subs["_IMAGE_TAG"] == "v1.2.3"
    assert subs["_SKIP_AGENT"] == "true"
    assert "_BOLTZ_VERSION" not in subs


def test_deploy_all_default_pool_honors_env_overrides(tmp_path: Path):
    """Default pool build honors CLOUDBUILD_MACHINE_TYPE, DISK_SIZE (bare int), and REGION."""
    result, args, _ = _run_deploy_all(
        tmp_path,
        ["test-project", "us-central1", "--steps", "build", "--build-target=viewer,of3"],
        extra_env={
            "CLOUDBUILD_MACHINE_TYPE": "e2-highcpu-32",
            "CLOUDBUILD_DISK_SIZE": "300",
            "CLOUDBUILD_REGION": "global",
            "CACHE_TAG": "main",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "NOTE: CACHE_TAG='main' is only used with --runner local" in result.stderr
    assert _flag_value(args, "--region") == "global"
    assert _flag_value(args, "--machine-type") == "e2-highcpu-32"
    assert _flag_value(args, "--disk-size") == "300GB"
    assert _flag_value(args, "--worker-pool") is None
    subs_raw = _flag_value(args, "--substitutions")
    assert subs_raw is not None
    assert _parse_substitutions_flag(subs_raw)["_BUILD_TARGET"] == "viewer,of3"


def test_deploy_all_worker_pool_flag_derives_region_and_omits_sizing(tmp_path: Path):
    """Cross-project/cross-region --worker-pool derives --region and omits machine/disk flags."""
    pool = "projects/shared-pool-proj/locations/europe-west4/workerPools/prod-pool"
    result, args, _ = _run_deploy_all(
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
    result, args, _ = _run_deploy_all(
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
    result, args, _ = _run_deploy_all(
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
    result, args, _ = _run_deploy_all(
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
    res_short, short_args, _ = _run_deploy_all(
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
    result, args, _ = _run_deploy_all(
        tmp_path,
        ["test-project", "us-central1", "--steps", "build", "--worker-pool", cli_pool],
        extra_env={"CLOUDBUILD_WORKER_POOL": "env-pool"},
        dotenv_content="CLOUDBUILD_WORKER_POOL=dotenv-pool\n",
    )
    assert result.returncode == 0, result.stderr
    assert _flag_value(args, "--worker-pool") == cli_pool


def test_deploy_all_local_runner_executes_ci_scripts(tmp_path: Path):
    """`--runner local` runs scripts/ci/*.sh directly without calling gcloud builds submit."""
    run_dir = tmp_path / "push"
    run_dir.mkdir()
    res, submit_args, mocks = _run_deploy_all(
        run_dir,
        [
            "test-project",
            "us-central1",
            "--steps",
            "build",
            "--runner",
            "local",
            "--build-target",
            "viewer",
            "--image-tag",
            "local-1",
            "--skip-agent",
        ],
    )
    assert res.returncode == 0, res.stderr
    assert submit_args == []
    docker_calls = _read_jsonl(mocks["docker_log"])
    assert [c["argv"][0] for c in docker_calls] == ["pull", "build", "push"]
    assert (
        "us-central1-docker.pkg.dev/test-project/foldrun-repo/foldrun-viewer:local-1"
        in (docker_calls[2]["argv"])
    )
    run_calls = _read_jsonl(mocks["run_log"])
    assert len(run_calls) == 1 and run_calls[0][:3] == ["run", "deploy", "foldrun-viewer"]
    assert _read_jsonl(mocks["uvx_log"]) == []

    # PUSH=false skips docker push and all deploy/register steps
    dry_dir = tmp_path / "nopush"
    dry_dir.mkdir()
    res_dry, dry_submit, dry_mocks = _run_deploy_all(
        dry_dir,
        [
            "test-project",
            "us-central1",
            "--steps",
            "build",
            "--runner=local",
            "--build-target",
            "viewer",
        ],
        extra_env={"PUSH": "false", "CACHE_TAG": "main"},
    )
    assert res_dry.returncode == 0, res_dry.stderr
    assert dry_submit == []
    dry_docker = _read_jsonl(dry_mocks["docker_log"])
    assert [c["argv"][0] for c in dry_docker] == ["pull", "build"]
    assert dry_docker[0]["argv"][1].endswith("/foldrun-viewer:main")
    assert _read_jsonl(dry_mocks["run_log"]) == []
    assert _read_jsonl(dry_mocks["uvx_log"]) == []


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
        (["test-project", "us-central1", "--worker-pool", "--steps", "build"], None),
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
        (["test-project", "us-central1", "--steps", "build", "--worker-pool", "Bad_Pool"], None),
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
        (["test-project", "us-central1", "--steps", "build"], {"CLOUDBUILD_REGION": "--no-source"}),
        (["test-project", "us-central1", "--steps", "build"], {"CLOUDBUILD_REGION": "GLOBAL"}),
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
        (["test-project", "us-central1", "--steps", "build", "--runner=invalid"], None),
        (["test-project", "us-central1", "--steps", "build", "--runner"], None),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--runner=local",
                "--worker-pool=my-pool",
            ],
            None,
        ),
        (["test-project", "us-central1", "--steps", "build", "--image-tag="], None),
        (["test-project", "us-central1", "--steps", "build", "--image-tag=bad;tag"], None),
        (["test-project", "us-central1", "--steps", "build"], {"CACHE_TAG": "bad;tag"}),
        (["test-project", "us-central1", "--steps", "build"], {"CLOUDBUILD_DISK_SIZE": "0"}),
        (["test-project", "us-central1", "--steps", "build"], {"CLOUDBUILD_DISK_SIZE": "abc"}),
        (["test-project", "us-central1", "--steps", "build"], {"CLOUDBUILD_DISK_SIZE": "200MB"}),
        (["test-project", "us-central1", "--steps", "build"], {"CLOUDBUILD_MACHINE_TYPE": "bad"}),
        (
            ["test-project", "us-central1", "--steps", "build"],
            {"CLOUDBUILD_MACHINE_TYPE": "--flag"},
        ),
        (
            ["test-project", "us-central1", "--steps", "build"],
            {"CLOUDBUILD_MACHINE_TYPE": "e2-highcpu-0"},
        ),
        (
            ["test-project", "us-central1", "--steps", "build"],
            {"CLOUDBUILD_MACHINE_TYPE": "e2-highcpu-8\n"},
        ),
        (["test-project", "us-central1", "--steps", "build", "--build-target"], None),
        (["test-project", "us-central1", "--steps", "build", "--build-target", ""], None),
        (["test-project", "us-central1", "--steps", "build", "--build-target="], None),
        (["test-project", "us-central1", "--steps", "build", "--build-target", "viewr"], None),
        (
            ["test-project", "us-central1", "--steps", "build", "--build-target", "viewer, of3"],
            None,
        ),
        (["test-project", "us-central1", "--steps", "build", "--build-target", ",viewer"], None),
        (["test-project", "us-central1", "--steps", "build", "--build-target", "viewer,"], None),
        (
            ["test-project", "us-central1", "--steps", "build", "--build-target", "viewer,,of3"],
            None,
        ),
        (
            [
                "test-project",
                "us-central1",
                "--steps",
                "build",
                "--build-target",
                "viewer\n;_SKIP_AGENT=true",
            ],
            None,
        ),
        (
            ["test-project", "us-central1", "--steps", "build", "--build-target", "viewer\n"],
            None,
        ),
        (["test-project", "us-central1", "--steps", "build"], {"SKIP_AGENT": "yes"}),
        (["test-project", "us-central1", "--steps", "build"], {"PUSH": "maybe"}),
        (["test-project", "us-central1", "--steps", "build"], {"PUSH": "false"}),
        (
            ["test-project", "us-central1", "--steps", "build"],
            {"REGISTRY": "ghcr.io/example/foldrun"},
        ),
    ],
)
def test_deploy_all_validation_fails_fast(
    tmp_path: Path, cli_args: list[str], extra_env: dict[str, str] | None
):
    """Invalid flags, worker pools, regions, runners, or tags fail before invoking builds."""
    result, args, mocks = _run_deploy_all(tmp_path, cli_args, extra_env=extra_env)
    assert result.returncode != 0
    assert args == [], f"gcloud builds submit should not have run, got {args}"
    assert _read_jsonl(mocks["docker_log"]) == []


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
    result, args, _ = _run_deploy_all(tmp_path, cli_args, default_project="")
    assert result.returncode != 0
    assert "PROJECT_ID not set" in result.stderr
    assert args == []


@pytest.mark.parametrize(
    ("rel_script", "expected_target", "expected_skip_agent", "legacy_env", "sub_check"),
    [
        (
            "src/foldrun-viewer/deploy.sh",
            "viewer",
            "true",
            {"BUCKET_NAME": "custom-data-bucket"},
            ("_BUCKET_NAME", "custom-data-bucket"),
        ),
        (
            "src/foldrun-analysis-job/deploy.sh",
            "analysis",
            "false",
            {"ARTIFACT_REGISTRY_REPO": "custom-ar-repo"},
            ("_AR_REPO", "custom-ar-repo"),
        ),
    ],
)
def test_standalone_deploy_wrappers_delegate_to_deploy_all(
    tmp_path: Path,
    rel_script: str,
    expected_target: str,
    expected_skip_agent: str,
    legacy_env: dict[str, str],
    sub_check: tuple[str, str],
):
    """Standalone viewer and analysis deploy.sh wrappers delegate cleanly to deploy-all.sh."""
    pool = "projects/pool-proj/locations/europe-west4/workerPools/shared-pool"

    # Forwarded private pool + legacy env var mapping
    run_dir = tmp_path / "ok"
    run_dir.mkdir()
    mocks = _setup_mock_bin(run_dir)
    app_dir = _copy_isolated_app(run_dir)
    script_copy = app_dir / rel_script

    res = subprocess.run(
        ["bash", str(script_copy), f"--worker-pool={pool}", "--image-tag=v3"],
        cwd=script_copy.parent,
        env={
            "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
            "HOME": str(run_dir),
            "PROJECT_ID": "test-project",
            "REGION": "us-central1",
            "FOLDRUN_VIEWER_URL": "https://foldrun-viewer.example.com",
            "AGENT_RUNTIME_ID": "projects/123/locations/us-central1/reasoningEngines/456",
            **legacy_env,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    args = mocks["submit_log"].read_text("utf-8").splitlines()
    assert "--project=test-project" in args
    assert "--region=europe-west4" in args
    assert f"--worker-pool={pool}" in args
    assert (
        _flag_value(args, "--service-account")
        == "projects/test-project/serviceAccounts/foldrun-build-sa@test-project.iam.gserviceaccount.com"
    )
    assert _flag_value(args, "--machine-type") is None
    assert _flag_value(args, "--disk-size") is None

    subs_raw = _flag_value(args, "--substitutions")
    assert subs_raw is not None
    subs = _parse_substitutions_flag(subs_raw)
    assert subs["_BUILD_TARGET"] == expected_target
    assert subs["_SKIP_AGENT"] == expected_skip_agent
    assert subs["_IMAGE_TAG"] == "v3"
    assert subs[sub_check[0]] == sub_check[1]

    # Custom BUILD_SA_EMAIL override flows through to --service-account
    sa_dir = tmp_path / "custom_sa"
    sa_dir.mkdir()
    sa_mocks = _setup_mock_bin(sa_dir)
    sa_app = _copy_isolated_app(sa_dir)
    custom_sa = "custom-builder@test-project.iam.gserviceaccount.com"
    res_sa = subprocess.run(
        ["bash", str(sa_app / rel_script)],
        cwd=(sa_app / rel_script).parent,
        env={
            "PATH": f"{sa_mocks['bin_dir']}:/usr/bin:/bin",
            "HOME": str(sa_dir),
            "PROJECT_ID": "test-project",
            "REGION": "us-central1",
            "BUILD_SA_EMAIL": custom_sa,
            "FOLDRUN_VIEWER_URL": "https://foldrun-viewer.example.com",
            "AGENT_RUNTIME_ID": "projects/123/locations/us-central1/reasoningEngines/456",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_sa.returncode == 0, res_sa.stderr
    sa_args = sa_mocks["submit_log"].read_text("utf-8").splitlines()
    assert (
        _flag_value(sa_args, "--service-account")
        == f"projects/test-project/serviceAccounts/{custom_sa}"
    )

    # Empty PROJECT_ID fails fast
    bad_dir = tmp_path / "empty_proj"
    bad_dir.mkdir()
    bad_mocks = _setup_mock_bin(bad_dir, default_project="")
    bad_app = _copy_isolated_app(bad_dir)
    res_bad = subprocess.run(
        ["bash", str(bad_app / rel_script)],
        cwd=(bad_app / rel_script).parent,
        env={
            "PATH": f"{bad_mocks['bin_dir']}:/usr/bin:/bin",
            "HOME": str(bad_dir),
            "PROJECT_ID": "",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad.returncode != 0
    assert not bad_mocks["submit_log"].exists()


def test_scripts_resolve_script_dir_with_exported_cdpath(tmp_path: Path):
    """Relative invocation succeeds even when CDPATH includes the application root."""
    mocks = _setup_mock_bin(tmp_path)
    app_dir = _copy_isolated_app(tmp_path)
    base_env = {
        "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CDPATH": str(app_dir),
        "PROJECT_ID": "test-project",
        "REGION": "us-central1",
        "BUILD_TARGET": "analysis",
    }
    for rel in ("scripts/ci/deploy-agent.sh", "scripts/ci/register-agent.sh"):
        res = subprocess.run(
            ["bash", rel],
            cwd=app_dir,
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"{rel} failed with CDPATH set: {res.stderr}"

    res_wrap = subprocess.run(
        ["bash", "src/foldrun-viewer/deploy.sh"],
        cwd=app_dir,
        env={
            **base_env,
            "FOLDRUN_VIEWER_URL": "https://foldrun-viewer.example.com",
            "AGENT_RUNTIME_ID": "projects/123/locations/us-central1/reasoningEngines/456",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_wrap.returncode == 0, res_wrap.stderr


@pytest.mark.parametrize("bad_skip_agent", ["1", "yes", "True"])
def test_agent_selected_rejects_invalid_skip_agent(tmp_path: Path, bad_skip_agent: str):
    """Direct scripts/ci/ invocations fail fast on invalid SKIP_AGENT in both sh and bash."""
    mocks = _setup_mock_bin(tmp_path)
    app_dir = _copy_isolated_app(tmp_path)
    base_env = {
        "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "SKIP_AGENT": bad_skip_agent,
        "BUILD_TARGET": "all",
    }
    for rel in ("scripts/ci/deploy-agent.sh", "scripts/ci/register-agent.sh"):
        res = subprocess.run(
            ["bash", rel],
            cwd=app_dir,
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 1, f"{rel} accepted SKIP_AGENT={bad_skip_agent!r}"
        assert "Invalid SKIP_AGENT" in res.stderr

    sh_res = subprocess.run(
        ["sh", "-ec", ". ./scripts/ci/common.sh; if ! agent_selected all; then exit 0; fi"],
        cwd=app_dir,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sh_res.returncode == 1, f"sh accepted SKIP_AGENT={bad_skip_agent!r}"
    assert "Invalid SKIP_AGENT" in sh_res.stderr
    assert _read_jsonl(mocks["uvx_log"]) == []


def test_deploy_all_accepts_launcher_build_target_cloudbuild_and_local(tmp_path: Path):
    """Verify deploy-all.sh accepts --build-target=launcher for both Cloud Build and local runner."""
    cb_dir = tmp_path / "cb"
    cb_dir.mkdir()
    res_cb, cb_args, _ = _run_deploy_all(
        cb_dir,
        [
            "test-project",
            "us-central1",
            "--steps",
            "build",
            "--build-target=launcher",
            "--image-tag=v1.0.0",
        ],
    )
    assert res_cb.returncode == 0, res_cb.stderr
    subs_raw = _flag_value(cb_args, "--substitutions")
    assert subs_raw is not None
    subs = _parse_substitutions_flag(subs_raw)
    assert subs["_BUILD_TARGET"] == "launcher"
    assert subs["_IMAGE_TAG"] == "v1.0.0"

    local_dir = tmp_path / "local"
    local_dir.mkdir()
    res_local, local_submit, local_mocks = _run_deploy_all(
        local_dir,
        [
            "test-project",
            "us-central1",
            "--steps",
            "build",
            "--runner=local",
            "--build-target=launcher",
            "--image-tag=v1.0.0",
            "--skip-agent",
        ],
    )
    assert res_local.returncode == 0, res_local.stderr
    assert local_submit == []
    docker_calls = _read_jsonl(local_mocks["docker_log"])
    assert [c["argv"][0] for c in docker_calls] == ["pull", "build", "push"]
    assert (
        "us-central1-docker.pkg.dev/test-project/foldrun-repo/batch-launcher:v1.0.0"
        in docker_calls[2]["argv"]
    )


def test_component_and_launcher_dockerfiles_bake_batch_runner_and_kfp_contracts():
    """Verify batch-launcher and all 4 model component Dockerfiles bake required Phase 1 contracts."""
    launcher_df = (FOLDRUN_ROOT / "src/batch-launcher/Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.13-slim@sha256:" in launcher_df
    assert "--require-hashes" in launcher_df
    assert "USER appuser" in launcher_df
    assert (
        "COPY foldrun-agent/packages/batch-runner/batch_runner "
        "/opt/batch_runner/batch_runner" in launcher_df
    )
    assert "PYTHONPATH=/opt/batch_runner" in launcher_df
    for expected in (
        "kfp.dsl.executor_main",
        "batch_runner.batch_launcher",
        "batch_runner.pickle_audit",
        "batch_runner.gcs_cache",
        "batch_runner.af2_runner",
        "google.cloud.batch_v1alpha",
        "google.cloud.storage",
        "google.cloud.logging",
        "google.cloud.compute_v1",
        "yaml",
    ):
        assert expected in launcher_df, f"batch-launcher Dockerfile missing {expected}"

    for rel in (
        "src/alphafold-components/Dockerfile",
        "src/openfold3-components/Dockerfile",
        "src/boltz2-components/Dockerfile",
        "src/esmfold2-components/Dockerfile",
    ):
        text = (FOLDRUN_ROOT / rel).read_text(encoding="utf-8")
        assert (
            "COPY foldrun-agent/packages/batch-runner/batch_runner "
            "/opt/batch_runner/batch_runner" in text
        ), f"{rel} missing batch-runner COPY"
        assert "/opt/batch_runner" in text and "PYTHONPATH=" in text, (
            f"{rel} missing PYTHONPATH=/opt/batch_runner"
        )
        assert "batch_runner.cli" in text, f"{rel} missing batch runner contract check"
        assert "google.cloud.storage" in text, f"{rel} missing google.cloud.storage contract check"
        assert "python3 -m kfp.dsl.executor_main --help" in text, (
            f"{rel} missing baked KFP executor contract check"
        )


def test_all_dockerfiles_run_as_non_root_without_venv_layer_bloat():
    """Verify every Dockerfile under applications/protein-structure-prediction runs non-root cleanly."""
    all_dockerfiles = sorted(FOLDRUN_ROOT.rglob("Dockerfile"))
    assert len(all_dockerfiles) == 8, f"Expected 8 Dockerfiles, found {all_dockerfiles}"

    for df_path in all_dockerfiles:
        rel = df_path.relative_to(FOLDRUN_ROOT).as_posix()
        lines = [
            ln.strip()
            for ln in df_path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        user_lines = [ln for ln in lines if ln.upper().startswith("USER ")]
        assert user_lines, f"{rel} must define a non-root USER directive"
        final_user = user_lines[-1].split(None, 1)[1].strip().lower()
        assert final_user not in ("root", "0", "0:0"), (
            f"{rel} final USER must be non-root, got {final_user!r}"
        )

    for rel in (
        "src/alphafold-components/Dockerfile",
        "src/openfold3-components/Dockerfile",
        "src/boltz2-components/Dockerfile",
        "src/esmfold2-components/Dockerfile",
    ):
        text = (FOLDRUN_ROOT / rel).read_text(encoding="utf-8")
        assert "--uid 10001" in text and "--gid 10001" in text, (
            f"{rel} must create appuser at UID/GID 10001 (avoiding Ubuntu 24.04 UID 1000 collision)"
        )
        assert "USER appuser" in text, f"{rel} missing USER appuser"
        assert "os.geteuid() == 10001" in text, (
            f"{rel} build-time contract check must verify non-root UID 10001"
        )
        # Build-time contract checks must execute AFTER USER appuser
        user_idx = text.index("USER appuser")
        kfp_check_idx = text.index("python3 -m kfp.dsl.executor_main --help")
        assert kfp_check_idx > user_idx, (
            f"{rel} must run its build-time contract check after USER appuser"
        )
        # Avoid OverlayFS layer duplication from chown -R over multi-GB Python/Pixi environments
        for big_dir in ("/opt/conda", "/opt/pixi-project", "/opt/venv"):
            assert f"chown -R appuser:appuser {big_dir}" not in text, (
                f"{rel} must not chown -R {big_dir} (causes multi-GB layer duplication)"
            )
        # Runtime writable caches must never point at root-owned /opt/pixi-project or /mnt/nfs
        assert "TRITON_CACHE_DIR=${OF3_ENV_PREFIX}" not in text, (
            f"{rel} TRITON_CACHE_DIR must point to a writable path, not root-owned OF3_ENV_PREFIX"
        )
        assert "TORCH_EXTENSIONS_DIR=${OF3_ENV_PREFIX}" not in text, (
            f"{rel} TORCH_EXTENSIONS_DIR must point to a writable path, not root-owned OF3_ENV_PREFIX"
        )
        assert "HF_HOME=/mnt/nfs/" not in text, (
            f"{rel} HF_HOME must point to a writable path, not legacy /mnt/nfs/"
        )
        assert ":/root/.pixi/bin:" not in text, (
            f"{rel} runtime PATH must not include root-only /root/.pixi/bin"
        )
        # Ensure non-root HOME / XDG_CACHE_HOME are not set before root package-install layers
        if "pixi install" in text:
            assert text.index("XDG_CACHE_HOME=/tmp/cache") > text.index("useradd "), (
                f"{rel} must set XDG_CACHE_HOME after root pixi install + useradd"
            )
            assert text.index("HOME=/home/appuser") > text.index("useradd "), (
                f"{rel} must set HOME=/home/appuser after root pixi install + useradd"
            )


def test_dockerignore_recursively_excludes_nested_secrets_and_env_files():
    """Root .dockerignore recursively excludes .env, keys, and credential JSONs for '.' contexts."""
    dockerignore_lines = {
        line.strip()
        for line in (FOLDRUN_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required in (
        "**/.env",
        "**/.env.*",
        "**/*.pem",
        "**/*.key",
        "**/service-account*.json",
        "**/credentials*.json",
    ):
        assert required in dockerignore_lines, f".dockerignore missing recursive rule {required!r}"


def test_deploy_all_and_cloudbuild_forward_hyperdisk_and_vpc_without_filestore(tmp_path: Path):
    """Hyperdisk ML overrides & VPC_NETWORK propagate through Cloud Build and local runners; Filestore/STORAGE_BACKEND removed."""
    cfg = yaml.safe_load(CLOUDBUILD_YAML_PATH.read_text(encoding="utf-8"))
    deploy_agent_step = next(s for s in cfg["steps"] if s["id"] == "deploy-agent-runtime")
    for required_env in (
        "HYPERDISK_ML_DISK_NAME=${_HYPERDISK_ML_DISK_NAME}",
        "HYPERDISK_ML_SIZE_GB=${_HYPERDISK_ML_SIZE_GB}",
        "HYPERDISK_ML_THROUGHPUT_MBPS=${_HYPERDISK_ML_THROUGHPUT_MBPS}",
        "ALLOW_DISKLESS_CORE_MODE=${_ALLOW_DISKLESS_CORE_MODE}",
    ):
        assert required_env in deploy_agent_step["env"]
    for required_sub in (
        "_HYPERDISK_ML_DISK_NAME",
        "_HYPERDISK_ML_SIZE_GB",
        "_HYPERDISK_ML_THROUGHPUT_MBPS",
        "_ALLOW_DISKLESS_CORE_MODE",
    ):
        assert required_sub in cfg["substitutions"]
    for removed in (
        "_FILESTORE_ID",
        "_FILESTORE_LOCATION",
        "_STORAGE_BACKEND",
        "_MSA_EXECUTION_BACKEND",
        "_PREDICT_EXECUTION_BACKEND",
    ):
        assert removed not in cfg["substitutions"]

    override_env = {
        "HYPERDISK_ML_DISK_NAME": "psp-ref-db-20261214-180000",
        "HYPERDISK_ML_SIZE_GB": "auto",
        "HYPERDISK_ML_THROUGHPUT_MBPS": "1600",
        "ALLOW_DISKLESS_CORE_MODE": "true",
    }

    # 1. Default --runner=cloudbuild forwards Hyperdisk ML substitutions
    cb_dir = tmp_path / "cb_hyperdisk"
    cb_dir.mkdir()
    res_cb, cb_args, _ = _run_deploy_all(
        cb_dir,
        ["test-project", "us-central1", "--steps", "build", "--build-target=agent"],
        extra_env=override_env,
    )
    assert res_cb.returncode == 0, res_cb.stderr
    subs_raw = _flag_value(cb_args, "--substitutions")
    assert subs_raw is not None
    subs = _parse_substitutions_flag(subs_raw)
    assert subs["_HYPERDISK_ML_DISK_NAME"] == "psp-ref-db-20261214-180000"
    assert subs["_HYPERDISK_ML_SIZE_GB"] == "auto"
    assert subs["_HYPERDISK_ML_THROUGHPUT_MBPS"] == "1600"
    assert subs["_ALLOW_DISKLESS_CORE_MODE"] == "true"
    for removed in ("_FILESTORE_ID", "_FILESTORE_LOCATION", "_STORAGE_BACKEND"):
        assert removed not in subs

    # 2. --runner=local passes VPC_NETWORK & Hyperdisk ML overrides to deploy-agent.sh -> --update-env-vars
    local_dir = tmp_path / "local_hyperdisk"
    local_dir.mkdir()
    res_local, _, local_mocks = _run_deploy_all(
        local_dir,
        [
            "test-project",
            "us-central1",
            "--steps",
            "build",
            "--runner=local",
            "--build-target=agent",
        ],
        extra_env=override_env,
    )
    assert res_local.returncode == 0, res_local.stderr
    uvx_calls = _read_jsonl(local_mocks["uvx_log"])
    assert uvx_calls, "Expected deploy-agent.sh to invoke uvx deploy"
    env_flag = _flag_value(uvx_calls[0]["argv"], "--update-env-vars")
    assert env_flag is not None
    assert "VPC_NETWORK=projects/test-project/global/networks/foldrun-network" in env_flag
    assert "HYPERDISK_ML_DISK_NAME=psp-ref-db-20261214-180000" in env_flag
    assert "HYPERDISK_ML_SIZE_GB=auto" in env_flag
    assert "HYPERDISK_ML_THROUGHPUT_MBPS=1600" in env_flag
    assert "ALLOW_DISKLESS_CORE_MODE=true" in env_flag
    assert "FILESTORE_ID=" not in env_flag
    assert "STORAGE_BACKEND=" not in env_flag


@pytest.mark.parametrize(
    ("env_key", "bad_val"),
    [
        ("HYPERDISK_ML_DISK_NAME", "psp-ref-db,EVIL=1"),
        ("HYPERDISK_ML_DISK_NAME", "psp-ref-db;EVIL=1"),
        ("HYPERDISK_ML_DISK_NAME", "psp-ref-db\nEVIL=1"),
        ("HYPERDISK_ML_DISK_NAME", "UPPERCASE-DISK"),
        ("HYPERDISK_ML_DISK_NAME", "zones/us-central1-a/disks/ref-db"),
        ("HYPERDISK_ML_SIZE_GB", "2000,EVIL=1"),
        ("HYPERDISK_ML_SIZE_GB", "2000;EVIL=1"),
        ("HYPERDISK_ML_SIZE_GB", "2000\nEVIL=1"),
        ("HYPERDISK_ML_SIZE_GB", "0"),
        ("HYPERDISK_ML_SIZE_GB", "not-a-size"),
        ("HYPERDISK_ML_THROUGHPUT_MBPS", "1200,EVIL=1"),
        ("HYPERDISK_ML_THROUGHPUT_MBPS", "1200;EVIL=1"),
        ("HYPERDISK_ML_THROUGHPUT_MBPS", "1200\nEVIL=1"),
        ("HYPERDISK_ML_THROUGHPUT_MBPS", "0"),
        ("HYPERDISK_ML_THROUGHPUT_MBPS", "fast"),
        ("ALLOW_DISKLESS_CORE_MODE", "true,EVIL=1"),
        ("ALLOW_DISKLESS_CORE_MODE", "true;EVIL=1"),
        ("ALLOW_DISKLESS_CORE_MODE", "true\nEVIL=1"),
        ("ALLOW_DISKLESS_CORE_MODE", "maybe"),
    ],
)
def test_deploy_scripts_reject_invalid_hyperdisk_env_vars_and_delimiter_injection(
    tmp_path: Path, env_key: str, bad_val: str
):
    """deploy-all.sh and scripts/ci/deploy-agent.sh reject invalid/injected Hyperdisk ML env vars (CWE-88)."""
    cb_dir = tmp_path / "cb_bad"
    cb_dir.mkdir()
    res_cb, _, _ = _run_deploy_all(
        cb_dir,
        ["test-project", "us-central1", "--steps", "build", "--build-target=agent"],
        extra_env={env_key: bad_val},
    )
    assert res_cb.returncode != 0
    assert env_key in res_cb.stderr

    local_dir = tmp_path / "local_bad"
    local_dir.mkdir()
    mocks = _setup_mock_bin(local_dir)
    app_dir = _copy_isolated_app(local_dir)
    env = {
        "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
        "PROJECT_ID": "test-project",
        "REGION": "us-central1",
        "BUCKET_NAME": "test-bucket",
        "DATABASES_BUCKET": "test-dbs-bucket",
        "NETWORK_ID": "projects/test-project/global/networks/foldrun-network",
        "AGENT_SA_EMAIL": "foldrun-agent-sa@test-project.iam.gserviceaccount.com",
        "PIPELINES_SA_EMAIL": "pipelines-sa@test-project.iam.gserviceaccount.com",
        "BUILD_TARGET": "agent",
        "IMAGE_TAG": "latest",
        env_key: bad_val,
    }
    res_agent = subprocess.run(
        ["bash", str(app_dir / "scripts" / "ci" / "deploy-agent.sh")],
        cwd=str(app_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_agent.returncode != 0
    assert env_key in res_agent.stderr
    assert _read_jsonl(mocks["uvx_log"]) == []


@pytest.mark.parametrize(
    ("steps_arg", "expected_hydrate_source", "expect_data_no_hydrate"),
    [
        ("convert,hydrate", "test-project-foldrun-gdbs", False),
        ("data,hydrate", "test-project-foldrun-gdbs", True),
        ("hydrate", "other-bucket", False),
    ],
)
def test_deploy_all_hydrate_source_bucket_precedence(
    tmp_path: Path,
    steps_arg: str,
    expected_hydrate_source: str,
    expect_data_no_hydrate: bool,
):
    """--steps convert,hydrate and data,hydrate hydrate from DATABASES_BUCKET; standalone hydrate honors GCS_SOURCE_BUCKET."""
    case_dir = tmp_path / steps_arg.replace(",", "_")
    case_dir.mkdir()
    mocks = _setup_mock_bin(case_dir)
    app_dir = _copy_isolated_app(case_dir)

    uv_log = case_dir / "uv.jsonl"
    mock_uv = mocks["bin_dir"] / "uv"
    mock_uv.write_text(
        "#!/usr/bin/env bash\n"
        'python3 -c \'import json,os,sys; open(sys.argv[1],"a").write('
        'json.dumps({"argv":sys.argv[2:]})+"\\n")\' '
        f'"{uv_log}" "$@"\n',
        encoding="utf-8",
    )
    mock_uv.chmod(0o755)

    env = {
        "PATH": f"{mocks['bin_dir']}:/usr/bin:/bin",
        "HOME": str(case_dir),
        "GCS_SOURCE_BUCKET": "other-bucket",
        "FOLDRUN_VIEWER_URL": "https://foldrun-viewer.example.com",
        "AGENT_RUNTIME_ID": "projects/123/locations/us-central1/reasoningEngines/456",
    }
    res = subprocess.run(
        [
            "bash",
            str(app_dir / "deploy-all.sh"),
            "test-project",
            "us-central1",
            "--steps",
            steps_arg,
        ],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    uv_calls = _read_jsonl(uv_log)
    hydrate_calls = [
        c["argv"]
        for c in uv_calls
        if "scripts/setup_data.py" in c["argv"] and "--hydrate" in c["argv"]
    ]
    assert len(hydrate_calls) == 1, f"Expected 1 hydrate call, got: {uv_calls}"
    assert _flag_value(hydrate_calls[0], "--source-bucket") == expected_hydrate_source

    if expect_data_no_hydrate:
        data_calls = [
            c["argv"]
            for c in uv_calls
            if "scripts/setup_data.py" in c["argv"] and "--hydrate" not in c["argv"]
        ]
        assert len(data_calls) == 1, f"Expected 1 data call, got: {uv_calls}"
        assert "--no-hydrate" in data_calls[0]
        assert _flag_value(data_calls[0], "--source-bucket") == "other-bucket"


def test_kfp_components_avoid_metadata_preserving_shutil_copies():
    """KFP @dsl.component files must use shutil.copyfile, not copy2/copy/copytree/move.

    Gemini Platform mounts /gcs via GCSFuse with uid=0 ownership (dir_mode=777,
    file_mode=666). Under non-root UID 10001 containers, shutil.copy2 (utime+chmod),
    shutil.copy (chmod), shutil.copytree (copystat), and cross-device shutil.move
    raise PermissionError (EPERM) when writing to /gcs artifact paths.
    """
    forbidden_re = re.compile(r"\bshutil\.(copy2|copy|copytree|move|copystat|copymode)\s*\(")
    agent_app = FOLDRUN_ROOT / "foldrun-agent" / "foldrun_app"
    checked = 0
    offenders: list[str] = []

    for py_file in sorted(agent_app.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        if "@dsl.component" not in text:
            continue
        checked += 1
        for m in forbidden_re.finditer(text):
            line_no = text.count("\n", 0, m.start()) + 1
            offenders.append(f"{py_file.relative_to(FOLDRUN_ROOT)}:{line_no}: {m.group(0)}")

    assert checked >= 5, f"Expected at least 5 @dsl.component files, found {checked}"
    assert not offenders, (
        "Use shutil.copyfile() instead of metadata-preserving shutil calls in KFP components "
        "(GCSFuse /gcs mounts reject utime/chmod under non-root containers):\n"
        + "\n".join(offenders)
    )
