"""Which password Unfurl encrypts with. Compare booleans, so that a failure can't print a password."""

import os
from pathlib import Path
from typing import Dict, Iterator, List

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
