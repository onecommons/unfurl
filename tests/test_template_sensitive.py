"""A template that reads a sensitive value renders a sensitive result."""

import copy
import json
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List

import pytest
import tosca
from click.testing import CliRunner
from ruamel.yaml.comments import CommentedMap

from unfurl.__main__ import cli
from unfurl.configurator import Configurator
from unfurl.eval import Ref, RefContext, SafeRefContext, _Tracker, map_value
from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.logs import is_sensitive, sensitive
from unfurl.merge import diff_dicts, merge_dicts, patch_dict, restore_includes
from unfurl.projectpaths import Folders
from unfurl.result import ResultsItem, ResultsMap
from unfurl.runtime import NodeInstance
from unfurl.testing import runtime_test
from unfurl.tosca_plugins import expr
from unfurl.support import apply_template
from unfurl.util import UnfurlError, sensitive_str
from unfurl.yamlloader import YamlConfig, make_vault_lib, make_yaml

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
    # saved as a literal block, which reloads as a ruamel ScalarString
    "multi-line": (
        "a = 1\n{% if Self.root_password %}\nx = '{{ Self.root_password }}'\n{% endif %}\n",
        "self.script",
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


@pytest.mark.parametrize("rotated", [False, True], ids=["same", "rotated"])
@pytest.mark.parametrize("variant", list(VARIANTS))
def test_status_saved_in_plain_text_is_vaulted_when_rerun(
    variant: str, rotated: bool, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_project(project, *VARIANTS[variant])
    with monkeypatch.context() as m:
        # a release before a template reading a cached secret was sensitive
        m.setattr(_Tracker, "rendering", property(lambda self: False))
        deploy(project)
    if rotated:
        monkeypatch.setenv("TEST_FAKE_PW", "rotated" + FAKE)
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


SETTER_TEMPLATE = """
import unfurl
import tosca
from unfurl.tosca_plugins import expr


class Setter(tosca.nodes.Root):
    pw: str = tosca.Attribute(OPTIONS)

    def configure(self):
        return unfurl.artifacts.ShellExecutable(
            file="",
            command="printenv TEST_FAKE_PW",
            shell=True,
            resultTemplate=RESULT,
        )


setter = Setter()
"""


@pytest.mark.parametrize("how", ["schema", "quoted", "filter"])
def test_attribute_saved_in_plain_text_is_vaulted_when_set_again(
    how: str, project: Path
) -> None:
    (project / "unfurl.yaml").write_text(PROJECT)
    (project / "ensemble.yaml").write_text(ENSEMBLE)
    template = project / "service_template.py"
    options, filter = (
        ("", "| sensitive") if how == "filter" else ("options=expr.sensitive", "")
    )
    # a template string's output is parsed as YAML, so a quoted value loads as a ruamel ScalarString
    result = (
        """'attributes:\\n  pw: "{{ stdout | trim }}"'"""
        if how == "quoted"
        else """{"attributes": {"pw": "{{ stdout | trim FILTER }}"}}"""
    )
    setter = SETTER_TEMPLATE.replace("RESULT", result)
    if how != "filter":
        # a release before the attribute was sensitive saves it in plain text
        template.write_text(setter.replace("OPTIONS", "").replace("FILTER", ""))
        assert "setter" in deploy(project)
    else:
        template.write_text(setter.replace("OPTIONS", "").replace("FILTER", filter))
        assert "setter" in deploy(project)
        # as a release that dropped the filter's mark would have saved it
        yaml = make_yaml(make_vault_lib("pw"))
        doc = yaml.load((project / "ensemble.yaml").read_text())
        doc["status"]["instances"]["setter"]["attributes"]["pw"] = FAKE
        with open(project / "ensemble.yaml", "w") as f:
            yaml.dump(doc, f)
    earlier = set(committed_files(project))
    template.write_text(setter.replace("OPTIONS", options).replace("FILTER", filter))
    assert "setter" in deploy(project, force=True, instance="setter")
    found = [
        str(p)
        for p in committed_files(project)
        if (p not in earlier or p.name == "ensemble.yaml") and FAKE in p.read_text()
    ]
    assert not found


def test_patch_dict_keeps_sensitive_over_a_quoted_scalar() -> None:
    doc = make_yaml().load(
        "a: 'secret'\nb: |\n  multi\n  line\nc: |\n  old\n  secret\nd:\n  e: \"x\"\n"
    )
    patch_dict(
        doc,
        {
            "a": sensitive_str("secret"),
            "b": sensitive_str("multi\nline\n"),
            "c": sensitive_str("rotated\nsecret\n"),
            "d": {"e": sensitive_str("y")},
        },
    )
    assert all(isinstance(doc[key], sensitive) for key in "abc")
    assert isinstance(doc["d"]["e"], sensitive)
    assert list(doc) == ["a", "b", "c", "d"]


def test_results_item_that_became_sensitive_has_a_diff() -> None:
    results = ResultsMap({"k": "secret", "same": "x"}, RefContext(NodeInstance("n")))
    results["k"] = sensitive_str("secret")
    results["same"] = "x"
    assert results._attributes["k"].has_diff()
    assert not results._attributes["same"].has_diff()
    # read as sensitive (e.g. its schema is), not set: not a change
    assert not ResultsItem(sensitive_str("secret"), "secret").has_diff()
    # reloaded as plain text or redacted: not a change
    assert not ResultsItem("secret", sensitive_str("secret")).has_diff()
    diff = ResultsItem({"k": sensitive_str("secret")}, {"k": "secret"}).get_diff()
    assert isinstance(diff["k"], sensitive)
    assert ResultsItem({"k": "secret"}, {"k": sensitive_str("secret")}).get_diff() == {}


def test_setting_an_equal_sensitive_value_replaces_it() -> None:
    results = ResultsMap({"k": "secret"}, RefContext(NodeInstance("n")))
    results["k"]
    results["k"] = sensitive_str("secret")
    assert isinstance(results["k"], sensitive)
    results["k"] = "secret"
    assert isinstance(results["k"], sensitive)


def test_diff_dicts_includes_a_value_that_became_sensitive() -> None:
    old = {"a": {"b": "secret"}, "c": "x"}
    new = {"a": {"b": sensitive_str("secret")}, "c": "x"}
    assert diff_dicts(old, new) == {}  # the default, which restore_includes uses
    diff = diff_dicts(old, new, became_sensitive=True)
    assert isinstance(diff["a"]["b"], sensitive)
    assert diff_dicts(new, old, became_sensitive=True) == {}


def test_restore_includes_doesnt_override_an_included_value_that_became_sensitive(
    tmp_path: Path,
) -> None:
    (tmp_path / "main.yaml").write_text(
        "templates:\n  base:\n    password: secret\n    other: x\n"
        "config:\n  +/templates/base:\n  extra: 1\n"
    )
    config = YamlConfig(path=str(tmp_path / "main.yaml"))
    changed = copy.deepcopy(config.expanded)
    assert changed["config"]["password"] == "secret"
    changed["config"]["password"] = sensitive_str("secret")
    restore_includes(config.includes, config.config, changed, cls=CommentedMap)
    # the value still comes from the template, so an edit to the template isn't shadowed
    assert changed["config"] == {"extra": 1, "+/templates/base": None}


def test_merge_lists_keeps_the_sensitive_copy() -> None:
    merged = merge_dicts({"l": ["secret", "x"]}, {"l": [sensitive_str("secret")]})
    assert merged["l"] == ["secret", "x"]
    assert isinstance(merged["l"][0], sensitive)
    merged = merge_dicts({"l": [sensitive_str("secret")]}, {"l": ["secret"]})
    assert isinstance(merged["l"][0], sensitive)


OUTPUTS_TEMPLATE = """
import unfurl
import tosca
from tosca import Property
from unfurl.tosca_plugins import expr


class Gl(tosca.nodes.Root):
    plain: str
    outputsTemplate: str = Property(
        default=tosca.Eval("{%- set m = stdout | trim -%}EDIT{{ {'tok': m} }}"),
        options=expr.sensitive,
    )

    def configure(self):
        return unfurl.artifacts.ShellExecutable(
            file="",
            command="echo t0k",
            shell=True,
            input=tosca.Eval("{{ SELF.plain }}"),
            outputsTemplate=self.outputsTemplate,
        )


gl = Gl(plain=PLAIN)
"""


@pytest.mark.parametrize(
    "change,reruns",
    [("nothing", False), ("input", True), ("outputsTemplate", True)],
)
def test_sensitive_outputs_template_isnt_rendered_to_check_digest(
    change: str, reruns: bool, project: Path
) -> None:
    (project / "unfurl.yaml").write_text(PROJECT)
    (project / "ensemble.yaml").write_text(ENSEMBLE)
    template = project / "service_template.py"
    template.write_text(OUTPUTS_TEMPLATE.replace("PLAIN", "'v1'").replace("EDIT", ""))
    assert "gl" in deploy(project)
    if change == "input":
        template.write_text(
            OUTPUTS_TEMPLATE.replace("PLAIN", "'v2'").replace("EDIT", "")
        )
    elif change == "outputsTemplate":
        template.write_text(
            OUTPUTS_TEMPLATE.replace("PLAIN", "'v1'").replace("EDIT", "{# edited #}")
        )
    # rendering the outputsTemplate before the task runs fails: stdout is undefined
    assert ("gl" in deploy(project)) == reruns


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


def fresh_context_node() -> NodeInstance:
    return NodeInstance(
        "t",
        attributes=dict(
            s=sensitive_str(FAKE), smap={"a": sensitive_str(FAKE)}, plain="visible"
        ),
    )


@pytest.mark.parametrize(
    "template",
    [
        "pre-{{ SELF.s }}",
        "{{ SELF.s | b64encode }}",
        "{{ SELF.smap | to_json }}",
        "{{ SELF.smap | to_yaml }}",
        "{{ SELF.s }}",
    ],
)
def test_template_with_a_fresh_context_is_sensitive(template: str) -> None:
    node = fresh_context_node()
    ctx = RefContext(node)
    # SELF's reads record on the attributes' tracker, not this context's
    assert ctx.referenced is not node.attributes.context.referenced
    assert is_sensitive(map_value(template, ctx))
    assert is_sensitive(apply_template(template, RefContext(node)))
    # the window covers only one render
    plain = apply_template("pre-{{ SELF.plain }}", ctx)
    assert plain == "pre-visible" and not is_sensitive(plain)


def test_datatype_field_via_Self_with_a_fresh_context_is_sensitive() -> None:
    topology = runtime_test(CachedSecretTopology)
    gl = expr.get_instance(topology.gl)
    value = apply_template("pre-{{ Self.creds.pw }}", RefContext(gl))
    assert value == f"pre-{FAKE}" and is_sensitive(value)
    plain = apply_template("pre-{{ Self.creds.user }}", RefContext(gl))
    assert plain == "pre-visible" and not is_sensitive(plain)


def test_template_with_a_fresh_safe_context_is_sensitive() -> None:
    node = fresh_context_node()
    assert is_sensitive(apply_template("pre-{{ SELF.s }}", SafeRefContext(node)))
    plain = apply_template("pre-{{ SELF.plain }}", SafeRefContext(node))
    assert plain == "pre-visible" and not is_sensitive(plain)


@pytest.mark.parametrize("path", ["sensitive", "plain", "error", "nested"])
def test_fresh_context_render_stops_the_attributes_tracker(path: str) -> None:
    node = fresh_context_node()
    tracker = node.attributes.context.referenced
    ctx = RefContext(node, vars=dict(inner="pre-{{ SELF.s }}"))
    if path == "sensitive":
        assert is_sensitive(apply_template("pre-{{ SELF.s }}", ctx))
    elif path == "plain":
        assert apply_template("pre-{{ SELF.plain }}", ctx) == "pre-visible"
    elif path == "error":
        with pytest.raises(UnfurlError):
            apply_template("{{ SELF.s | no_such_filter }}", ctx)
    else:
        # renders "inner" inside the outer render
        assert is_sensitive(apply_template("{{ inner | eval }}-x", ctx))
    assert not tracker.rendering
    count = len(tracker.referenced)
    assert node.attributes["s"] == FAKE
    assert len(tracker.referenced) == count


def test_attributes_context_starts_its_tracker_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = fresh_context_node()
    ctx = node.attributes.context
    tracker = ctx.referenced
    starts: List[int] = []
    start = tracker.start

    def counting_start() -> int:
        starts.append(1)
        return start()

    monkeypatch.setattr(tracker, "start", counting_start)
    assert is_sensitive(apply_template("pre-{{ SELF.s }}", ctx))
    assert starts == [1]
    assert not tracker.rendering


def test_template_without_an_instance_renders() -> None:
    topology = runtime_test(CachedSecretTopology)
    gl = expr.get_instance(topology.gl)
    ctx = RefContext(gl.template, vars=dict(x="visible"))
    assert apply_template("pre-{{ x }}", ctx) == "pre-visible"


def test_run_query_of_a_transformed_secret_is_sensitive(project: Path) -> None:
    write_project(project, "x = '{{ Self.plain }}'")
    deploy(project)
    manifest = LocalEnv(
        str(project / "ensemble.yaml"),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
    ).get_manifest()
    job = Runner(manifest).run(JobOptions(skip_local_install=True))
    assert job
    gl = "('::gl' | eval).attributes"
    value = job.run_query(f"pre-{{{{ {gl}.root_password }}}}")
    assert value == f"pre-{FAKE}" and is_sensitive(value)
    encoded = job.run_query(f"{{{{ {gl}.root_password | b64encode }}}}")
    assert is_sensitive(encoded)
    plain = job.run_query(f"pre-{{{{ {gl}.plain }}}}")
    assert plain == "pre-visible" and not is_sensitive(plain)


GL_ATTRIBUTES = "('::gl' | eval).attributes"
SECRET_QUERIES = {
    "::gl::root_password": sensitive.redacted_str,
    f"pre-{{{{ {GL_ATTRIBUTES}.root_password }}}}": sensitive.redacted_str,
    "::gl::secret_map": sensitive.redacted_str,
    "::gl::secret_map::k": sensitive.redacted_str,
    "::*::root_password": [sensitive.redacted_str] * 2,
    "::gl::creds": {"pw": sensitive.redacted_str},
}
LITERAL = "zq7literalpw4"


def run_cli(*args: str) -> str:
    result = CliRunner(mix_stderr=False).invoke(cli, ["--home", "", *args])
    assert not result.exception, "".join(
        traceback.format_exception(result.exception)
    )
    assert result.exit_code == 0, result.stderr
    if "--dangerously-show-secrets" not in args:
        assert FAKE not in result.stderr
    return result.stdout


def files_with_secret(project: Path, secret: str = FAKE) -> List[str]:
    return [
        str(p)
        for p in project.rglob("*")
        if p.is_file()
        and p.name != "service_template.py"
        and "__pycache__" not in p.parts
        and secret in p.read_text(errors="replace")
    ]


def test_cli_query_redacts_secrets(project: Path) -> None:
    write_project(project, "x = '{{ Self.plain }}'")
    run_cli("deploy", "--skip-local-install", "--approve")
    assert not files_with_secret(project)
    for query, redacted in SECRET_QUERIES.items():
        for command in ("deploy", "status"):
            output = run_cli(command, "--query", query)
            assert FAKE not in output and sensitive.redacted_str in output, query
        output = run_cli("deploy", "--output", "json", "--query", query)
        assert json.loads(output)["result"] == redacted, query

        for command in ("deploy", "status"):
            output = run_cli(command, "--query", query, "--dangerously-show-secrets")
            assert FAKE in output, query
        output = run_cli(
            "deploy", "--output", "json", "--query", query, "--dangerously-show-secrets"
        )
        assert FAKE in json.dumps(json.loads(output)["result"]), query
    # the job logs hold the redacted summary
    assert not files_with_secret(project)

    query = f"pre-{{{{ {GL_ATTRIBUTES}.plain }}}}"
    assert "Result:\npre-visible\n" in run_cli("deploy", "--query", query)
    output = run_cli("deploy", "--output", "json", "--query", query)
    assert json.loads(output)["result"] == "pre-visible"


@pytest.mark.parametrize("command", ["deploy", "status"])
def test_cli_query_trace_redacts_secrets(project: Path, command: str) -> None:
    write_project(project, "x = '{{ Self.plain }}'")
    run_cli("deploy", "--skip-local-install", "--approve")
    log = project / "query.log"
    for query in SECRET_QUERIES:
        output = run_cli("--logfile", str(log), command, "--query", query, "--trace", "2")
        assert FAKE not in output, query
    assert not files_with_secret(project)
    run_cli("--logfile", str(log), command, "--query", "::gl::plain", "--trace", "2")
    assert "recursive result Result('visible'" in log.read_text()


def test_cli_status_query_redacts_a_literal_secret_in_a_datatype(
    project: Path,
) -> None:
    write_project(project, "x = '{{ Self.plain }}'")
    template = project / "service_template.py"
    template.write_text(
        template.read_text().replace("Creds(pw=pw)", f"Creds(pw={LITERAL!r})")
    )
    run_cli("deploy", "--skip-local-install", "--approve")
    log = str(project / "query.log")
    for query in ("::gl::creds", "::gl::.attributes"):
        output = run_cli("--logfile", log, "status", "--query", query, "--trace", "2")
        assert f"{{'pw': '{sensitive.redacted_str}'}}" in output, query
        assert LITERAL not in output
    assert not files_with_secret(project, LITERAL)
    output = run_cli("status", "--query", "::gl::creds", "--dangerously-show-secrets")
    assert f"{{'pw': '{LITERAL}'}}" in output


def test_results_map_is_sensitive_if_a_set_key_is_by_schema() -> None:
    topology = runtime_test(CachedSecretTopology)
    gl = expr.get_instance(topology.gl)
    defs = gl.attributes["creds"].defs
    ctx = RefContext(gl)
    creds = ResultsMap({"pw": FAKE, "user": "x"}, ctx, defs=defs)
    assert is_sensitive(creds)
    assert not creds.get_resolved()
    assert not is_sensitive(ResultsMap({"user": "x"}, ctx, defs=defs))
    assert not is_sensitive(ResultsMap({"pw": FAKE}, ctx, defs={}))
    # nothing to reveal
    assert not is_sensitive(ResultsMap({"pw": "", "user": "x"}, ctx, defs=defs))
    assert not is_sensitive(ResultsMap({"pw": None, "user": "x"}, ctx, defs=defs))


@pytest.mark.parametrize(
    "template,secret",
    [
        ("pre-{{ SELF.plain }}", False),
        # reading creds validates it, which reads pw too
        ("pre-{{ SELF.creds.user }}", False),
        ("pre-{{ SELF.root_password }}", True),
        ("pre-{{ SELF.creds.pw }}", True),
        ("pre-{{ SELF.creds }}", True),
        ("pre-{{ SELF.creds | string }}", True),
        ("{{ 'pre-' ~ SELF.creds }}", True),
        ("{{ 'pre-%s' % SELF.creds }}", True),
        ("pre-{{ SELF }}", True),
        # text made from the map for a trace line, not the output
        ("pre-{{ trace(SELF.creds) }}{{ SELF.creds.user }}", False),
        ("pre-{{ trace(Self.creds) }}{{ Self.creds.user }}", False),
        ("pre-{{ Self.creds.user }}", False),
        ("pre-{{ Self.creds.pw }}", True),
        ("pre-{{ Self.creds }}", True),
    ],
)
@pytest.mark.parametrize("safe", [False, True])
def test_template_is_marked_only_by_what_it_reads(
    project: Path, template: str, secret: bool, safe: bool
) -> None:
    if safe and "Self" in template:
        pytest.skip("Self isn't available in safe mode")
    write_project(project, "x = '{{ Self.plain }}'")
    st = project / "service_template.py"
    st.write_text(
        st.read_text().replace(
            "    pw: str = Property(options=expr.sensitive)\n",
            "    pw: str = Property(options=expr.sensitive)\n    user: str = 'visible'\n",
        )
    )
    deploy(project)
    # a fresh load, so no attribute has been read yet
    manifest = LocalEnv(
        str(project / "ensemble.yaml"),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
    ).get_manifest()
    gl = manifest.rootResource.find_instance("gl")
    assert gl and not gl.attributes.get_resolved()
    context = SafeRefContext if safe else RefContext

    def trace(value: object) -> str:
        ctx.trace("traced", value)
        return ""

    for _ in range(2):  # the second render reads what the first cached
        # as a task's inputs see it
        ctx = context(gl, vars=dict(SELF=gl.attributes, trace=trace), trace=2)
        value = apply_template(template, ctx)
        assert is_sensitive(value) == secret, value
        if not secret:
            assert FAKE not in value
