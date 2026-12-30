"""Saves that send back the text that exports show instead of secrets."""

import io
import json
import os
import pickle
from copy import deepcopy
from pathlib import Path
from typing import Any, List, Tuple
from urllib.error import URLError

import pytest
import requests
from click.testing import CliRunner
from flask import Response
from git import Repo

from tests.server_utils import (
    HOST,
    RERUN_ON_SERVER_ERROR,
    _terminate_process,
    delete_ensemble_in_process,
    set_up_deployment,
)
from tests.test_server_job_commits import ENSEMBLE
from unfurl.localenv import LocalEnv
from unfurl.logs import is_sensitive
from unfurl.server import endpoints, serve
from unfurl.server.redacted import Encrypter, RedactedValueError, restore_redacted
from unfurl.util import sensitive_dict, sensitive_str
from unfurl.yamlloader import (
    UndecryptedStr,
    UnfurlVaultLib,
    make_vault_lib,
    make_vault_lib_ex,
    make_yaml,
    yaml,
)

HIDDEN = "<<REDACTED>>"
A = {"name": "a", "password": "one"}
B = {"name": "b", "password": "two"}


@pytest.mark.parametrize(
    "value, saved, expected",
    [
        (HIDDEN, "secret", "secret"),
        (HIDDEN, 1234, 1234),
        (HIDDEN, {"key": "secret"}, {"key": "secret"}),
        ("new", "secret", "new"),
        ({"password": HIDDEN, "port": 2}, {"password": "secret", "port": 1}, {"password": "secret", "port": 2}),
        ({"a": {"b": HIDDEN}, "c": 1}, {"a": {"b": "secret", "d": 1}}, {"a": {"b": "secret"}, "c": 1}),
        ([HIDDEN, HIDDEN], ["one", "two"], ["one", "two"]),
        ([{**B, "password": HIDDEN}, {**A, "password": HIDDEN}], [A, B], [B, A]),
        ([{**B, "password": HIDDEN}, "new"], [A, B], [B, "new"]),
        (f"see {HIDDEN}", f"see {HIDDEN}", f"see {HIDDEN}"),
    ],
)
def test_the_saved_secret_is_kept(value: Any, saved: Any, expected: Any) -> None:
    assert restore_redacted(value, saved) == expected


@pytest.mark.parametrize(
    "value, saved",
    [
        ({"password": HIDDEN}, {"port": 1}),
        ({"password": HIDDEN}, "secret"),
        ([HIDDEN], ["one", "two"]),
        ([HIDDEN, "new"], ["one", "two"]),
        ([{"name": "c", "password": HIDDEN}], [A, B]),
        (f"postgres://user:{HIDDEN}@host", "postgres://user:secret@host"),
        ("<<REDACTED keys: a, b>>", {"a": 1, "b": 2}),
    ],
)
def test_a_secret_that_cannot_be_found_is_refused(value: Any, saved: Any) -> None:
    with pytest.raises(RedactedValueError):
        restore_redacted(value, saved)


def test_a_new_property_is_refused() -> None:
    with pytest.raises(RedactedValueError):
        restore_redacted(HIDDEN)


def _write(path: str, contents: dict) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.dump(contents, f)


def _mail(**properties: Any) -> dict:
    return {"type": "tosca.nodes.Root", "properties": properties}


def _patch(name: str, **properties: Any) -> dict:
    props = [{"name": key, "value": value} for key, value in properties.items()]
    return {"__typename": "ResourceTemplate", "name": name, "properties": props}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalEnv:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.chdir(tmp_path)
    instances = {"mail": _mail(host="old", password="secret", login={"user": "me", "password": "nested"})}
    _write(
        "unfurl.yaml",
        {
            "apiVersion": "unfurl/v1.0.0",
            "kind": "Project",
            "+?include": "local/unfurl.yaml",
            "environments": {"production": {"instances": instances, "connections": deepcopy(instances)}},
            "ensembles": [{"file": "dep/ensemble.yaml", "environment": "production"}],
        },
    )
    _write(
        "local/unfurl.yaml",
        {"environments": {"production": {"instances": {"mail": _mail(token="private")}}}},
    )
    Path(".gitignore").write_text("local\n")
    templates = {"app": _mail(size=1, password="secret")}
    blueprint = {"resource_templates": {"app": _mail(size=1, password="secret")}}
    _write(
        "dep/ensemble.yaml",
        {
            "apiVersion": "unfurl/v1.0.0",
            "kind": "Ensemble",
            "spec": {
                "service_template": {"topology_template": {"node_templates": templates}},
                "deployment_blueprints": {"small": blueprint},
            },
        },
    )
    repo = Repo.init(".", initial_branch="main")
    with repo.config_writer() as config:
        config.set_value("user", "name", "test")
        config.set_value("user", "email", "test@example.com")
    repo.git.add(".")
    repo.git.commit("-m", "start")
    return LocalEnv(str(tmp_path), "", can_be_empty=True)


def _save_environment(
    monkeypatch: pytest.MonkeyPatch, project: LocalEnv, section: str, *patches: dict
) -> Response:
    patch = {
        "__typename": "DeploymentEnvironment",
        "name": "production",
        section: {tpl["name"]: tpl for tpl in patches},
    }
    monkeypatch.setattr(endpoints, "_commit_and_push", _commit)
    return delete_ensemble_in_process(
        monkeypatch, ".", [], readonly_localenv=project, extra_patch=[patch], delete_files=False
    )[0]


def _commit(repo: Any, path: str, message: str, *args: Any, **kw: Any) -> None:
    repo.add_all(repo.working_dir)
    repo.commit(message)


def _load(path: str, *keys: str) -> Any:
    value = yaml.load(Path(path).read_text())
    for key in keys:
        value = value[key]
    return value


def _is_unchanged() -> bool:
    repo = Repo(".")
    return not repo.is_dirty(untracked_files=True) and repo.head.commit.message.strip() == "start"


@pytest.mark.parametrize("section", ["instances", "connections"])
def test_an_environment_keeps_its_secrets(
    project: LocalEnv, monkeypatch: pytest.MonkeyPatch, section: str
) -> None:
    login = {"user": "you", "password": HIDDEN}
    patch = _patch("mail", host="new", password=HIDDEN, login=login)
    res = _save_environment(monkeypatch, project, section, patch)
    assert res.status_code == 200, res.get_data(as_text=True)
    assert _load("unfurl.yaml", "environments", "production", section, "mail", "properties") == {
        "host": "new",
        "password": "secret",
        "login": {"user": "you", "password": "nested"},
    }


def test_a_secret_in_the_private_file_stays_there(
    project: LocalEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = _save_environment(monkeypatch, project, "instances", _patch("mail", token=HIDDEN, host="new"))
    assert res.status_code == 200, res.get_data(as_text=True)
    path = ("environments", "production", "instances", "mail", "properties")
    assert _load("unfurl.yaml", *path)["host"] == "new"
    assert "token" not in _load("unfurl.yaml", *path)
    assert _load("local/unfurl.yaml", *path) == {"token": "private"}


def test_a_refused_environment_save_changes_nothing(
    project: LocalEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches = [_patch("mail", host="refused"), _patch("copy", password=HIDDEN)]
    res = _save_environment(monkeypatch, project, "instances", *patches)
    assert res.status_code == 400
    message = res.get_data(as_text=True)
    assert "password" in message and "copy" in message
    assert _is_unchanged()

    # and the next save doesn't include any of it
    res = _save_environment(monkeypatch, project, "connections", _patch("mail", host="new"))
    assert res.status_code == 200, res.get_data(as_text=True)
    assert "refused" not in Path("unfurl.yaml").read_text()


def _save_ensemble(
    monkeypatch: pytest.MonkeyPatch, project: LocalEnv, patch: dict, create: str = "", **body: str
) -> Response:
    monkeypatch.setattr(endpoints, "_get_project_repo", lambda *args: None)
    monkeypatch.setattr(endpoints, "invalidate_cache", lambda *args: None)
    monkeypatch.setitem(serve.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.setitem(serve.app.config, "UNFURL_OPTIONS", {"home": ""})
    monkeypatch.setitem(serve.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.test")
    request = {"branch": "main", "patch": [patch], "deployment_path": create or "dep", "password": "a", **body}
    with serve.app.test_request_context():
        res = endpoints._patch_ensemble(request, bool(create), "remote", batched=project)
        return serve.app.make_response(res)


def _ensemble_patch(kind: str, name: str, **properties: Any) -> Tuple[dict, List[str]]:
    """The patch, and where the ensemble keeps the templates it changes."""
    tpl = _patch(name, **properties)
    if kind == "ResourceTemplate":
        return tpl, ["spec", "service_template", "topology_template", "node_templates"]
    patch = {"__typename": kind, "name": "small", "ResourceTemplate": {name: tpl}}
    return patch, ["spec", "deployment_blueprints", "small", "resource_templates"]


KINDS = ["ResourceTemplate", "DeploymentTemplate"]


@pytest.mark.parametrize("kind", KINDS)
def test_a_deployment_keeps_its_secrets(
    project: LocalEnv, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    patch, path = _ensemble_patch(kind, "app", size=2, password=HIDDEN)
    res = _save_ensemble(monkeypatch, project, patch)
    assert res.status_code == 200, res.get_data(as_text=True)
    saved = _load("dep/ensemble.yaml", *path, "app", "properties")
    assert saved == {"size": 2, "password": "secret"}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("create", ["", "new"])
def test_a_refused_deployment_save_changes_nothing(
    project: LocalEnv, monkeypatch: pytest.MonkeyPatch, kind: str, create: str
) -> None:
    patch, _ = _ensemble_patch(kind, "__mail-server", password=HIDDEN)
    res = _save_ensemble(monkeypatch, project, patch, create)
    assert res.status_code == 400
    message = res.get_data(as_text=True)
    assert "password" in message and "__mail-server" in message
    assert _is_unchanged()
    assert not Path("new").exists()
    assert not project._manifests  # exports would show what was refused


def _encrypt(value: str) -> str:
    vault = make_vault_lib("a test password")
    assert vault
    return vault.encrypt(value).decode()


def _undecrypted_yaml() -> Any:
    vault = UnfurlVaultLib(secrets=None)
    vault.skip_decode = True
    return make_yaml(vault)


@pytest.mark.parametrize("tag", ["!vault", "!vault-json", "!vault-binary"])
def test_an_undecrypted_value_is_saved_as_it_was(tag: str) -> None:
    text = "".join(f"  {line}\n" for line in _encrypt("1").splitlines())
    source = f"a: {tag} |\n{text}b: 1\n"
    doc = _undecrypted_yaml().load(source)
    assert doc["a"] == HIDDEN and str(doc["a"]) == HIDDEN
    for loaded in (doc, deepcopy(doc)):
        out = io.StringIO()
        _undecrypted_yaml().dump(loaded, out)
        assert out.getvalue() == source
    # other files don't get it
    out = io.StringIO()
    yaml.dump(doc, out)
    assert yaml.load(out.getvalue()) == {"a": HIDDEN, "b": 1}


def test_undecrypted_values_differ() -> None:
    a, b = (UndecryptedStr("!vault", _encrypt(value)) for value in "ab")
    assert a != b and a == HIDDEN == b
    assert pickle.loads(pickle.dumps(a)) == a
    # exports are cached, and shared
    (exported,) = serve._to_plain_types([a])
    assert type(exported) is str and exported == HIDDEN
    kept = restore_redacted({"password": HIDDEN}, {"password": a})
    assert isinstance(kept, dict) and kept["password"] is a
    with pytest.raises(RedactedValueError):
        restore_redacted([HIDDEN, "new"], [a, b])


def _encrypter(*secrets: Tuple[str, str]) -> Encrypter:
    return Encrypter(lambda: make_vault_lib_ex(list(secrets)) if secrets else None)


def _decrypt(value: Any, password: str = "a test password") -> Any:
    assert isinstance(value, UndecryptedStr)
    text = make_vault_lib(password).decrypt(value.encrypted).decode()
    return json.loads(text) if value.tag == "!vault-json" else text


SAVED = UndecryptedStr("!vault", _encrypt("old"))


@pytest.mark.parametrize("value", ["new", 5, {"a": 1}])
def test_a_new_value_is_encrypted_like_the_one_it_replaces(value: Any) -> None:
    # the password that decrypts the old value, even if it isn't the first
    encrypter = _encrypter(("mine", "another"), ("default", "a test password"))
    assert _decrypt(encrypter.encrypt_changed(value, SAVED)) == value
    changed = encrypter.encrypt_changed({"key": value, "b": 1}, {"key": SAVED, "b": 2})
    assert isinstance(changed, dict)
    assert _decrypt(changed["key"]) == value and changed["b"] == 1
    items = [{"name": "b", "key": value}, {"name": "a", "key": SAVED}, "plain"]
    changed = encrypter.encrypt_changed(items, [{"name": "a", "key": SAVED}])
    assert isinstance(changed, list)
    assert _decrypt(changed[0]["key"]) == value and changed[1:] == items[1:]


def test_a_new_value_replacing_a_decrypted_one_is_sensitive() -> None:
    for value in ("new", {"a": 1}, [1]):
        for saved in (sensitive_str("old"), sensitive_dict(a=2)):
            changed = _encrypter().encrypt_changed(value, saved)
            assert is_sensitive(changed) and changed == value


@pytest.mark.parametrize("value", [{"token": "new"}, {"concat": ["new", "er"]}])
def test_a_literal_that_looks_like_a_function_is_encrypted(value: Any) -> None:
    encrypter = _encrypter(("default", "a test password"))
    assert _decrypt(encrypter.encrypt_changed(value, SAVED)) == value


@pytest.mark.parametrize(
    "value",
    [SAVED, None, "", {"get_env": "A"}, {"eval": "$a", "vars": {"a": 1}}],
)
def test_a_value_without_a_secret_is_not_encrypted(value: Any) -> None:
    assert _encrypter().encrypt_changed(value, SAVED) is value


def test_a_new_value_is_refused_without_the_password() -> None:
    for secrets in ([], [("default", "another")], [("+%", "a test password")]):
        with pytest.raises(RedactedValueError):
            _encrypter(*secrets).encrypt_changed("new", SAVED)


def test_a_new_value_is_not_encrypted_with_the_merge_directive() -> None:
    vault = make_vault_lib("merge")
    assert vault
    saved = UndecryptedStr("!vault", vault.encrypt("old").decode())
    encrypter = _encrypter(("default", "a test password"), ("+%", "merge"))
    assert _decrypt(encrypter.encrypt_changed("new", saved)) == "new"


@pytest.mark.parametrize("reachable", [True, False])
def test_the_password_can_be_a_cloud_variable(
    project: LocalEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, reachable: bool
) -> None:
    url = "https://unfurl.test/api/v4/projects/1/variables?private_token=a-token"
    include = {"file": "${UNFURL_CLOUD_VARS_URL}", "merge": "maplist"}
    environment = {
        "variables": {"+?include": include},
        "secrets": {"vault_secrets": {"default": ""}},
    }
    _write("local/unfurl.yaml", {"environments": {"production": environment}})
    path = Path("dep/ensemble.yaml")
    text = path.read_text()
    old = "password: secret\n"
    assert text.count(old) == 2
    secret = "".join(f"{' ' * 14}{line}\n" for line in _encrypt("one").splitlines())
    path.write_text(text.replace(old, f"password: !vault |\n{secret}", 1))
    Repo(".").git.commit("-qam", "add a secret")
    head = Repo(".").head.commit
    requested: List[str] = []

    def urlopen(url: str) -> io.BytesIO:
        requested.append(url)
        if not reachable:
            raise URLError("unreachable")
        variable = {"key": "UNFURL_VAULT_DEFAULT_PASSWORD", "value": "a test password", "masked": True}
        return io.BytesIO(json.dumps([variable]).encode())

    loaded = LocalEnv(".", "", can_be_empty=True, overrides={"UNFURL_SKIP_VAULT_DECRYPT": True})
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    patch, keys = _ensemble_patch("ResourceTemplate", "app", password="a new value")
    res = _save_ensemble(monkeypatch, loaded, patch, cloud_vars_url=url, environment="production")
    assert url in requested
    assert "a-token" not in caplog.text + res.get_data(as_text=True)
    if not reachable:
        assert res.status_code == 400
        assert Repo(".").head.commit == head and not Repo(".").is_dirty()
        return
    assert res.status_code == 200, res.get_data(as_text=True)
    is_leaked = "a new value" in path.read_text()
    assert not is_leaked
    saved = make_yaml(make_vault_lib("a test password")).load(path.read_text())
    for key in keys:
        saved = saved[key]
    is_saved = saved["app"]["properties"]["password"] == "a new value"
    assert is_saved


def test_a_rejected_cloud_vars_url_is_logged_without_its_token(
    project: LocalEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    url = "https://example.test/api/v4/projects/1/variables?private_token=a-token"
    res = _save_ensemble(monkeypatch, project, _patch("app", size=2), cloud_vars_url=url)
    assert res.status_code == 400
    assert "rejecting cloud_vars_url" in caplog.text
    assert "a-token" not in caplog.text + res.get_data(as_text=True)


@pytest.mark.parametrize("sent", ["", HIDDEN, "a new value", "refused"])
@RERUN_ON_SERVER_ERROR
def test_a_server_saves_encrypted_values(sent: str) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        process, port, _ = set_up_deployment(runner, ENSEMBLE, None, "encrypted")
        try:
            path = Path("remote/ensemble/ensemble.yaml")
            size = " " * 12 + "size: small\n"
            secret = "".join(f"{' ' * 14}{line}\n" for line in _encrypt("one").splitlines())
            text = path.read_text()
            assert size in text
            path.write_text(text.replace(size, f"{size}{' ' * 12}key: !vault |\n{secret}"))
            if sent != "refused":
                config = _load("remote/unfurl.yaml")
                secrets = {"vault_secrets": {"default": "a test password"}}
                config["environments"] = {"defaults": {"secrets": secrets}}
                _write("remote/unfurl.yaml", config)
            repo = Repo("remote")
            repo.git.commit("-qam", "add a secret")
            repo.git.push("-q", os.path.abspath("remote.git"), "HEAD:main")

            patch = _patch("app", size="large", key=sent) if sent else _patch("other", size="large")
            res = requests.post(
                f"http://{HOST}:{port}/update_ensemble?auth_project=remote",
                json=dict(
                    branch="main",
                    latest_commit=repo.head.commit.hexsha,
                    deployment_path="ensemble",
                    patch=[{**patch, "type": "tosca:Root", "directives": []}],
                ),
            )
            if sent == "refused":
                assert res.status_code == 400, res.text
                assert 'property "key" of "app"' in res.json()["message"]
                assert repo.git.ls_remote("origin", "main").split()[0] == repo.head.commit.hexsha
                return
            assert res.status_code == 200, res.text
            saved = Repo("remote.git").git.show("main:ensemble/ensemble.yaml")
        finally:
            _terminate_process(process)
    assert HIDDEN not in saved
    is_new = sent == "a new value"
    is_same = secret in saved
    assert is_same != is_new and "a new value" not in saved
    ensemble = make_yaml(make_vault_lib("a test password")).load(saved)
    templates = ensemble["spec"]["service_template"]["topology_template"]["node_templates"]
    assert templates[patch["name"]]["properties"]["size"] == "large"
    is_kept = templates["app"]["properties"]["key"] == ("a new value" if is_new else "one")
    assert is_kept
