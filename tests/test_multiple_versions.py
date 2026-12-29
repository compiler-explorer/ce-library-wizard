"""Several versions of a library go into one PR per repository."""
from __future__ import annotations

import subprocess
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from cli import main as cli_main
from core.git_operations import GitManager
from core.go_handler import GoModuleResolutionError
from core.versions import branch_versions, describe_versions, format_versions, summarise_versions

GO_ARGS = ["--lang", "go", "--lib", "example.com/mod", "--build-test", "no", "--ver"]


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


class FakeGoHandler:
    """Adds a line per version to a file in each repository, as the real handlers do"""

    suggest_library_id_static = staticmethod(lambda module: "mod")
    failing: set[str] = set()
    raising: set[str] = set()

    def __init__(self, infra_path, main_path, debug=False):
        self.infra_path, self.main_path = infra_path, main_path

    def add_library(self, config):
        self._add_line(self.infra_path, config.version)
        (self.infra_path / f"leftover-{config.version}").touch()
        if config.version in self.raising:
            raise RuntimeError(f"ce_install broke on {config.version}")
        (self.infra_path / f"leftover-{config.version}").unlink()
        return "mod"

    def update_go_properties(self, library_id, config):
        self._add_line(self.main_path, config.version)
        return config.version not in self.failing

    @staticmethod
    def _add_line(repo, version):
        lines = (repo / "file").read_text().splitlines()
        if version not in lines:
            (repo / "file").write_text("\n".join([*lines, version]) + "\n")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """Run the Go flow on two real repositories, recording pushes and PRs instead of making them"""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    for name in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{name}_NAME", "test")
        monkeypatch.setenv(f"GIT_{name}_EMAIL", "test@example.com")
    for name in ("main", "infra"):
        (tmp_path / name).mkdir()
        git(tmp_path / name, "init", "-q", "-b", "main")
        (tmp_path / name / "file").write_text("v0.9.0\n")
        git(tmp_path / name, "add", "-A")
        git(tmp_path / name, "commit", "-q", "-m", "start")

    def clone_repositories(self):
        self.main_repo_path, self.infra_repo_path = tmp_path / "main", tmp_path / "infra"
        return self.main_repo_path, self.infra_repo_path

    pull_requests = MagicMock(return_value="https://example.com/pr")
    monkeypatch.setattr(GitManager, "clone_repositories", clone_repositories)
    monkeypatch.setattr(GitManager, "uses_forks", False)
    monkeypatch.setattr(GitManager, "push_branch", MagicMock())
    monkeypatch.setattr(GitManager, "create_pull_request", pull_requests)
    monkeypatch.setattr(cli_main, "get_github_token_via_gh_cli", lambda: "fake-token")
    monkeypatch.setattr(cli_main, "resolve_go_module", lambda module, version: (module, None))
    monkeypatch.setattr(cli_main, "detect_import_path", lambda module, version: None)
    monkeypatch.setattr(cli_main, "GoHandler", FakeGoHandler)
    monkeypatch.setattr(FakeGoHandler, "failing", set())
    monkeypatch.setattr(FakeGoHandler, "raising", set())
    return tmp_path, pull_requests


def run(versions, *args, **kwargs):
    return CliRunner().invoke(cli_main.main, [*GO_ARGS, versions, *args], **kwargs)


def committed(repo):
    assert git(repo, "status", "--porcelain") == ""
    return git(repo, "show", "HEAD:file").split()


def test_all_versions_go_into_one_commit_and_pr_per_repository(repos):
    path, pull_requests = repos

    result = run("v1.0.0,v1.1.0,v1.2.0")

    assert result.exit_code == 0, result.output
    for name in ("main", "infra"):
        assert committed(path / name) == ["v0.9.0", "v1.0.0", "v1.1.0", "v1.2.0"]
        assert git(path / name, "rev-list", "--count", "main..HEAD").strip() == "1"
    assert pull_requests.call_count == 2
    for call in pull_requests.call_args_list:
        _, _, title, body = call.args
        assert title == "Add Go library mod v1.0.0, v1.1.0 and v1.2.0"
        assert "versions v1.0.0, v1.1.0 and v1.2.0 to Compiler Explorer" in body


def test_single_version_title_and_branch_are_unchanged(repos):
    _, pull_requests = repos

    assert run("v1.0.0").exit_code == 0

    _, branch, title, body = pull_requests.call_args.args
    assert branch == "add-go-mod-v1-0-0-main"
    assert title == "Add Go library mod v1.0.0"
    assert "version v1.0.0 to Compiler Explorer" in body


@pytest.mark.parametrize("kind", ["failing", "raising"])
def test_failed_version_is_left_out_and_exits_1(repos, monkeypatch, kind):
    path, pull_requests = repos
    monkeypatch.setattr(FakeGoHandler, kind, {"v1.1.0"})

    result = run("v1.0.0,v1.1.0,v1.2.0", input="\n")

    assert result.exit_code == 1
    assert "Go ahead with v1.0.0 and v1.2.0 only?" in result.output
    for name in ("main", "infra"):
        assert committed(path / name) == ["v0.9.0", "v1.0.0", "v1.2.0"]
        assert not list((path / name).glob("leftover-*"))
    assert pull_requests.call_args.args[2] == "Add Go library mod v1.0.0 and v1.2.0"


def test_declining_to_go_on_without_a_failed_version_opens_no_pr(repos, monkeypatch):
    _, pull_requests = repos
    monkeypatch.setattr(FakeGoHandler, "failing", {"v1.1.0"})

    result = run("v1.0.0,v1.1.0", input="n\n")

    assert result.exit_code == 1
    assert "Changes cancelled." in result.output
    assert "Error processing" not in result.output
    pull_requests.assert_not_called()


def test_yes_goes_on_without_asking(repos, monkeypatch):
    _, pull_requests = repos
    monkeypatch.setattr(FakeGoHandler, "failing", {"v1.1.0"})

    result = run("v1.0.0,v1.1.0", "-y")

    assert result.exit_code == 1
    assert "Go ahead" not in result.output
    assert pull_requests.call_count == 2


def test_nothing_is_opened_if_every_version_fails(repos, monkeypatch):
    _, pull_requests = repos
    monkeypatch.setattr(FakeGoHandler, "failing", {"v1.0.0", "v1.1.0"})

    assert run("v1.0.0,v1.1.0").exit_code == 1
    pull_requests.assert_not_called()


def test_existing_versions_are_not_mentioned_in_the_pr(repos):
    _, pull_requests = repos

    result = run("v0.9.0,v1.0.0")

    assert result.exit_code == 0
    assert "Already in Compiler Explorer: v0.9.0" in result.output
    assert pull_requests.call_args.args[2] == "Add Go library mod v1.0.0"


def test_only_existing_versions_opens_no_pr(repos):
    path, pull_requests = repos
    for name in ("main", "infra"):
        (path / name / "file").write_text("v0.9.0\nv1.0.0\n")
        git(path / name, "commit", "-qam", "more")

    assert run("v0.9.0,v1.0.0").exit_code == 0
    pull_requests.assert_not_called()


def test_dry_run_shows_every_version_and_commits_nothing(repos):
    path, pull_requests = repos

    result = run("v1.0.0,v1.1.0", "--dry-run")

    assert result.exit_code == 0
    assert "+v1.0.0" in result.output
    assert "+v1.1.0" in result.output
    assert git(path / "main", "rev-list", "--count", "main..HEAD").strip() == "0"
    pull_requests.assert_not_called()


def test_versions_in_different_go_modules_are_refused(repos, monkeypatch):
    _, pull_requests = repos
    monkeypatch.setattr(
        cli_main,
        "resolve_go_module",
        lambda module, version: (f"{module}/v2" if version.startswith("v2") else module, None),
    )

    result = run("v1.0.0,v2.0.0")

    assert result.exit_code == 1
    assert "example.com/mod/v2: v2.0.0" in result.output
    pull_requests.assert_not_called()


def test_missing_go_version_stops_before_changing_anything(repos, monkeypatch):
    _, pull_requests = repos

    def resolve(module, version):
        if version == "v9.9.9":
            raise GoModuleResolutionError("no such version v9.9.9")
        return module, None

    monkeypatch.setattr(cli_main, "resolve_go_module", resolve)

    result = run("v1.0.0,v9.9.9")

    assert result.exit_code == 1
    assert "no such version v9.9.9" in result.output
    pull_requests.assert_not_called()


# --- Wording ---


def test_version_lists():
    many = [f"1.{n}" for n in range(8)]
    assert format_versions(["1.0"], "v") == "v1.0"
    assert format_versions(["1.0", "1.1", "1.2"], "v") == "v1.0, v1.1 and v1.2"
    assert summarise_versions(many, "v") == "v1.0, v1.1, v1.2, v1.3 and 4 more versions"
    assert describe_versions(["1.0"]) == "version 1.0"
    assert describe_versions(["1.0", "1.1"]) == "versions 1.0 and 1.1"


def test_long_branch_names_are_shortened_but_stay_unique():
    many = [f"2026.{n}.0" for n in range(30)]
    assert branch_versions(["1.0", "1.1"]) == "1.0-1.1"
    assert len(branch_versions(many)) < 60
    assert branch_versions(many) != branch_versions([*many[:-1], "2027.0.0"])
