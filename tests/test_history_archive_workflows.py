import json
from pathlib import Path

import pytest
import yaml

from scripts import archive_history as archive

ROOT = Path(__file__).resolve().parents[1]


def _workflow(name: str) -> dict:
    path = ROOT / ".github/workflows" / name
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_public_archive_only_trusts_main_pushes() -> None:
    workflow = _workflow("archive-history.yml")
    assert workflow["on"]["push"]["branches"] == ["main"]
    assert "pull_request" not in workflow["on"]
    assert workflow["permissions"]["contents"] == "read"
    job = workflow["jobs"]["archive"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["uses"] == "./.github/workflows/archive-history-reusable.yml"
    assert job["with"]["tooling_revision"] == "${{ github.sha }}"
    assert job["secrets"] == {
        "archive_app_private_key": "${{ secrets.HISTORY_ARCHIVE_APP_PRIVATE_KEY }}"
    }


def test_reusable_archive_pins_tooling_and_serializes_targets() -> None:
    workflow = _workflow("archive-history-reusable.yml")
    assert set(workflow["on"]) == {"workflow_call"}
    assert "permissions" not in workflow
    job = workflow["jobs"]["archive"]
    assert "if" not in job
    assert job["concurrency"]["cancel-in-progress"] == "false"
    steps = job["steps"]
    guard = steps[0]
    assert guard["name"] == "Validate archive source identity"
    assert "Murmansk-SeerWorkshop/IronsBot:main:refs/heads/main" in guard["run"]
    assert "Murmansk-SeerWorkshop/ironsbot-private:main:refs/heads/main" in guard["run"]
    private_details = (
        "Murmansk-SeerWorkshop/ironsbot-private:details:refs/heads/details"
    )
    assert private_details in guard["run"]
    assert "exit 1" in guard["run"]
    tooling = next(s for s in steps if s["name"] == "Checkout pinned archive tooling")
    assert tooling["with"]["ref"] == "${{ inputs.tooling_revision }}"
    target = next(s for s in steps if s["name"] == "Checkout cumulative archive")
    auth = next(s for s in steps if s.get("id") == "archive_app")
    assert steps.index(guard) < steps.index(auth) < steps.index(target)
    assert auth["if"] == "github.repository == 'Murmansk-SeerWorkshop/IronsBot'"
    assert auth["with"] == {
        "client-id": "${{ vars.HISTORY_ARCHIVE_APP_CLIENT_ID }}",
        "private-key": "${{ secrets.archive_app_private_key }}",
        "owner": "Murmansk-SeerWorkshop",
        "repositories": "IronsBot-History-Archive",
        "permission-contents": "write",
        "permission-workflows": "write",
    }
    assert "ssh-key" not in target["with"]
    assert target["with"]["token"] == (
        "${{ github.repository == 'Murmansk-SeerWorkshop/ironsbot-private' "
        "&& github.token || steps.archive_app.outputs.token }}"
    )
    assert target["with"]["fetch-depth"] == "0"
    assert target["with"]["repository"] == (
        "${{ github.repository == 'Murmansk-SeerWorkshop/IronsBot' && "
        "'Murmansk-SeerWorkshop/IronsBot-History-Archive' || "
        "'Murmansk-SeerWorkshop/ironsbot-private' }}"
    )
    append = next(s for s in steps if s["name"] == "Append verified source snapshot")
    assert append["shell"] == "bash"
    assert "set -euo pipefail" in append["run"]
    assert '--source-name "$SOURCE_NAME"' in append["run"]
    assert '--source-branch "$SOURCE_BRANCH"' in append["run"]
    assert "--attempts 3" in append["run"]
    assert "--force" not in append["run"]


def test_post_transfer_policy_rejects_old_and_mismatched_sources() -> None:
    for source, branch in (
        ("Murmansk5000/IronsBot", "main"),
        ("Murmansk5000/ironsbot-private", "details"),
        (archive.PUBLIC_NAME, "details"),
    ):
        with pytest.raises(ValueError):
            archive.policy_for(source, branch)


def test_archive_guard_executes_exact_allowlist() -> None:
    import os
    import shutil
    import subprocess

    guard = _workflow("archive-history-reusable.yml")["jobs"]["archive"]["steps"][0][
        "run"
    ]
    cases = [
        ("Murmansk-SeerWorkshop/IronsBot", "main", "refs/heads/main", True),
        ("Murmansk-SeerWorkshop/ironsbot-private", "main", "refs/heads/main", True),
        (
            "Murmansk-SeerWorkshop/ironsbot-private",
            "details",
            "refs/heads/details",
            True,
        ),
        ("Murmansk5000/IronsBot", "main", "refs/heads/main", False),
        ("Murmansk-SeerWorkshop/IronsBot", "details", "refs/heads/details", False),
        ("Murmansk-SeerWorkshop/ironsbot-private", "main", "refs/heads/details", False),
        ("Murmansk-SeerWorkshop/IronsBot-extra", "main", "refs/heads/main", False),
        (
            "Murmansk-SeerWorkshop/ironsbot-private",
            "details",
            "refs/pull/1/merge",
            False,
        ),
    ]
    git = shutil.which("git")
    assert git is not None
    bash = (
        str(Path(git).parent.parent / "bin" / "bash.exe") if os.name == "nt" else "bash"
    )
    for repository, branch, ref, allowed in cases:
        env = os.environ | {
            "SOURCE_REPOSITORY": repository,
            "SOURCE_BRANCH": branch,
            "SOURCE_REF": ref,
        }
        result = subprocess.run(
            [bash, "-c", guard], env=env, capture_output=True, check=False
        )
        assert (result.returncode == 0) is allowed, (repository, branch, ref)


def test_renamed_provenance_does_not_suppress_new_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = archive.provenance(archive.PUBLIC_NAME, "main", "a" * 40, "b" * 40)
    old = expected | {
        "source_repo": "Murmansk5000/IronsBot",
        "target_repo": "Murmansk5000/IronsBot-History-Archive",
    }
    monkeypatch.setattr(
        archive,
        "git",
        lambda _repo, *_args: archive.PROVENANCE_PREFIX + json.dumps(old),
    )
    assert not archive.is_archived(ROOT, "HEAD", expected)
