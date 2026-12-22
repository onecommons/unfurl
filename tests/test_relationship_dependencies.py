"""An operation that sets a relationship up waits for the requirements of the
node whose configure or install sequence runs it: the source's for
``pre_configure_source``, ``post_configure_source`` and ``add_target``, the
target's for ``pre_configure_target``, ``post_configure_target`` and
``add_source``, this relationship's target included. Removals don't wait.

As in the TOSCA spec, ``add_target`` and ``remove_target`` notify the source
of its target, so they run in the source's sequence, and ``add_source`` and
``remove_source`` notify the target, in the target's.

None of these may deadlock a job: every job here either completes, or leaves
only tasks that wait on a manual step or are blocked by a failed node.

Every one of a relationship's operations runs in its node's sequence, though
the first to succeed sets the relationship's status.
"""

import io
from typing import List, Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest


class RecordingConfigurator(Configurator):
    """Reads its inputs, so changing one reconfigures the node."""

    def render(self, task: TaskView):
        return {name: task.inputs[name] for name in task.inputs}

    def run(self, task: TaskView):
        yield task.done(True, True)


class MarkingConfigurator(Configurator):
    """Records its relationship's source in an attribute."""

    def run(self, task: TaskView):
        task.target.attributes["marked_by"] = task.target.source.name
        yield task.done(True, True)


class FailingConfigurator(Configurator):
    def run(self, task: TaskView):
        yield task.done(False)


RECORDING = "tests.test_relationship_dependencies.RecordingConfigurator"
FAILING = "tests.test_relationship_dependencies.FailingConfigurator"
MARKING = "tests.test_relationship_dependencies.MarkingConfigurator"
MANUAL = "tests.test_steps.ManualStepConfigurator"

SET_UP = (
    "pre_configure_target",
    "post_configure_target",
    "pre_configure_source",
    "post_configure_source",
)
ALL_OPS = SET_UP + ("remove_source", "remove_target")


def relationship_ops(ops: Tuple[str, ...]) -> str:
    return "".join(
        f"              {op}:\n                implementation:\n"
        f"                  className: {RECORDING}\n"
        for op in ops
    )


def ensemble(
    templates: str,
    ops: Tuple[str, ...] = ALL_OPS,
    relationship_templates: str = "",
    install: bool = False,
) -> str:
    """An ensemble whose nodes run RecordingConfigurator, reading the VERSION
    environment variable, and whose relationships have ``ops``."""
    interfaces = (
        "        interfaces:\n          Configure:\n            operations:\n"
        + relationship_ops(ops)
        if ops
        else ""
    )
    return f"""\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      test.Node:
        derived_from: tosca:Root
        requirements:
          - dep:
              relationship: test.Rel
              occurrences: [0, UNBOUNDED]
        interfaces:
          defaults:
            implementation:
              className: {RECORDING}
          Standard:
            operations:
              configure:
                inputs:
                  version:
                    eval:
                      get_env: [VERSION, "1"]
              delete:
{"          Install:" + chr(10) + "            operations:" + chr(10) + "              discover:" + chr(10) if install else ""}    relationship_types:
      test.Rel:
        derived_from: tosca.relationships.DependsOn
{interfaces}
    topology_template:
      node_templates:
{templates}
{relationship_templates}"""


def node(name: str, *requires: str, extra: str = "") -> str:
    text = f"        {name}:\n          type: test.Node\n"
    if requires:
        text += "          requirements:\n" + "".join(
            f"            - dep: {target}\n" for target in requires
        )
    return text + extra


def configured_by(configurator: str, inputs: str = "") -> str:
    return (
        "          interfaces:\n            Standard:\n              operations:\n"
        "                configure:\n                  implementation:\n"
        f"                    className: {configurator}\n" + inputs
    )


def discovered_by(configurator: str) -> str:
    return (
        "          interfaces:\n            Install:\n              operations:\n"
        "                discover:\n                  implementation:\n"
        f"                    className: {configurator}\n"
    )


def run(manifest: str, workflow: str = "deploy", start: int = 1, **options) -> Job:
    return Runner(YamlManifest(manifest)).run(
        JobOptions(workflow=workflow, startTime=start, out=io.StringIO(), **options)
    )


def undeploy(job: Job) -> Job:
    """Tear down what ``job`` deployed, with the same manifest object.

    Reloading the saved ensemble fails when a node has two requirements of
    the same name: their relationship instances get the same key (see
    plans/RELATIONSHIP_IDENTITY_PLAN.md), so this doesn't reload.
    """
    return Runner(job.manifest).run(
        JobOptions(workflow="undeploy", startTime=2, out=io.StringIO())
    )


Ran = List[Tuple[str, str, str]]


def ran(job: Job) -> Ran:
    """(target, operation, outcome) for each task: ok, error, waiting or blocked."""
    out = []
    for task in job.workDone.values():
        if task.waiting:
            outcome = "waiting"
        elif task.blocked:
            outcome = "blocked"
        else:
            outcome = task.local_status.name if task.local_status else "none"
        out.append((task.target.name, task.configSpec.operation, outcome))
    return out


def assert_completes(job: Job) -> Ran:
    """The job ran every task it planned; none waited or was blocked."""
    tasks = ran(job)
    assert tasks, "nothing ran"
    assert all(outcome == "ok" for _, _, outcome in tasks), tasks
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    return tasks


def relationship_tasks(tasks: Ran) -> Ran:
    return [task for task in tasks if task[1].endswith(("_source", "_target"))]


# 1. A target-less relationship whose source has no other requirements: the
# source's only requirement is the relationship whose operation is running.
STANDALONE = ensemble(
    node(
        "a",
        extra="          requirements:\n            - dep:\n"
        "                relationship: standalone\n",
    ),
    relationship_templates="      relationship_templates:\n"
    "        standalone:\n          type: test.Rel\n",
)


def test_a_targetless_relationship_still_runs() -> None:
    job = run(STANDALONE)
    assert assert_completes(job) == [
        ("dep", "pre_configure_source", "ok"),
        ("a", "configure", "ok"),
        ("dep", "post_configure_source", "ok"),
    ]
    assert assert_completes(undeploy(job)) == [
        ("dep", "remove_target", "ok"),
        ("a", "delete", "ok"),
    ]


# 2. A requires B: both sides' operations on one relationship, on a fresh
# deploy, on a reconfigure of both (033bf5a0's path) and on a teardown.
def test_all_of_a_relationships_operations_run(monkeypatch) -> None:
    job = run(ensemble(node("a", "b") + node("b")))
    assert assert_completes(job) == [
        ("dep", "pre_configure_target", "ok"),
        ("b", "configure", "ok"),
        ("dep", "post_configure_target", "ok"),
        ("dep", "pre_configure_source", "ok"),
        ("a", "configure", "ok"),
        ("dep", "post_configure_source", "ok"),
    ]
    # each node's teardown notifies it that the other end is going
    assert assert_completes(undeploy(job)) == [
        ("dep", "remove_target", "ok"),
        ("a", "delete", "ok"),
        ("dep", "remove_source", "ok"),
        ("b", "delete", "ok"),
    ]

    monkeypatch.setenv("VERSION", "2")
    tasks = assert_completes(run(job.out.getvalue(), start=2))
    assert [op for _, op, _ in relationship_tasks(tasks)] == list(SET_UP)


# 3. A chain A→B→C and a diamond (A→B, A→C, B→D, C→D); 5. their teardown.
CHAIN = node("a", "b") + node("b", "c") + node("c")
DIAMOND = node("a", "b", "c") + node("b", "d") + node("c", "d") + node("d")


@pytest.mark.parametrize(
    "templates,edges", [(CHAIN, 2), (DIAMOND, 4)], ids=["chain", "diamond"]
)
def test_chains_and_diamonds_deploy_and_tear_down(templates: str, edges: int) -> None:
    job = run(ensemble(templates))
    tasks = assert_completes(job)
    ops = [op for _, op, _ in relationship_tasks(tasks)]
    for op in SET_UP:
        assert ops.count(op) == edges, (op, tasks)

    tasks = assert_completes(undeploy(job))
    ops = [op for _, op, _ in relationship_tasks(tasks)]
    assert ops.count("remove_source") == ops.count("remove_target") == edges, tasks
    deletes = [name for name, op, _ in tasks if op == "delete"]
    assert len(deletes) == templates.count("type: test.Node")


def test_a_teardown_removes_a_relationship_whose_node_failed() -> None:
    """A removal doesn't wait on its node's requirements: here one of them
    failed to deploy, and the teardown completes anyway."""
    manifest = ensemble(
        node("a", "b", "broken")
        + node("b")
        + node("broken", extra=configured_by(FAILING))
    )
    job = run(manifest)
    assert ("broken", "configure", "error") in ran(job)
    # a's operations were blocked, so it was never deployed and has nothing
    # to delete
    assert job.rootResource.find_instance("a").local_status == Status.pending
    tasks = ran(undeploy(job))
    removals = [task for task in relationship_tasks(tasks) if task[1].startswith("remove")]
    assert removals and all(outcome == "ok" for _, _, outcome in removals), tasks
    assert ("b", "delete", "ok") in tasks and "a" not in [t[0] for t in tasks]


# 4. Two nodes that require each other.
def test_a_mutual_requirement_waits_no_more_than_without_relationship_operations() -> None:
    """The planner can't order the pair, so one node's configure is blocked
    whatever the relationships do; their operations add no waiting."""
    with_ops = ran(run(ensemble(node("a", "b") + node("b", "a"))))
    without_ops = ran(run(ensemble(node("a", "b") + node("b", "a"), ())))
    configures = [task for task in with_ops if task[1] == "configure"]
    assert configures == [task for task in without_ops if task[1] == "configure"]
    assert all(outcome != "waiting" for _, _, outcome in with_ops), with_ops


# 6. A requirement that waits on a manual step in the same job.
def test_a_relationship_waits_for_a_requirement_waiting_on_a_step() -> None:
    waiting = configured_by(
        MANUAL, "                  inputs:\n                    instructions: do it\n"
    )
    job = run(ensemble(node("a", "w") + node("w", extra=waiting)))
    tasks = ran(job)
    assert ("w", "configure", "waiting") in tasks
    # a's side of the edge, and a, wait; nothing is blocked or failed
    on_a = [task for task in tasks if task[0] == "a" or task[1].endswith("_source")]
    assert on_a and all(outcome == "waiting" for _, _, outcome in on_a), tasks
    assert not [task for task in tasks if task[2] in ("error", "blocked")], tasks

    (step,) = job.rootResource.find_instance("w").pending_steps.values()
    result = f'{step["step_id"]}={{"outputs": {{"ticket": "T-1"}}}}'
    tasks = assert_completes(run(job.out.getvalue(), start=2, step_result=[result]))
    assert ("a", "configure", "ok") in tasks
    assert [op for _, op, _ in relationship_tasks(tasks)].count("pre_configure_source") == 1


# 7. The release and its temporary maintenance page (the bug this fixes).
def _release_manifest() -> str:
    from tests.test_relationship_reconfigure import MANIFEST

    page_type = (
        "      Page:\n        derived_from: tosca:Root\n        interfaces:\n"
        "          defaults:\n            implementation:\n"
        f"              className: {RECORDING}\n"
        "          Standard:\n            operations:\n"
        "              configure:\n              delete:\n"
    )
    page = "        page:\n          type: Page\n          directives: [temporary]\n"
    return (
        MANIFEST.replace("    node_types:\n", "    node_types:\n" + page_type, 1)
        .replace("      node_templates:\n", "      node_templates:\n" + page, 1)
        .replace(
            "                relationship: upgrade_stop\n",
            "                relationship: upgrade_stop\n            - dependency: page\n",
            1,
        )
    )


def _upgrade(page_fails: bool = False, **options) -> Ran:
    job = run(_release_manifest().replace("VERSION", "19.4.0"))
    assert all(outcome == "ok" for _, _, outcome in ran(job)), ran(job)
    saved = job.out.getvalue().replace("version: 19.4.0", "version: 19.6.0", 1)
    if page_fails:
        old = "              configure:\n              delete:\n"
        assert saved.count(old) == 1
        saved = saved.replace(
            old,
            "              configure:\n                implementation:\n"
            f"                  className: {FAILING}\n              delete:\n",
        )
    return ran(run(saved, start=2, **options))


def test_the_stop_is_blocked_when_the_page_fails() -> None:
    tasks = _upgrade(page_fails=True)
    assert ("page", "configure", "error") in tasks
    assert ("upgrade_stop", "pre_configure_source", "blocked") in tasks
    assert ("release", "configure", "blocked") in tasks
    assert not [task for task in tasks if task[2] == "waiting"], tasks


def test_the_stop_is_blocked_when_only_the_release_is_deployed() -> None:
    """``--instance release``: the temporary page was deleted, and this job
    doesn't deploy it."""
    tasks = _upgrade(instance="release")
    assert ("upgrade_stop", "pre_configure_source", "blocked") in tasks, tasks
    assert ("release", "configure", "blocked") in tasks


# The relationship's target is one of the source's requirements, so a
# source-side operation waits for it too.
@pytest.mark.parametrize("op", ["pre_configure_source", "post_configure_source"])
def test_a_source_side_operation_is_blocked_when_its_target_fails(op: str) -> None:
    manifest = ensemble(node("a", "b") + node("b", extra=configured_by(FAILING)), (op,))
    tasks = ran(run(manifest))
    assert ("b", "configure", "error") in tasks
    assert ("dep", op, "blocked") in tasks, tasks
    assert ("a", "configure", "blocked") in tasks


def edges(job: Job, op: str) -> List[Tuple[str, str]]:
    """(source -> target, outcome) for each ``op`` task in ``job``."""
    out = []
    for (name, operation, outcome), task in zip(ran(job), job.workDone.values()):
        if operation == op:
            out.append((f"{task.target.source.name}->{task.target.target.name}", outcome))
    return out


def discover(manifest: str) -> Job:
    """Deploy ``manifest``, then run ``discover`` on it: that runs each
    node's Install sequence (plan.py's execute_default_install_op)."""
    deployed = run(manifest)
    assert all(outcome == "ok" for _, _, outcome in ran(deployed)), ran(deployed)
    return run(deployed.out.getvalue(), "discover", start=2)


def test_add_target_runs_in_the_sources_install_sequence() -> None:
    """The source's Install sequence runs add_target, which waits for the
    source's requirements, the target included."""
    manifest = ensemble(node("a", "b") + node("b"), ("add_target",), install=True)
    assert edges(discover(manifest), "add_target") == [("a->b", "ok")]

    failing = ensemble(
        node("a", "b") + node("b", extra=discovered_by(FAILING)), ("add_target",), install=True
    )
    assert edges(discover(failing), "add_target") == [("a->b", "blocked")]


def test_each_install_sequence_runs_its_own_ends_add() -> None:
    manifest = ensemble(node("a", "b") + node("b"), ("add_source", "add_target"), install=True)
    assert ran(discover(manifest)) == [
        ("b", "discover", "ok"),
        ("dep", "add_source", "ok"),
        ("a", "discover", "ok"),
        ("dep", "add_target", "ok"),
    ]


def test_add_source_runs_in_the_targets_install_sequence() -> None:
    """The target's Install sequence runs add_source, which waits for the
    target's requirements, not the source's: c's other requirement f fails,
    and the add_source for c->d still runs in d's sequence."""
    # f first, so it has failed by the time d's sequence runs
    manifest = ensemble(
        node("f", extra=discovered_by(FAILING)) + node("d") + node("c", "f", "d"),
        ("add_source",),
        install=True,
    )
    job = discover(manifest)
    assert ("f", "discover", "error") in ran(job)
    assert ("c->d", "ok") in edges(job, "add_source"), ran(job)


def test_a_teardown_notifies_each_end_that_the_other_is_going() -> None:
    """remove_target runs before the source is deleted and remove_source
    before the target is, whichever operations the relationship has."""
    for ops in (("remove_target",), ("remove_source",), ("remove_source", "remove_target")):
        job = run(ensemble(node("a", "b") + node("b"), ops))
        tasks = assert_completes(undeploy(job))
        expected = [("a", "delete", "ok"), ("b", "delete", "ok")]
        if "remove_target" in ops:
            expected.insert(0, ("dep", "remove_target", "ok"))
        if "remove_source" in ops:
            expected.insert(-1, ("dep", "remove_source", "ok"))
        assert tasks == expected, ops


# Reloading relationships into one capability (RELATIONSHIP_IDENTITY_PLAN.md, A)
def node_requiring(name: str, **requirements: str) -> str:
    """A node whose requirements are named (``dep`` or ``other``)."""
    text = f"        {name}:\n          type: test.Node\n          requirements:\n"
    return text + "".join(
        f"            - {req}: {target}\n" for req, target in requirements.items()
    )


def two_requirement_ensemble(templates: str) -> str:
    """``ensemble`` with an ``other`` requirement beside ``dep``, and
    relationship operations that set an attribute."""
    manifest = ensemble(templates).replace(
        "          - dep:\n              relationship: test.Rel\n"
        "              occurrences: [0, UNBOUNDED]\n",
        "          - dep:\n              relationship: test.Rel\n"
        "              occurrences: [0, UNBOUNDED]\n"
        "          - other:\n              relationship: test.Rel\n"
        "              occurrences: [0, UNBOUNDED]\n",
        1,
    )
    return manifest.replace(f"                  className: {RECORDING}\n", f"                  className: {MARKING}\n")


def assert_reloads(job: Job, sources: List[str]) -> YamlManifest:
    """Each source's requirements are the loaded instances, in their
    targets' capabilities, with their saved status and attributes."""
    reloaded = YamlManifest(job.out.getvalue())
    for name in sources:
        source = reloaded.rootResource.find_instance(name)
        assert source and source.requirements, name
        for rel in source.requirements:
            assert rel in rel.capability.relationships
            assert rel.local_status == Status.ok, rel
            assert rel.created, rel
            assert rel.attributes["marked_by"] == name
    return reloaded


@pytest.mark.parametrize("first", ["a", "c"])
def test_two_sources_relationships_into_one_capability_reload(first: str, monkeypatch) -> None:
    sources = {
        "a": node_requiring("a", dep="d"),
        "c": node_requiring("c", other="d"),
    }
    second = "c" if first == "a" else "a"
    templates = sources[first] + sources[second] + node("d")
    job = run(two_requirement_ensemble(templates))
    assert_completes(job)
    reloaded = assert_reloads(job, ["a", "c"])
    d = reloaded.rootResource.find_instance("d")
    assert sorted(len(cap.relationships) for cap in d.capabilities if cap.relationships) == [2]

    # a reconfigure of the reloaded ensemble runs the relationships' operations again
    monkeypatch.setenv("VERSION", "2")
    again = run(job.out.getvalue(), start=2)
    tasks = assert_completes(again)
    assert len(relationship_tasks(tasks)) == 2 * len(SET_UP), tasks
    assert_reloads(again, ["a", "c"])


def test_a_diamond_with_distinct_requirement_names_reloads() -> None:
    """A->B, A->C, B->D, C->D. With one requirement name on each node (as
    DIAMOND has) a has two ``dep``s, which still doesn't reload (case B)."""
    templates = (
        node_requiring("a", dep="b", other="c")
        + node_requiring("b", dep="d")
        + node_requiring("c", other="d")
        + node("d")
    )
    job = run(two_requirement_ensemble(templates))
    assert_completes(job)
    reloaded = assert_reloads(job, ["a", "b", "c"])
    tasks = assert_completes(undeploy_manifest(reloaded))
    assert sorted(name for name, op, _ in tasks if op == "delete") == ["a", "b", "c", "d"]


def undeploy_manifest(manifest: YamlManifest) -> Job:
    return Runner(manifest).run(JobOptions(workflow="undeploy", startTime=3, out=io.StringIO()))
