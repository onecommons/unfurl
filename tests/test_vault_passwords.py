"""Which password Unfurl encrypts with. Compare booleans, so that a failure can't print a password."""

import os
from pathlib import Path
from typing import Dict, Iterator, Tuple

import pytest
from click.testing import CliRunner
from git import Repo

from unfurl.__main__ import cli
from unfurl.localenv import LocalEnv
from unfurl.yamlloader import make_vault_lib_ex

SECRET = "a made-up secret"
# what `+%: merge` in vault_secrets looks like to code that reads it as a password
DIRECTIVE = {"+%": "merge"}

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        thing:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    done: {status: ok}
"""


def _run(*args: str) -> None:
    result = CliRunner().invoke(cli, ["--home", "", *args])
    assert result.exit_code == 0, result.output


@pytest.fixture(autouse=True)
def folder() -> Iterator[None]:
    with CliRunner().isolated_filesystem():
        yield


def _opens(text: str, passwords: Dict[str, str]) -> bool:
    try:
        return SECRET.encode() in make_vault_lib_ex(list(passwords.items())).decrypt(text)
    except Exception:
        return False


def _passwords(path: str) -> Dict[str, str]:
    vault = LocalEnv(path, "", can_be_empty=True).get_vault()
    assert vault
    return {vault_id: secret.bytes.decode() for vault_id, secret in vault.secrets if vault_id != "+%"}


def _commit_secret_file(ensemble: str) -> str:
    """Deploy an ensemble with a new secret file, and return what git has for it."""
    folder = Path(ensemble)
    (folder / "ensemble.yaml").write_text(ENSEMBLE)
    (folder / "secrets").mkdir(exist_ok=True)
    (folder / "secrets" / "extra.yaml").write_text(f"token: {SECRET}\n")
    _run("deploy", "--approve", "--commit", "--dirty=ok", ensemble)
    repo = Repo(folder, search_parent_directories=True)
    path = (folder / ".secrets" / "extra.yaml").resolve()
    relative = path.relative_to(Path(repo.working_dir).resolve())
    return repo.git.show(f"HEAD:{relative}") + "\n"


def test_a_merge_directive_is_not_used_to_encrypt() -> None:
    _run("init", "--mono", "p")
    vault = LocalEnv("p/ensemble", "").get_vault()
    assert vault
    committed = _commit_secret_file("p/ensemble")
    for text in (vault.encrypt(SECRET).decode(), committed):
        assert not _opens(text, DIRECTIVE)
        assert _opens(text, _passwords("p"))


def test_a_merge_directive_still_decrypts() -> None:
    """Unfurl used to encrypt with it."""
    _run("init", "--mono", "p")
    old = make_vault_lib_ex(list(DIRECTIVE.items())).encrypt(SECRET)
    vault = LocalEnv("p/ensemble", "").get_vault()
    assert vault and vault.decrypt(old) == SECRET.encode()


def test_a_merge_directive_alone_is_not_a_password(monkeypatch: pytest.MonkeyPatch) -> None:
    _run("init", "--mono", "--var", "vaultid", "empty", "--var", "VAULT_PASSWORD", "x", "p")
    private = Path("p", "local", "unfurl.yaml")
    private.write_text("\n".join(line for line in private.read_text().splitlines() if "empty:" not in line))
    assert not LocalEnv("p/ensemble", "").get_vault()


def _clone_into_project_with_password(*args: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Clone an ensemble to "one", and return the project's passwords and the ensemble's own."""
    _run("init", "--mono", "p")
    os.chdir("p")
    shared = _passwords("ensemble")
    _run("clone", *args, ".", "one")
    own = {i: password for i, password in _passwords("one").items() if i not in shared}
    return shared, own


def test_an_ensemble_encrypts_with_its_own_password() -> None:
    shared, own = _clone_into_project_with_password()
    assert (len(list(shared)), len(list(own))) == (1, 1)
    vault = LocalEnv("one", "").get_vault()
    assert vault
    for text in (vault.encrypt(SECRET).decode(), _commit_secret_file("one")):
        assert _opens(text, own)
        assert not _opens(text, shared)
    # it used to encrypt with the project's
    old = make_vault_lib_ex(list(shared.items())).encrypt(SECRET)
    assert vault.decrypt(old) == SECRET.encode()

    assert _opens(_commit_secret_file("ensemble"), shared)


def test_an_ensemble_can_be_read_in_another_project_with_its_own_password() -> None:
    _, own = _clone_into_project_with_password()
    committed = _commit_secret_file("one")
    os.chdir("..")
    _run("init", "--mono", "other")
    os.chdir("other")
    (password,) = own.values()
    _run("clone", "--var", "VAULT_PASSWORD", password, "../p/one", "copy")
    vault = LocalEnv("copy", "").get_vault()
    assert vault and SECRET.encode() in vault.decrypt(committed)


@pytest.mark.parametrize("option", ["--existing", "--ensemble-branch"])
def test_an_ensemble_in_the_project_s_repository_uses_its_password(option: str) -> None:
    shared, _ = _clone_into_project_with_password(option)
    assert _opens(_commit_secret_file("one"), shared)


def test_an_ensemble_whose_password_is_not_set_uses_the_project_s() -> None:
    shared, own = _clone_into_project_with_password()
    private = Path("one", "local", "unfurl.yaml")
    (password,) = own.values()
    text = private.read_text()
    is_found = password in text
    assert is_found
    lines = [line.split(": ")[0] + ":" if password in line else line for line in text.splitlines()]
    private.write_text("\n".join(lines))
    vault = LocalEnv("one", "").get_vault()
    assert vault
    encrypted = vault.encrypt(SECRET).decode()
    assert _opens(encrypted, shared)
    assert not _opens(encrypted, DIRECTIVE)


def test_a_project_encrypts_with_its_own_password_not_the_home_project_s() -> None:
    home = os.path.abspath("home")
    for args in (["home", "--init"], ["init", "--mono", "p"]):
        result = CliRunner().invoke(cli, ["--home", home, *args])
        assert result.exit_code == 0, result.output
    own = _passwords("p/ensemble")
    vault = LocalEnv("p/ensemble", home).get_vault()
    assert vault
    ids = [vault_id for vault_id, _ in vault.secrets if vault_id != "+%"]
    assert len(ids) == 2, "the home project has a password too"
    assert _opens(vault.encrypt(SECRET).decode(), own)
