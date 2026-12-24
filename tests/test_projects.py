from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.config import PROJECT_ROOT, ConfigError
from app.db.database import Database
from app.db.projects import ProjectConflict, SqlProjectRepository
from app.domain.errors import InputError
from app.schemas.project import ProjectConfig
from app.services.project_service import form_errors, load_projects_file, slugify


def write(tmp_path, projects):
    path = tmp_path / "projects.json"
    path.write_text(json.dumps({"projects": projects}), encoding="utf-8")
    return path


def valid(**overrides):
    data = {"slug": "demo", "name": "Demo", "repository": "octo/demo", "dev_branch": "dev", "stable_branch": "main",
            "stack": "python"}
    data.update(overrides)
    return data


@pytest.fixture
def registry(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'factory.db').as_posix()}")
    db.init_schema()
    yield SqlProjectRepository(db)
    db.dispose()


def test_seed_file_registers_run_for_win_as_configuration_only():
    projects = load_projects_file(PROJECT_ROOT / "projects.json")
    run_for_win = next(project for project in projects if project.slug == "run-for-win")
    assert run_for_win.repository == "yesithv/lego-custom-character"
    assert run_for_win.dev_branch == "dev"
    assert run_for_win.stable_branch == "main"
    assert run_for_win.repository_url == "https://github.com/yesithv/lego-custom-character"


def test_missing_seed_file_means_no_projects(tmp_path):
    assert load_projects_file(tmp_path / "absent.json") == []


def test_rejects_duplicate_slugs_in_seed_file(tmp_path):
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


def test_registry_seeds_only_when_empty_and_supports_multiple_projects(registry):
    seed = [ProjectConfig(**valid()), ProjectConfig(**valid(slug="other", repository="acme/api", stack="dotnet"))]
    assert registry.seed(seed) == 2
    assert registry.seed([ProjectConfig(**valid(slug="third", repository="acme/third"))]) == 0
    assert [project.slug for project in registry.list()] == ["demo", "other"]
    assert registry.get("other").repository == "acme/api"
    assert registry.get("missing") is None
    assert registry.get(None) is None
    assert registry.default().slug == "demo"
    assert registry.count() == 2


def test_empty_registry_has_no_default(registry):
    assert registry.list() == []
    assert registry.default() is None


def test_create_rejects_duplicate_slug_and_repository_case_insensitively(registry):
    registry.create(ProjectConfig(**valid(repository="Octo/Demo")))
    with pytest.raises(ProjectConflict) as slug_conflict:
        registry.create(ProjectConfig(**valid(repository="octo/other")))
    assert slug_conflict.value.field == "slug"
    with pytest.raises(ProjectConflict) as repo_conflict:
        registry.create(ProjectConfig(**valid(slug="copy", repository="octo/demo")))
    assert repo_conflict.value.field == "repository"
    assert "already registered as the project Demo" in repo_conflict.value.message


def test_update_changes_fields_but_never_the_slug(registry):
    registry.create(ProjectConfig(**valid()))
    registry.create(ProjectConfig(**valid(slug="other", repository="acme/api")))
    updated = registry.update("demo", ProjectConfig(**valid(name="Renamed", dev_branch="develop", max_batch_size=9)))
    assert updated.name == "Renamed"
    stored = registry.get("demo")
    assert (stored.name, stored.dev_branch, stored.max_batch_size) == ("Renamed", "develop", 9)
    with pytest.raises(InputError, match="cannot be changed"):
        registry.update("demo", ProjectConfig(**valid(slug="renamed")))
    with pytest.raises(ProjectConflict) as conflict:
        registry.update("demo", ProjectConfig(**valid(repository="acme/api")))
    assert conflict.value.field == "repository"


@pytest.mark.parametrize(
    ("name", "slug"),
    [("Run For Win", "run-for-win"), ("  Café Ñandú  ", "cafe-nandu"), ("API v2.0!", "api-v2-0"), ("", "")],
)
def test_slugify(name, slug):
    assert slugify(name) == slug


def test_form_errors_are_english_and_keyed_by_field():
    with pytest.raises(ValidationError) as info:
        ProjectConfig.model_validate(valid(name="", repository="not a repo", max_batch_size=99))
    errors = form_errors(info.value)
    assert set(errors) >= {"name", "repository", "max_batch_size"}
    assert "owner/repository" in errors["repository"]
    assert not any(message.startswith("Value error") for message in errors.values())
