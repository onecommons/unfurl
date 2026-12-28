"""Where the local GUI saves the variables and secrets it's given."""

import subprocess
from pathlib import Path
from typing import List, Literal

import pytest
from click.testing import CliRunner
from werkzeug.exceptions import HTTPException

from unfurl.__main__ import cli
from unfurl.localenv import LocalEnv
from unfurl.server.gui_variables import EnvVar
from unfurl.server.gui_variables.local_secrets import set_variables, yield_variables
from unfurl.server.serve import app

MARKER = "made-up-value"
KEY_FILE = f"-----BEGIN KEY-----\n{MARKER}\n-----END KEY-----\n"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["--home", "", "init", "--mono", "p"])
    assert result.exit_code == 0, result.output
    return tmp_path / "p"


@pytest.fixture
def clone(project: Path) -> Path:
    path = project.parent / "clone"
    subprocess.run(["git", "clone", "-q", str(project), str(path)], check=True)
    assert not (path / "local").exists() and not (path / "secrets").exists()
    return path


def variable(
    value: str = MARKER,
    key: str = "KEY",
    masked: bool = True,
    variable_type: Literal["env_var", "file"] = "env_var",
) -> EnvVar:
    return EnvVar(
        key=key,
        environment_scope="*",
        variable_type=variable_type,
        masked=masked,
        secret_value=value,
    )


def deleted() -> EnvVar:
    var = variable()
    var["_destroy"] = True
    return var


def save(project: Path, *env_vars: EnvVar) -> List[EnvVar]:
    set_variables(LocalEnv(str(project), homePath="", can_be_empty=True), list(env_vars))
    # read what was saved, not what's in memory
    return list(yield_variables(LocalEnv(str(project), homePath="", can_be_empty=True)))


def saved_in(project: Path) -> List[str]:
    return sorted(
        str(path.relative_to(project))
        for path in project.rglob("*")
        if path.is_file() and ".git" not in path.parts and MARKER in path.read_text()
    )


def test_a_new_projects_first_secret(project: Path) -> None:
    (found,) = save(project, variable())
    assert saved_in(project) == ["secrets/secrets.yaml"]
    assert found["masked"] and found["value"] == MARKER


@pytest.mark.parametrize("variable_type", ["env_var", "file"])
def test_a_secret_that_gitlab_cannot_mask(
    project: Path, variable_type: Literal["env_var", "file"]
) -> None:
    var = variable(KEY_FILE, masked=False, variable_type=variable_type)
    save(project, var)  # a gui that doesn't send "sensitive"
    assert saved_in(project) == ["unfurl.yaml"]

    var["sensitive"] = True
    (found,) = save(project, var)
    assert saved_in(project) == ["secrets/secrets.yaml"]
    assert found["masked"] and found["value"] == KEY_FILE
    assert found["variable_type"] == variable_type

    assert save(project, deleted()) == []
    assert saved_in(project) == []


def test_a_variable_that_is_not_secret(project: Path) -> None:
    save(project, variable())
    var = variable(masked=False)
    var["sensitive"] = False
    (found,) = save(project, var)
    assert saved_in(project) == ["unfurl.yaml"]
    assert not found["masked"] and found["value"] == MARKER


def test_a_clone_gets_a_private_file(clone: Path) -> None:
    save(clone, variable(masked=False))
    assert not (clone / "local").exists()

    (found,) = save(clone, variable())
    assert saved_in(clone) == ["local/unfurl.yaml"]
    assert found["masked"] and found["value"] == MARKER
    assert (clone / "local" / "unfurl.yaml").stat().st_mode & 0o777 == 0o600
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=clone, check=True, capture_output=True, text=True
    )
    assert "local" not in status.stdout


def test_a_project_with_nowhere_private_refuses_secrets(clone: Path) -> None:
    config = clone / "unfurl.yaml"
    lines = config.read_text().splitlines(keepends=True)
    config.write_text("".join(line for line in lines if "?include" not in line))
    before = config.read_text()
    with app.test_request_context(), pytest.raises(HTTPException) as refused:
        save(clone, variable(key="PLAIN", masked=False), variable())
    response = refused.value.get_response()
    assert response.status_code == 400
    assert b"no private file" in response.get_data()
    assert config.read_text() == before
    assert not (clone / "local").exists()

    assert save(clone, deleted()) == []
    assert [v["key"] for v in save(clone, variable(masked=False))] == ["KEY"]
