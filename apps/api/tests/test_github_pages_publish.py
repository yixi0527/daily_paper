import json
import subprocess
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest


@pytest.fixture()
def publisher(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    spec = spec_from_file_location("pages_publisher_test", root / "scripts/publish_github_pages.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "RUNTIME", tmp_path / "runtime")
    module.RUNTIME.mkdir()
    return module


def test_incomplete_article_cannot_bypass_the_metadata_gate(publisher, tmp_path):
    target = tmp_path / "assets"
    target.mkdir()
    (target / "index.json").write_text(json.dumps({"articles": [{
        "article_key": "doi:10.1000/test", "title_zh": None,
        "abstract": None, "snippet": None, "abstract_zh": None,
    }]}), encoding="utf-8")
    (target / "metadata.json").write_text(json.dumps({
        "article_count": 1, "translations": {"pending_articles": 0},
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete translations"):
        publisher.validate(target)


def test_failed_migration_resumes_the_saved_run_without_retranslation(publisher, monkeypatch):
    module = publisher
    state = {"status": "published", "run_id": "prepared-batch"}
    (module.RUNTIME / "state.json").write_text(json.dumps(state), encoding="utf-8")
    module.save({
        "provider": "github-pages", "published": False, "commit_sha": "prepared-commit",
        "workflow_run_id": "42", "run_id": "prepared-batch", "stage": "deployment",
    })
    monkeypatch.setattr(module, "validate", lambda target: {})
    watches = []
    fail = True
    recorded = []
    watch_succeeded = False

    def run(arguments, *, capture=False, **kwargs):
        nonlocal watch_succeeded
        if arguments[1:3] == ["rev-parse", "HEAD"]:
            return "prepared-commit\n"
        if arguments[1] == "api":
            return json.dumps({"html_url": "https://example.test/papers/"})
        if arguments[1:3] == ["run", "watch"]:
            watches.append(arguments[3])
            if fail:
                raise subprocess.CalledProcessError(1, arguments)
            watch_succeeded = True
        if arguments[1:3] == ["run", "list"]:
            pytest.fail("An existing deployment must be resumed without creating another run")
        if arguments[1:3] == ["run", "view"]:
            return json.dumps({
                "headSha": "prepared-commit", "attempt": 1,
                "status": "completed" if watch_succeeded else "in_progress",
                "conclusion": "success" if watch_succeeded else None,
            })
        if arguments[-1] == "publication":
            recorded.append(json.loads(kwargs["input"]))
        return ""

    monkeypatch.setattr(module, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        module.publish()
    failed = json.loads((module.RUNTIME / "publication.json").read_text(encoding="utf-8"))
    assert failed["published"] is False
    assert "CalledProcessError" in failed["error"]
    assert failed["workflow_run_id"] == "42"
    assert json.loads((module.RUNTIME / "state.json").read_text(encoding="utf-8")) == state
    fail = False
    module.publish()
    assert watches == ["42", "42"]
    assert recorded[0]["published"] is True
    assert recorded[0]["commit_sha"] == "prepared-commit"


@pytest.mark.parametrize(
    ("logs", "retry_count", "expected_reruns"),
    [
        ('Artifact github-pages has been successfully uploaded!\nNo artifacts named "github-pages" were found', 0, 1),
        ('Artifact github-pages has been successfully uploaded!\nNo artifacts named "github-pages" were found', 3, 0),
        ('npm ci failed with exit code 1', 0, 0),
        ('No artifacts named "github-pages" were found', 0, 0),
    ],
)
def test_failed_deployment_retains_logs_and_only_retries_confirmed_visibility_failure(
    publisher, monkeypatch, logs, retry_count, expected_reruns
):
    receipt = {"workflow_run_id": "42", "deployment_retry_count": retry_count}
    reruns = []
    succeeded = False

    def run(arguments, *, capture=False, **kwargs):
        nonlocal succeeded
        if "--log" in arguments:
            return logs
        if arguments[1:3] == ["run", "rerun"]:
            reruns.append(arguments[3])
            succeeded = True
        if arguments[1:3] == ["run", "watch"] and not succeeded:
            raise subprocess.CalledProcessError(1, arguments)
        if arguments[1:3] == ["run", "view"]:
            return json.dumps({
                "headSha": "prepared-commit", "status": "completed",
                "conclusion": "success" if succeeded else "failure",
                "attempt": 2 if succeeded else 1,
            })
        return ""

    monkeypatch.setattr(publisher, "run", run)
    if expected_reruns:
        deployed = publisher.watch_deployment(receipt, "prepared-commit")
        assert deployed["conclusion"] == "success"
    else:
        with pytest.raises(subprocess.CalledProcessError):
            publisher.watch_deployment(receipt, "prepared-commit")
    assert reruns == ["42"] * expected_reruns
    assert receipt["deployment_retry_count"] == retry_count + expected_reruns
    assert Path(receipt["failure_log"]).read_text(encoding="utf-8") == logs


def test_completed_run_is_recorded_without_restarting_the_workflow(publisher, monkeypatch):
    def run(arguments, **kwargs):
        assert arguments[1:3] == ["run", "view"]
        return json.dumps({"headSha": "prepared-commit", "status": "completed", "conclusion": "success", "attempt": 2})

    monkeypatch.setattr(publisher, "run", run)
    result = publisher.watch_deployment({"workflow_run_id": "42"}, "prepared-commit")
    assert result["conclusion"] == "success"
