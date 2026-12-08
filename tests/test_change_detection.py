"""Change detection compares a task with the target's earlier record, and says when there's none."""

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    +include: service_template.yaml
"""

TEMPLATE = """
node_types:
  Shell:
    derived_from: tosca:Root
    properties:
      one: {type: string, default: {get_env: [TEST_ONE, x]}}
      two: {type: string, default: {get_env: [TEST_TWO, x]}}
    interfaces:
      Standard:
        operations:
%s
topology_template:%s
  node_templates:
    n: {type: Shell}
"""

# the template above becomes the nested topology of `outer`
OUTER = """
imports:
  - file: nested.yaml
topology_template:
  node_templates:
    outer:
      type: Shell
      directives: [substitute]
"""

OPERATION = """
          %s:
            implementation: {className: unfurl.configurators.shell.ShellConfigurator}
            inputs:
              command: {concat: ["echo", %s]}
              shell: true%s"""


def write(project: Path, nested: bool = False, **operations: str) -> None:
    """Each operation has an input for each property named, and its command echoes them."""
    ops = ""
    for operation, names in operations.items():
        echo = ", ".join(f'" ", {{eval: $inputs::{name}}}' for name in names.split(","))
        inputs = "".join(
            f"\n              {name}: {{eval: .::{name}}}" for name in names.split(",")
        )
        ops += OPERATION % (operation, echo, inputs)
    if nested:
        mapping = "\n  substitution_mappings:\n    node: n"
        (project / "nested.yaml").write_text(TEMPLATE % (ops, mapping))
        (project / "service_template.yaml").write_text(OUTER)
    else:
        (project / "service_template.yaml").write_text(TEMPLATE % (ops, ""))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("UNFURL_EVENTS", "UNFURL_APPROVE", "TEST_ONE", "TEST_TWO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "ensemble.yaml").write_text(ENSEMBLE)
    return tmp_path


def deploy(project: Path, *args: str) -> List[Any]:
    """Deploy and return (event, operation, reason) for each task."""
    path = project / "events.jsonl"
    result = CliRunner().invoke(
        cli,
        ["deploy", "--approve", "--dirty=ok", "--events", str(path), *args]
        + ["--skip-local-install", "ensemble.yaml"],
    )
    assert result.exit_code == 0, result.output
    events: List[Dict[str, Any]] = [
        json.loads(line) for line in path.read_text().splitlines()
    ]
    return [
        (
            e["event"],
            e["operation"],
            e["reason"] if e["event"] == "skipped" else e["task"]["reason"],
        )
        for e in events
        if e["event"] in ("skipped", "finished")
    ]


@pytest.mark.parametrize("changed", [True, False])
def test_compares_with_the_last_create(
    project: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    write(project, create="one")
    assert deploy(project) == [("finished", "create", "add")]
    write(project, configure="one")
    if changed:
        monkeypatch.setenv("TEST_ONE", "y")
        assert deploy(project) == [("finished", "configure", "reconfigure")]
    else:
        assert deploy(project) == [("skipped", "configure", "no change detected")]
        # the skip left the create as the last change
        monkeypatch.setenv("TEST_ONE", "y")
        assert deploy(project) == [("finished", "configure", "reconfigure")]


@pytest.mark.parametrize(
    "create,configure",
    [("one,two", "one"), ("one", "one,two")],
    ids=["input removed", "input added"],
)
def test_inputs_differ_from_the_last_create(
    project: Path, create: str, configure: str
) -> None:
    write(project, create=create)
    deploy(project)
    write(project, configure=configure)
    assert deploy(project) == [("finished", "configure", "reconfigure")]


def test_input_added_but_unused(project: Path) -> None:
    write(project, create="one")
    deploy(project)
    write(project, configure="one")
    template = project / "service_template.yaml"
    template.write_text(
        template.read_text().replace(
            "one: {eval: .::one}",
            "one: {eval: .::one}\n              two: {eval: .::two}",
        )
    )
    assert deploy(project) == [("finished", "configure", "reconfigure")]
    # compared with its own record now
    assert deploy(project) == [("skipped", "configure", "no change detected")]


def test_compares_with_the_same_operation(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(project, configure="two")
    assert deploy(project) == [("finished", "configure", "add")]
    # the target's last change is now a create that read `one`
    write(project, create="one")
    assert deploy(project, "--force") == [("finished", "create", "force")]
    write(project, configure="two")
    monkeypatch.setenv("TEST_ONE", "y")
    assert deploy(project) == [("skipped", "configure", "no change detected")]
    monkeypatch.setenv("TEST_TWO", "y")
    assert deploy(project) == [("finished", "configure", "reconfigure")]


@pytest.mark.parametrize("earlier", ["start", "no change log"])
def test_warns_when_nothing_to_compare(
    project: Path, caplog: pytest.LogCaptureFixture, earlier: str
) -> None:
    write(project, **{"start" if earlier == "start" else "create": "one"})
    deploy(project)
    assert "created: A" in (project / "ensemble.yaml").read_text()  # not discovered
    if earlier == "no change log":
        (project / "jobs.tsv").unlink()
    write(project, configure="one")
    with caplog.at_level("WARNING"):
        ((event, operation, reason),) = deploy(project)
    assert (event, operation) == ("skipped", "configure")
    assert reason == (
        "changes couldn't be checked: there's no earlier record of this operation to compare with."
        " If it should run, run it with --instance n --force"
    )
    (warning,) = [r for r in caplog.records if reason in r.getMessage()]
    assert warning.levelname == "WARNING"
    # a skipped task records nothing, so the next job warns again
    assert deploy(project) == [(event, operation, reason)]


def test_hint_names_a_nested_instance(project: Path) -> None:
    write(project, nested=True, start="one")
    assert deploy(project) == [("finished", "start", "add")]
    write(project, nested=True, configure="one")
    ((event, _, reason),) = deploy(project)
    assert event == "skipped"
    assert reason.endswith(" --instance outer:n --force")
    assert deploy(project, "--instance", "outer:n", "--force") == [
        ("finished", "configure", "force")
    ]
