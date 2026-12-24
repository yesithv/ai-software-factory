from __future__ import annotations

import json

import pytest

from app.config import PROJECT_ROOT, ConfigError
from app.schemas.project import ProjectConfig
from app.services.project_service import JsonProjectRegistry, load_projects_file


def write(tmp_path, projects):
    path = tmp_path / "projects.json"
    path.write_text(json.dumps({"projects": projects}), encoding="utf-8")
    return path


def valid(**overrides):
    data = {"slug": "demo", "name": "Demo", "repository": "octo/demo", "dev_branch": "dev", "stable_branch": "main",
            "stack": "python"}
    data.update(overrides)
    return data


def test_seed_file_registers_run_for_win_as_configuration_only():
    projects = load_projects_file(PROJECT_ROOT / "projects.json")
    run_for_win = next(project for project in projects if project.slug == "run-for-win")
    assert run_for_win.repository == "yesithv/lego-custom-character"
    assert run_for_win.dev_branch == "dev"
    assert run_for_win.stable_branch == "main"
    assert run_for_win.repository_url == "https://github.com/yesithv/lego-custom-character"


def test_registry_supports_multiple_projects(tmp_path):
    registry = JsonProjectRegistry(write(tmp_path, [valid(), valid(slug="other", repository="acme/api", stack="dotnet")]))
    assert [project.slug for project in registry.list()] == ["demo", "other"]
    assert registry.get("other").repository == "acme/api"
    assert registry.get("missing") is None
    assert registry.default().slug == "demo"


def test_missing_file_means_no_projects(tmp_path):
    registry = JsonProjectRegistry(tmp_path / "absent.json")
    assert registry.list() == []
    assert registry.default() is None


def test_rejects_duplicate_slugs(tmp_path):
    with pytest.raises(ConfigError, match="Duplicate"):
        load_projects_file(write(tmp_path, [valid(), valid()]))


@pytest.mark.parametrize(
    "overrides",
    [
        {"repository": "not-a-repo"},
        {"repository": "https://github.com/octo/demo"},
        {"slug": "Bad Slug"},
        {"dev_branch": "feature..x"},
        {"max_batch_size": 0},
        {"max_batch_size": 21},
        {"github_project_url": "https://evil.example.com/projects/1"},
    ],
)
def test_rejects_invalid_project_entries(tmp_path, overrides):
    with pytest.raises(ConfigError):
        load_projects_file(write(tmp_path, [valid(**overrides)]))


def test_rejects_malformed_json(tmp_path):
    path = tmp_path / "projects.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_projects_file(path)


def test_validation_messages_are_english():
    with pytest.raises(ValueError) as info:
        ProjectConfig.model_validate(valid(repository="nope"))
    assert "Use the format owner/repository" in str(info.value)
