"""Change detection compares a task with the target's earlier record, and says when there's none."""

import io
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from click.testing import CliRunner

import unfurl.configurators
from unfurl.__main__ import cli
from unfurl.configurator import Configurator, TaskView
from unfurl.job import JobOptions, Runner
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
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


def deploy(project: Path, *args: str, verbose: bool = False) -> List[Any]:
    """Deploy and return (event, operation, reason) for each task."""
    path = project / "events.jsonl"
    result = CliRunner().invoke(
        cli,
        ["-v"] * verbose
        + ["deploy", "--approve", "--dirty=ok", "--events", str(path), *args]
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


READS_A_FILE = """
node_types:
  M:
    derived_from: tosca:Root
    attributes:
      path: {type: string, required: false}
topology_template:
  node_templates:
    n:
      type: tosca:Root
      interfaces:
        Standard:
          operations:
            configure:
              implementation: {className: unfurl.configurators.shell.ShellConfigurator}
              inputs:
                command: {concat: ["echo ", {eval: $inputs::x}]}
                x: %s
    m:
      type: M
      interfaces:
        Standard:
          operations:
            configure:
              implementation: Template
              inputs:
                run: {get_env: [TEST_ONE, x]}
                resultTemplate:
                  attributes:
                    path: data.txt
"""


def plan(project: Path, caplog: pytest.LogCaptureFixture) -> Tuple[str, List[Any]]:
    """Plan and return the plan and (event, operation, reason) for each skipped task."""
    path = project / "events.jsonl"
    caplog.clear()
    with caplog.at_level("INFO"):
        result = CliRunner().invoke(
            cli, ["plan", "--events", str(path), "--skip-local-install", "ensemble.yaml"]
        )
    assert result.exit_code == 0, result.output
    (text,) = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("Plan for")
    ]
    events = [json.loads(line) for line in path.read_text().splitlines()]
    return text, [
        (e["event"], e["operation"], e["reason"]) for e in events if e["event"] == "skipped"
    ]


def plan_tasks(plan: Any) -> List[Dict[str, Any]]:
    """The tasks in a JSON plan, however its groups nest them."""
    if isinstance(plan, dict):
        if "task_id" in plan:
            return [plan]
        plan = list(plan.values())
    if isinstance(plan, list):
        return [task for item in plan for task in plan_tasks(item)]
    return []


def warnings(caplog: pytest.LogCaptureFixture, text: str) -> List[str]:
    """The WARNING messages that contain ``text``."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and text in r.getMessage()
    ]


@pytest.mark.parametrize(
    "expression",
    [
        "{eval: {file: data.txt}, select: contents}",
        # a template's error is recorded before the expression raises
        "[\"{{ lookup('file', 'data.txt') }}\", {eval: {file: data.txt}, select: contents}]",
    ],
    ids=["raises", "template error first"],
)
def test_warns_when_the_check_fails(
    project: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    expression: str,
) -> None:
    (project / "data.txt").write_text("hello")
    (project / "service_template.yaml").write_text(READS_A_FILE % expression)
    assert ("finished", "configure", "add") in deploy(project)
    (project / "data.txt").unlink()
    output, skipped = plan(project, caplog)
    ((event, operation, reason),) = [e for e in skipped if e[2] != "no change detected"]
    assert (event, operation) == ("skipped", "configure")
    assert reason.startswith("changes couldn't be checked: ")
    assert "data.txt" in reason
    assert reason.endswith(". If it should run, run it with --instance n --force")
    assert warnings(caplog, reason) == [f'Skipping "configure" on "n": {reason}']
    assert f"Skipped:\n  n:configure: {reason}" in output
    # the JSON plan keeps the task, marked with why it won't run
    events = [json.loads(line) for line in (project / "events.jsonl").read_text().splitlines()]
    (planned,) = [e for e in events if e["event"] == "planned"]
    assert reason in [task.get("skipped") for task in plan_tasks(planned["plan"])]
    monkeypatch.setenv("TEST_ONE", "y")  # m runs
    caplog.clear()
    with caplog.at_level("INFO"):
        assert deploy(project) == [
            ("skipped", "configure", reason),
            ("finished", "configure", "reconfigure"),
        ]
    # not also reported as a failed render
    assert not [r for r in caplog.records if "render failed" in r.getMessage()]


def test_warns_when_a_render_fails(project: Path, caplog: pytest.LogCaptureFixture) -> None:
    (project / "service_template.yaml").write_text(
        READS_A_FILE % "{eval: {file: missing.txt}, select: contents}"
    )
    with caplog.at_level("WARNING"):
        deploy(project)
    (warning,) = warnings(caplog, "missing.txt")
    assert warning.startswith(
        "Task configure for n (reason: add): Configurator render failed: "
    )


def test_no_warning_when_a_render_is_retried(
    project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # fails until m has set its path
    (project / "service_template.yaml").write_text(
        READS_A_FILE % "\"{{ ('::m::path' | eval).upper() }}\""
    )
    with caplog.at_level("INFO"):
        assert ("finished", "configure", "add") in deploy(project)
    assert "Task configure for n (reason: add): Cannot render yet, depends on ['::m::path']" in [
        r.getMessage() for r in caplog.records
    ]
    assert not warnings(caplog, " n ")
    assert not warnings(caplog, '"n"')


def test_warns_when_the_plan_fails(
    project: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unfurl.job import Job

    def should_run_task(self: Job, task: Any) -> Tuple[bool, str]:
        raise RuntimeError("plan failed")

    monkeypatch.setattr(Job, "should_run_task", should_run_task)
    write(project, configure="one")
    with caplog.at_level("WARNING"):
        deploy(project)
    assert warnings(caplog, "plan failed") == [
        'Task "configure" on "n" won\'t run: should_run_task failed: plan failed'
    ]


VERBOSE_TEMPLATE = """
node_types:
  Shell:
    derived_from: tosca:Root
    interfaces:
      Standard:
        operations:
          configure:
            implementation: {className: unfurl.configurators.shell.ShellConfigurator}
            inputs:
              command:
                eval:
                  template: >-
                    echo deployed{%% if task.verbose > 0 %%}%s{%% endif %%}
              shell: true
topology_template:
  node_templates:
    n: {type: Shell}
"""


def _helm_debug_flag() -> str:
    """What helm.yaml's Helm.execute command renders when the job is verbose."""
    helm = Path(unfurl.configurators.__file__).parent / "templates" / "helm.yaml"
    found = re.search(r"\{% if task.verbose > 0 %\}(\{\{.*?\}\})\{%endif%\}", helm.read_text())
    assert found, "helm.yaml's verbose flag wasn't found"
    return found.group(1)


INERT_FLAG = _helm_debug_flag()


@pytest.mark.parametrize("recorded_verbose", [False, True])
@pytest.mark.parametrize("verbose", [False, True])
@pytest.mark.parametrize("legacy", [False, True], ids=["record", "legacy record"])
def test_an_inert_flag_doesnt_change_the_digest(
    project: Path,
    recorded_verbose: bool,
    verbose: bool,
    legacy: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part of a template's result marked inert with an empty substitute isn't compared."""
    # UNFURL_LOGGING=info (set in CI) makes a job verbose without -v
    monkeypatch.delenv("UNFURL_LOGGING", raising=False)
    template = project / "service_template.yaml"
    # a legacy record digested the flag, as helm.yaml's was before the template kept it inert
    template.write_text(VERBOSE_TEMPLATE % (" --debug" if legacy else INERT_FLAG))
    assert deploy(project, verbose=recorded_verbose) == [("finished", "configure", "add")]
    template.write_text(VERBOSE_TEMPLATE % INERT_FLAG)
    if legacy and recorded_verbose and not verbose:
        # the old form of the record can't be rendered without the flag
        expected = ("finished", "configure", "reconfigure")
    else:
        expected = ("skipped", "configure", "no change detected")
    assert deploy(project, verbose=verbose) == [expected]


ENVIRONMENT_TEMPLATE = """
node_types:
  Shell:
    derived_from: tosca:Root
    interfaces:
      Standard:
        operations:
          configure:
            implementation:
              className: unfurl.configurators.shell.ShellConfigurator
              environment:
                TEST_FLAG: "on"
            inputs:
              command:
                eval:
                  template: "echo flag={{ lookup('env', 'TEST_FLAG') }}"
              shell: true
topology_template:
  node_templates:
    n: {type: Shell}
"""


def test_the_record_has_the_command_the_task_ran(project: Path) -> None:
    """An input that reads the task's environment is recorded as the task evaluated it."""
    (project / "service_template.yaml").write_text(ENVIRONMENT_TEMPLATE)
    assert deploy(project) == [("finished", "configure", "add")]
    assert deploy(project) == [("skipped", "configure", "no change detected")]


class FailsWhenToldConfigurator(Configurator):
    def run(self, task: TaskView):
        task.inputs["version"]
        fail = os.environ.get("TEST_FAIL")
        if fail:
            yield task.done(False, modified=fail == "modified")
        else:
            yield task.done(True, True)


class RecordsVersionConfigurator(Configurator):
    def run(self, task: TaskView):
        task.inputs["version"]
        yield task.done(True, True)


FAILING_TEMPLATE = """
node_types:
  Dependency:
    derived_from: tosca:Root
    interfaces:
      Standard:
        operations:
          configure:
            implementation: {className: tests.test_change_detection.FailsWhenToldConfigurator}
            inputs: {version: {get_env: TEST_VERSION}}
  Dependent:
    derived_from: tosca:Root
    interfaces:
      Standard:
        operations:
          configure:
            implementation: {className: tests.test_change_detection.RecordsVersionConfigurator}
            inputs: {version: {get_env: TEST_VERSION}}
topology_template:
  node_templates:
    config: {type: Dependency}
    container:
      type: Dependent
      requirements:
        - dependency: config
"""


def _deploy_inline(manifest: str) -> Tuple[str, Dict[str, str]]:
    """Deploy an ensemble that keeps its change records inline; return it and each task's status."""
    job = Runner(YamlManifest(manifest)).run(JobOptions(out=io.StringIO()))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    statuses = {t["target"]: t["status"] for t in job.json_summary()["tasks"]}
    return job.out.getvalue(), statuses


@pytest.mark.parametrize("modified", ["unmodified", "modified"])
def test_a_failed_or_blocked_task_runs_again(
    modified: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("TEST_VERSION", "1")
    monkeypatch.delenv("TEST_FAIL", raising=False)
    ensemble = ENSEMBLE.replace(
        "    +include: service_template.yaml",
        "\n".join("    " + line for line in FAILING_TEMPLATE.splitlines()),
    )
    ensemble, statuses = _deploy_inline(ensemble)
    assert statuses == dict(config="ok", container="ok")

    monkeypatch.setenv("TEST_VERSION", "2")
    monkeypatch.setenv("TEST_FAIL", modified)
    ensemble, statuses = _deploy_inline(ensemble)
    assert statuses["config"] == "error"
    unfinished = [name for name, status in statuses.items() if status != "ok"]

    monkeypatch.delenv("TEST_FAIL")
    ensemble, statuses = _deploy_inline(ensemble)
    assert statuses == {name: "ok" for name in unfinished}

    ensemble, statuses = _deploy_inline(ensemble)
    assert statuses == {}


def test_a_failed_reconfigure_isnt_compared_with(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure that changed its target is in the jobs log, but the next job compares with the last success."""
    (project / "service_template.yaml").write_text(FAILING_TEMPLATE)
    monkeypatch.setenv("TEST_VERSION", "1")
    assert deploy(project) == [
        ("finished", "configure", "add"),
        ("finished", "configure", "add"),
    ]
    monkeypatch.setenv("TEST_VERSION", "2")
    monkeypatch.setenv("TEST_FAIL", "modified")
    deploy(project)
    monkeypatch.delenv("TEST_FAIL")
    # without repairs, only change detection runs it again
    assert deploy(project, "--repair", "none")[0] == ("finished", "configure", "reconfigure")
