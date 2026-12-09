"""A template that reads a sensitive value renders a sensitive result."""

from pathlib import Path
from typing import TYPE_CHECKING, Dict, List

import pytest
import tosca

from unfurl.configurator import Configurator
from unfurl.eval import Ref, RefContext, _Tracker
from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.logs import is_sensitive, sensitive
from unfurl.merge import patch_dict
from unfurl.projectpaths import Folders
from unfurl.testing import runtime_test
from unfurl.tosca_plugins import expr
from unfurl.util import sensitive_str
from unfurl.yamlloader import make_vault_lib, make_yaml

if TYPE_CHECKING:
    from unfurl.job import ConfigTask

FAKE = "zq7fakepw9x"

PROJECT = """
apiVersion: unfurl/v1.0.0
kind: Project
ensembles:
  - file: ensemble.yaml
environments:
  defaults:
    secrets:
      vault_secrets: {default: pw}
"""
ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    +include: service_template.py
"""
SERVICE_TEMPLATE = """
import unfurl
import tosca
from tosca import Property
from unfurl.tosca_plugins import expr


class Creds(tosca.DataEntity):
    pw: str = Property(options=expr.sensitive)


class App(tosca.nodes.Root):
    app_pw: str = Property(options=expr.sensitive)


class Gl(tosca.nodes.Root):
    root_password: str = Property(options=expr.sensitive)
    creds: Creds
    secret_map: dict = Property(options=expr.sensitive)
    app: App
    plain: str
    script: str = tosca.Eval(SCRIPT)

    def configure(self):
        return unfurl.artifacts.ShellExecutable(
            file="", command="cat > /dev/null", shell=True, input=INPUT
        )


class Reader(tosca.nodes.Root):
    root_password: str = Property(options=expr.sensitive)
    plain: str

    def configure(self):
        # cached reads outside a template
        assert self.plain == self.plain and self.root_password == self.root_password
        return unfurl.artifacts.ShellExecutable(
            file="", command="cat > /dev/null", shell=True, input=self.plain
        )


pw = expr.get_env("TEST_FAKE_PW")
app = App(app_pw=pw)
gl = Gl(
    root_password=pw, creds=Creds(pw=pw), secret_map={"k": pw}, app=app, plain=PLAIN
)
reader = Reader(root_password=pw, plain=PLAIN)
"""

VARIANTS = {
    "Self": ("x = '{{ Self.root_password }}'", "self.script"),
    "if Self": (
        "{% if Self.root_password %}x = '{{ Self.root_password }}'{% endif %}",
        "self.script",
    ),
    "SELF": ("x = '{{ SELF.root_password }}'", "self.script"),
    "eval filter": ("x = '{{ \".::root_password\" | eval }}'", "self.script"),
    "datatype": ("x = '{{ Self.creds.pw }}'", "self.script"),
    "map": ("x = '{{ Self.secret_map.k }}'", "self.script"),
    "requirement": ("x = '{{ Self.app.app_pw }}'", "self.script"),
    "input template": (
        "''",
        "tosca.Eval(\"x = '{{ Self.root_password }}'\")",
    ),
}


def committed_files(project: Path) -> List[Path]:
    ignored = set(Folders.excluded_for_git()) | {".git", "service_template.py"}
    return [p for p in project.rglob("*") if p.is_file() and not ignored & set(p.parts)]


def write_project(
    project: Path, script: str, input_expr: str = "self.script", plain: str = "visible"
) -> None:
    if not (project / "ensemble.yaml").exists():  # keep the deployed status
        (project / "unfurl.yaml").write_text(PROJECT)
        (project / "ensemble.yaml").write_text(ENSEMBLE)
    (project / "service_template.py").write_text(
        SERVICE_TEMPLATE.replace("SCRIPT", repr(script))
        .replace("INPUT", input_expr)
        .replace("PLAIN", repr(plain))
    )


def deploy(project: Path, **options: object) -> Dict[str, "ConfigTask"]:
    manifest = LocalEnv(
        str(project / "ensemble.yaml"),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
    ).get_manifest()
    job = Runner(manifest).run(JobOptions(skip_local_install=True, **options))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    tasks = {task.target.name: task for task in job.workDone.values()}
    for task in tasks.values():
        assert task.result and task.result.success, task.result
    return tasks


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.setenv("TEST_FAKE_PW", FAKE)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("variant", list(VARIANTS))
def test_template_reading_sensitive_value_is_vaulted(
    variant: str, project: Path
) -> None:
    write_project(project, *VARIANTS[variant])
    assert "gl" in deploy(project)

    (change,) = (project / "changes").rglob("*.yaml")
    record = change.read_text()
    gl_record = record[record.index("target: :::gl") :]
    assert "input: !vault" in gl_record, record
    found = [
        str(p)
        for p in committed_files(project)
        if FAKE in p.read_text(errors="replace")
    ]
    assert not found


def test_cached_reads_outside_templates_keep_digest_keys(project: Path) -> None:
    write_project(project, "x = '{{ Self.plain }}'")
    deploy(project)
    (change,) = (project / "changes").rglob("*.yaml")
    record = make_yaml(make_vault_lib("pw")).load(change.read_text())
    (reader,) = [c for c in record["changes"] if c["target"] == ":::reader"]
    # what 5ffab837 records
    assert reader["digestKeys"] == "command,shell,keeplines,input,:::reader::plain"
    assert "digestSecretKeys" not in reader
    assert [d["ref"] for d in reader["dependencies"]] == [
        ":::reader::plain",
        *(
            f":::reader::.artifacts::__primary_Standard_configure::{name}"
            for name in ("command", "shell", "keeplines", "input")
        ),
    ]


TEMPLATE = "x = '{{ Self.root_password }}'; y = '{{ Self.plain }}'"


@pytest.mark.parametrize(
    "change,reruns",
    [
        ("nothing", False),
        ("script text", True),
        ("plain value", True),
        ("secret", False),  # a secret isn't digested
    ],
)
def test_template_with_secret_reruns_when_its_text_changes(
    change: str, reruns: bool, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_project(project, TEMPLATE)
    assert "gl" in deploy(project)
    assert "gl" not in deploy(project)
    if change == "script text":
        write_project(project, TEMPLATE.replace("x = ", "z = "))
    elif change == "plain value":
        write_project(project, TEMPLATE, plain="changed")
    elif change == "secret":
        monkeypatch.setenv("TEST_FAKE_PW", FAKE + "rotated")
    assert ("gl" in deploy(project)) == reruns


@pytest.mark.parametrize("unmarked", [False, True], ids=["sensitive", "unmarked"])
@pytest.mark.parametrize("variant", ["Self", "SELF"])
def test_record_from_an_earlier_release_doesnt_rerun(
    variant: str, unmarked: bool, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_project(project, *VARIANTS[variant])
    with monkeypatch.context() as m:
        # what a release before the template's source was digested saves
        m.setattr(Configurator, "_digested_form", Configurator._redact_partly_sensitive)
        if unmarked:
            # and one before a template reading a cached secret was sensitive
            m.setattr(_Tracker, "rendering", property(lambda self: False))
        assert "gl" in deploy(project)
    assert "gl" not in deploy(project)


@pytest.mark.parametrize("variant", list(VARIANTS))
def test_status_saved_in_plain_text_is_vaulted_when_rerun(
    variant: str, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_project(project, *VARIANTS[variant])
    with monkeypatch.context() as m:
        # a release before a template reading a cached secret was sensitive
        m.setattr(_Tracker, "rendering", property(lambda self: False))
        deploy(project)
    assert "gl" in deploy(project, force=True, instance="gl")
    assert FAKE not in (project / "ensemble.yaml").read_text()


def test_patch_dict_replaces_a_value_that_became_sensitive() -> None:
    old = {"a": {"b": "secret", "c": ["secret", "x"]}, "d": "same"}
    new = {
        "a": {"b": sensitive_str("secret"), "c": [sensitive_str("secret"), "x"]},
        "d": "same",
    }
    patched = patch_dict(old, new)
    assert isinstance(patched["a"]["b"], sensitive)
    assert isinstance(patched["a"]["c"][0], sensitive)
    # a value loaded from the vault stays vaulted
    old = {"a": sensitive_str("secret")}
    assert isinstance(patch_dict(old, {"a": "secret"})["a"], sensitive)


class Creds(tosca.DataEntity):
    pw: str = tosca.Property(options=expr.sensitive)
    user: str = "visible"


class App(tosca.nodes.Root):
    app_pw: str = tosca.Property(options=expr.sensitive)


class Gl(tosca.nodes.Root):
    root_password: str = tosca.Property(options=expr.sensitive)
    creds: Creds
    app: App
    secret_map: dict = tosca.Property(options=expr.sensitive)

    Self_: str = tosca.Eval("x = '{{ Self.root_password }}'")
    if_Self: str = tosca.Eval(
        "{% if Self.root_password %}x = '{{ Self.root_password }}'{% endif %}"
    )
    SELF_: str = tosca.Eval("x = '{{ SELF.root_password }}'")
    requirement: str = tosca.Eval("x = '{{ Self.app.app_pw }}'")
    datatype_Self: str = tosca.Eval("x = '{{ Self.creds.pw }}'")
    datatype_SELF: str = tosca.Eval("x = '{{ SELF.creds.pw }}'")
    map_Self: str = tosca.Eval("x = '{{ Self.secret_map.k }}'")
    chained: str = tosca.Eval("y = '{{ SELF.SELF_ }}'")
    plain: str = "visible"
    plain_Self: str = tosca.Eval("x = '{{ Self.plain }}'")
    plain_SELF: str = tosca.Eval("x = '{{ SELF.plain }}'")
    user_Self: str = tosca.Eval("x = '{{ Self.creds.user }}'")
    user_SELF: str = tosca.Eval("x = '{{ SELF.creds.user }}'")
    whole_SELF: str = tosca.Eval("x = '{{ SELF.creds }}'")
    whole_Self: str = tosca.Eval("x = '{{ Self.creds }}'")
    whole_map: str = tosca.Eval("x = '{{ SELF.secret_map }}'")


class CachedSecretTopology(tosca.Namespace):
    app = App(app_pw=FAKE)
    gl = Gl(root_password=FAKE, creds=Creds(pw=FAKE), app=app, secret_map={"k": FAKE})


@pytest.mark.parametrize(
    "name,secret",
    [(name, False) for name in ["plain_Self", "plain_SELF", "user_Self", "user_SELF"]]
    + [
        (name, True)
        for name in [
            "Self_",
            "if_Self",
            "SELF_",
            "requirement",
            "datatype_Self",
            "datatype_SELF",
            "map_Self",
            "chained",
            "whole_SELF",
            "whole_Self",
            "whole_map",
        ]
    ],
)
def test_template_reading_resolved_sensitive_value_is_sensitive(
    name: str, secret: bool
) -> None:
    topology = runtime_test(CachedSecretTopology)
    gl = expr.get_instance(topology.gl)
    # resolve the secrets before the template reads them, as an earlier task would
    assert is_sensitive(gl.attributes["root_password"])
    assert is_sensitive(gl.attributes["creds"]["pw"])
    assert is_sensitive(gl.attributes["secret_map"])
    assert is_sensitive(topology.gl.root_password)
    assert is_sensitive(topology.gl.creds.pw)
    assert is_sensitive(topology.gl.app.app_pw)
    assert topology.gl.secret_map["k"] == FAKE
    gl.attributes["SELF_"]

    value = Ref(f".::{name}").resolve_one(RefContext(gl))
    assert (FAKE in value) == secret
    assert is_sensitive(value) == secret
