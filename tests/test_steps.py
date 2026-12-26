"""Steps a waiting operation hands to someone outside the job, and --step-result."""

import json
from pathlib import Path

from click.testing import CliRunner

from unfurl.__main__ import cli
from unfurl.configurator import Configurator
from unfurl.testing import init_project, run_cmd, run_job_cmd


class ManualStepConfigurator(Configurator):
    """Waits for someone to carry out its instructions and report the result."""

    def run(self, task):
        instructions = task.inputs["instructions"]
        schema = {
            "type": "object",
            "properties": {"ticket": {"type": "string"}},
            "required": ["ticket"],
            "additionalProperties": False,
        }
        result = task.step_result(instructions, schema)
        if result is None:
            yield task.awaiting(instructions, schema)
        elif "error" in result:
            yield task.done(False, modified=result.get("modified"), result=result["error"])
        else:
            task.target.attributes["ticket"] = result["outputs"]["ticket"]
            yield task.done(True, modified=True)


MANIFEST = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Manual:
        derived_from: tosca:Root
        properties:
          change:
            type: string
          secret:
            type: string
            default: ""
            metadata:
              sensitive: true
        attributes:
          ticket:
            type: string
            required: false
        interfaces:
          Standard:
            operations:
              configure:
                implementation:
                  className: tests.test_steps.ManualStepConfigurator
                inputs:
                  instructions: "INSTRUCTIONS"
    topology_template:
      node_templates:
        manual:
          type: Manual
          properties:
            change: CHANGE
            secret: hunter2
        after:
          type: tosca:Root
          requirements:
            - dependency: manual
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    run: after
                    done:
                      status: ok
"""


INSTRUCTIONS = "Approve {{ SELF.change }}, then report the ticket number."


def _project(runner, change="the DNS change", instructions=INSTRUCTIONS):
    init_project(runner)
    manifest = MANIFEST.replace("CHANGE", change).replace("INSTRUCTIONS", instructions)
    with open("ensemble/ensemble.yaml", "w") as f:
        f.write(manifest)


def _steps(runner):
    result = run_cmd(runner, ["steps", "--output", "json"])
    return json.loads(result.output[result.output.index("[") :])


def _deploy(runner, starttime, *step_results):
    args = ["deploy", "--approve"]
    for value in step_results:
        args += ["--step-result", value]
    return run_job_cmd(runner, args, starttime)


def _outcome(job, target):
    for task in job.workDone.values():
        if task.target.name == target:
            return "waiting" if task.waiting else task.local_status.name
    return None


def test_a_step_is_reported_and_completed():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        assert _outcome(job, "manual") == "waiting"
        assert _outcome(job, "after") == "waiting"
        (step,) = summary["pending_steps"]
        assert step["instructions"] == (
            "Approve the DNS change, then report the ticket number."
        )
        assert _steps(runner) == [step]

        # another job doesn't lose the pending step
        run_cmd(runner, ["check"])
        assert _steps(runner) == [step]

        value = json.dumps({"outputs": {"ticket": "T-42"}})
        result, job, summary = _deploy(runner, 2, f"{step['step_id']}={value}")
        assert _outcome(job, "manual") == "ok"
        assert _outcome(job, "after") == "ok"
        assert job.rootResource.find_resource("manual").attributes["ticket"] == "T-42"
        assert "pending_steps" not in summary
        assert _steps(runner) == []


def test_a_malformed_result_fails_before_the_job(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        step_id = summary["pending_steps"][0]["step_id"]
        for bad in (
            '{"outputs": {"ticket": 42}}',  # wrong type
            '{"outputs": {}}',  # missing the required output
            '{"result": "done"}',  # neither outputs nor error
            "not json",
        ):
            caplog.clear()
            result = runner.invoke(
                cli,
                ["deploy", "--approve", "--step-result", f"{step_id}={bad}"],
                env=dict(UNFURL_HOME=""),
            )
            assert result.exit_code != 0, bad
            messages = [r.getMessage() for r in caplog.records]
            assert any("invalid --step-result" in m for m in messages), messages
        # nothing ran, so the step is still pending
        assert [s["step_id"] for s in _steps(runner)] == [step_id]


def test_an_error_result_fails_the_task(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        step_id = summary["pending_steps"][0]["step_id"]
        value = json.dumps({"error": "the registrar rejected it", "modified": False})
        result, job, summary = _deploy(runner, 2, f"{step_id}={value}")
        assert _outcome(job, "manual") == "error"
        assert _steps(runner) == []
        (task,) = [t for t in summary["tasks"] if t["target"] == "manual"]
        assert task["error"] == "the registrar rejected it"

        # a repeated report is ignored with a warning
        caplog.clear()
        _deploy(runner, 3, f"{step_id}={value}")
        assert any("isn't pending" in r.getMessage() for r in caplog.records)


def test_a_result_the_job_doesnt_apply_is_reported(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        step_id = summary["pending_steps"][0]["step_id"]
        value = json.dumps({"outputs": {"ticket": "T-42"}})
        caplog.clear()
        # the job only runs "after", so manual's step isn't reached
        run_job_cmd(
            runner,
            ["deploy", "--approve", "--instance", "after", "--step-result", f"{step_id}={value}"],
            2,
        )
        assert any("wasn't applied" in r.getMessage() for r in caplog.records)
        assert [s["step_id"] for s in _steps(runner)] == [step_id]


def test_changed_instructions_issue_a_new_step(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        old_id = summary["pending_steps"][0]["step_id"]
        with open("ensemble/ensemble.yaml") as f:
            manifest = f.read()
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(manifest.replace("the DNS change", "the MX change"))

        caplog.clear()
        value = json.dumps({"outputs": {"ticket": "T-42"}})
        result, job, summary = _deploy(runner, 2, f"{old_id}={value}")
        # the old result doesn't match the new instructions, so it isn't applied
        assert _outcome(job, "manual") == "waiting"
        (step,) = summary["pending_steps"]
        assert step["step_id"] != old_id
        assert "the MX change" in step["instructions"]
        assert f"step {old_id} wasn't used: its instructions changed" in caplog.text
        assert "its operation ran without it" not in caplog.text


def test_instructions_with_a_sensitive_value_fail():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner, instructions="Approve {{ SELF.change }} with password {{ SELF.secret }}.")
        result, job, summary = _deploy(runner, 1)
        assert _outcome(job, "manual") == "error"
        assert "pending_steps" not in summary
        assert _steps(runner) == []
        # only the blueprint itself holds the secret
        with open("ensemble/ensemble.yaml") as f:
            assert f.read().count("hunter2") == 1
        assert "hunter2" not in json.dumps(summary)


def test_a_waiting_job_says_what_to_report():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        step = summary["pending_steps"][0]
        assert step["target"] == "manual" and step["kind"] == "manual"
        assert len(step["step_id"]) == 8

        text = job.print_summary_table()
        assert "1 (waiting)" in text
        assert f"configure on manual, manual step {step['step_id']}:" in text
        assert "Approve the DNS change, then report the ticket number." in text
        assert (
            f"""Result: --step-result {step['step_id']}='{{"outputs": {{"ticket": "..."}}}}'"""
            in text
        )
        assert "rerun the command that handed out the step" in text
        assert "--prompt-executor caller" not in text  # not in caller mode
        assert "step_result" not in text  # the empty option isn't in the plan header

        task = summary["tasks"][0]
        assert task["waiting"] is True and task["step"] == step

        result = run_cmd(runner, ["steps"])
        assert f"configure on manual, manual step {step['step_id']}:" in result.output


TWO_STEPS = MANIFEST.replace(
    """        after:
          type: tosca:Root""",
    """        second:
          type: Manual
          properties:
            change: the MX change
        after:
          type: tosca:Root""",
)


def test_two_steps_are_pending_at_once():
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(
                TWO_STEPS.replace("CHANGE", "the DNS change").replace(
                    "INSTRUCTIONS", INSTRUCTIONS
                )
            )
        result, job, summary = _deploy(runner, 1)
        steps = {s["target"]: s["step_id"] for s in summary["pending_steps"]}
        assert set(steps) == {"manual", "second"}
        assert len(_steps(runner)) == 2

        # report one; the other stays pending
        value = json.dumps({"outputs": {"ticket": "T-1"}})
        result, job, summary = _deploy(runner, 2, f"{steps['second']}={value}")
        assert job.rootResource.find_resource("second").attributes["ticket"] == "T-1"
        assert [s["target"] for s in _steps(runner)] == ["manual"]

        value = json.dumps({"outputs": {"ticket": "T-2"}})
        result, job, summary = _deploy(runner, 3, f"{steps['manual']}={value}")
        assert job.rootResource.find_resource("manual").attributes["ticket"] == "T-2"
        assert _outcome(job, "after") == "ok"
        assert _steps(runner) == []


def _first_json(text, start):
    """The first JSON value in ``text`` that begins with ``start``."""
    return json.JSONDecoder().raw_decode(text[text.index(start) :])[0]


def _find(node, name):
    """The status summary entry for the instance ``name``."""
    if node.get("name") == name:
        return node
    for child in node.get("children", []):
        found = _find(child, name)
        if found:
            return found
    return None


def _job_status(runner, *args):
    return json.loads(run_cmd(runner, ["job", "status", *args, "--output", "json"]).stdout)


def test_job_status_shows_the_steps_still_pending():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        run_cmd(runner, ["deploy", "--approve", "--skip-local-install"])
        found = _job_status(runner)
        assert found["phase"] == "waiting_for_caller"
        assert found["pending_steps"] == _steps(runner)
        (step,) = found["pending_steps"]
        assert step["target"] == "manual" and step["outputs_schema"]
        assert step["instructions"].startswith("Approve the DNS change")

        # another job hands out another step
        path = Path("ensemble/ensemble.yaml")
        path.write_text(path.read_text().replace("the DNS change", "the new DNS change"))
        run_cmd(runner, ["deploy", "--approve", "--skip-local-install"])
        (new_step,) = _job_status(runner)["pending_steps"]
        assert new_step["step_id"] != step["step_id"]
        assert _job_status(runner, found["job"])["pending_steps"] == []

        value = json.dumps(dict(outputs=dict(ticket="T-1")))
        result = ["--step-result", f"{new_step['step_id']}={value}"]
        run_cmd(runner, ["deploy", "--approve", "--skip-local-install", *result])
        assert _job_status(runner)["pending_steps"] == []
        # the first job still ended waiting, but its step has its result
        first = _job_status(runner, found["job"])
        assert first["phase"] == "waiting_for_caller" and first["pending_steps"] == []


def test_a_plan_with_a_step_result_is_the_expected_one():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        run_cmd(runner, ["deploy", "--approve", "--skip-local-install"])
        (step,) = _steps(runner)
        value = json.dumps(dict(outputs=dict(ticket="T-1")))
        result = ["--step-result", f"{step['step_id']}={value}", "--skip-local-install"]
        plan = run_cmd(runner, ["plan", *result]).output
        digest = plan.split("Plan digest: ")[1].split()[0]
        run_cmd(runner, ["deploy", "--approve", "--expect-plan", digest, *result])
        assert _steps(runner) == []


def test_plan_and_status_show_a_pending_step(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        step = summary["pending_steps"][0]
        step_id = step["step_id"]

        caplog.clear()
        result = run_cmd(runner, ["plan", "--output", "json"])
        plan = _first_json(result.output, "[")
        (manual,) = [node for node in plan if node["instance"] == "manual"]
        (item,) = manual["plan"][0]["sequence"]
        assert item["pending_step"] == step and item["result_reported"] is False
        messages = "\n".join(r.getMessage() for r in caplog.records)
        assert f"waiting for step {step_id}: Approve the DNS change" in messages

        caplog.clear()
        value = json.dumps({"outputs": {"ticket": "T-42"}})
        result = run_cmd(
            runner, ["plan", "--output", "json", "--step-result", f"{step_id}={value}"]
        )
        plan = _first_json(result.output, "[")
        (manual,) = [node for node in plan if node["instance"] == "manual"]
        assert manual["plan"][0]["sequence"][0]["result_reported"] is True
        messages = "\n".join(r.getMessage() for r in caplog.records)
        assert f"result reported for step {step_id}" in messages

        caplog.clear()
        result = run_cmd(runner, ["status", "--output", "json"])
        status = _first_json(result.output, "{")
        assert _find(status, "manual")["pending_steps"] == [step]
        messages = "\n".join(r.getMessage() for r in caplog.records)
        run_cmd(runner, ["status"])
        messages += "\n".join(r.getMessage() for r in caplog.records)
        assert f"configure is waiting for step {step_id}: Approve" in messages


def test_a_pending_step_matches_the_manifest_schema():
    import os

    import unfurl
    from unfurl.util import find_schema_errors
    from unfurl.yamlloader import load_yaml, yaml

    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        _deploy(runner, 1)
        with open("ensemble/ensemble.yaml") as f:
            ensemble = load_yaml(yaml, f.read())
    status = ensemble["status"]["instances"]["manual"]
    assert status["pending_steps"]["Standard.configure"]["step_id"]
    schema_path = os.path.join(os.path.dirname(unfurl.__file__), "manifest-schema.json")
    with open(schema_path) as f:
        schema = json.load(f)
    schema = dict(schema, **{"$ref": "#/definitions/instance"})
    assert not find_schema_errors(json.loads(json.dumps(status)), schema)


def _complete(runner, starttime, step, *extra):
    value = json.dumps({"outputs": {"ticket": "T-42"}})
    args = ["deploy", "--approve", *extra, "--step-result", f"{step['step_id']}={value}"]
    return run_job_cmd(runner, args, starttime)


def _step_from_forced_deploy(runner):
    """Deploy and complete the step, then hand it out again with deploy --force."""
    result, job, summary = _deploy(runner, 1)
    (step,) = summary["pending_steps"]
    _complete(runner, 2, step)
    assert _steps(runner) == []
    result, job, summary = run_job_cmd(runner, ["deploy", "--approve", "--force"], 3)
    assert _outcome(job, "manual") == "waiting"
    (step,) = summary["pending_steps"]
    return step, job.rootResource.find_resource("manual").state.name


def test_a_result_is_applied_when_change_detection_skips_the_operation():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        step, state = _step_from_forced_deploy(runner)
        # nothing changed, so only the reported result selects configure
        result, job, summary = _complete(runner, 4, step)
        assert _outcome(job, "manual") == "ok"
        assert _steps(runner) == []


def test_a_result_is_applied_to_a_waiting_create_on_a_started_instance():
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        manifest = (
            MANIFEST.replace("CHANGE", "the DNS change")
            .replace("INSTRUCTIONS", INSTRUCTIONS)
            .replace(
                "          Standard:\n            operations:\n              configure:",
                "          Standard:\n            operations:\n              create:",
                1,
            )
        )
        assert "              create:" in manifest
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(manifest)
        step, state = _step_from_forced_deploy(runner)
        assert step["operation"] == "create" and step["interface"] == "Standard"
        assert state == "creating"  # the forced create is in progress
        result, job, summary = _complete(runner, 4, step)
        assert _outcome(job, "manual") == "ok"
        assert _steps(runner) == []


def test_a_filtered_out_result_is_still_reported_as_unapplied(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        step, state = _step_from_forced_deploy(runner)
        result, job, summary = _complete(runner, 4, step, "--instance", "after")
        assert _outcome(job, "manual") is None
        assert "wasn't applied" in caplog.text
        assert [s["step_id"] for s in _steps(runner)] == [step["step_id"]]





ARTIFACT_MANIFEST = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    types:
      ManualArtifact:
        derived_from: unfurl.artifacts.TemplateOperation
        interfaces:
          Standard:
            operations:
              create:
                implementation:
                  className: tests.test_steps.ManualStepConfigurator
                inputs:
                  instructions: Install the tool, then report the ticket number.
    topology_template:
      node_templates:
        localstore:
          type: unfurl.nodes.LocalRepository
          artifacts:
            tool:
              type: ManualArtifact
              file: tool
        node1:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: tool
                  inputs:
                    done:
                      status: ok
"""


def test_an_artifact_installs_job_applies_a_result(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(ARTIFACT_MANIFEST)
        result, job, summary = _deploy(runner, 1)
        assert job.external_jobs, job.summary()
        # node1 uses the artifact, so it waits for the installation
        assert _outcome(job, "node1") is None
        assert job.status.name == "pending"
        assert summary["job"]["waiting"] == 2  # the artifact's create and its install subtask
        (step,) = summary["pending_steps"]
        assert _steps(runner) == [step]
        assert step["target"] == "install"  # the instance that installs the artifact
        result, job, summary = _complete(runner, 2, step)
        assert _steps(runner) == [], job.summary()
        assert _outcome(job, "node1") == "ok", job.summary()
        assert "isn't pending" not in caplog.text


def test_two_ensembles_give_the_same_step_different_ids():
    import io

    from unfurl.job import JobOptions, Runner
    from unfurl.yamlmanifest import YamlManifest

    manifest = MANIFEST.replace("CHANGE", "the DNS change").replace(
        "INSTRUCTIONS", INSTRUCTIONS
    )
    ids = []
    for name in ("staging", "production"):
        ensemble = manifest.replace(
            "kind: Ensemble\n",
            f"kind: Ensemble\nmetadata:\n  uri: https://example.com/{name}.git#ensemble.yaml\n",
        )
        job = Runner(YamlManifest(ensemble)).run(JobOptions(startTime=1, out=io.StringIO()))
        (step,) = job.json_summary()["pending_steps"]
        ids.append(step["step_id"])
    assert ids[0] != ids[1]


def test_a_home_projects_installation_job_applies_a_result(caplog):
    # with a home project, the artifact installs in the home ensemble
    env = dict(UNFURL_HOME="./unfurl_home")
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner, env=env)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(ARTIFACT_MANIFEST)
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1, env=env)
        (external,) = job.external_jobs
        assert "unfurl_home" in external.manifest.path
        (step,) = summary["pending_steps"]
        value = json.dumps({"outputs": {"ticket": "T-42"}})
        args = ["deploy", "--approve", "--step-result", f"{step['step_id']}={value}"]
        result, job, summary = run_job_cmd(runner, args, 2, env=env)
        assert _outcome(job, "node1") == "ok", job.summary()
        assert "pending_steps" not in summary
        assert "isn't pending" not in caplog.text


def test_a_teardown_removes_the_instances_pending_steps():
    manifest = (
        MANIFEST.replace("CHANGE", "the DNS change")
        .replace("INSTRUCTIONS", INSTRUCTIONS)
        .replace(
            "                  instructions: \"" + INSTRUCTIONS + "\"\n",
            "                  instructions: \"" + INSTRUCTIONS + "\"\n"
            "              delete:\n"
            "                implementation: Template\n"
            "                inputs:\n"
            "                  done:\n"
            "                    status: absent\n",
            1,
        )
    )
    assert "              delete:" in manifest
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(manifest)
        step, state = _step_from_forced_deploy(runner)
        assert _steps(runner) == [step]
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve"], 4)
        assert job.rootResource.find_resource("manual").status.name == "absent"
        assert _steps(runner) == []


def test_json_output_is_only_json():
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner)
        result = runner.invoke(
            cli,
            ["deploy", "--approve", "--output", "json", "--starttime", "1"],
            env=dict(UNFURL_HOME=""),
        )
        summary = json.loads(result.stdout)
        assert summary["pending_steps"]
        assert "Done, full log written to" in result.stderr


def test_the_plan_shows_each_tasks_id(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result = run_cmd(runner, ["plan", "--output", "json"])
        plan = json.loads(result.output[result.output.index("[") : result.output.rindex("]") + 1])
        planned = _find_operation(plan, "manual", "configure")
        assert len(planned["task_id"]) == 8

        caplog.clear()
        run_cmd(runner, ["plan"])
        assert f"configure (reason: add) (task {planned['task_id']})" in caplog.text
        # the same task has the same ID in another plan
        result = run_cmd(runner, ["plan", "--output", "json"])
        again = json.loads(result.output[result.output.index("[") : result.output.rindex("]") + 1])
        assert _find_operation(again, "manual", "configure")["task_id"] == planned["task_id"]


def _find_operation(plan, instance, operation):
    """The plan entry for ``operation`` on ``instance``."""
    for node in plan:
        if node.get("instance") == instance:
            stack = list(node.get("plan", []))
            while stack:
                item = stack.pop()
                if item.get("operation") == operation:
                    return item
                stack.extend(item.get("sequence", []))
    raise AssertionError(f"{operation} on {instance} isn't in the plan")


_ECHO = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        node1:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: echo hello-from-shell
"""


def test_json_output_is_only_json_with_command_output_and_without_approval():
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(_ECHO)
        # declined: no terminal, no --approve
        result = runner.invoke(
            cli,
            ["deploy", "--output", "json", "--starttime", "1"],
            env=dict(UNFURL_HOME="", UNFURL_APPROVE=""),
        )
        assert "proceed with job?" not in result.stdout
        assert "proceed with job?" in result.stderr

        result = runner.invoke(
            cli,
            ["deploy", "--approve", "--output", "json", "--starttime", "2"],
            env=dict(UNFURL_HOME=""),
        )
        assert json.loads(result.stdout)["job"]["ok"] == 1
        assert "hello-from-shell" in result.stderr


# what the manifest stores for a pending step, and what commands list


def _stored(instance="manual"):
    from unfurl.yamlloader import load_yaml, yaml

    with open("ensemble/ensemble.yaml") as f:
        ensemble = load_yaml(yaml, f.read())
    return ensemble["status"]["instances"][instance].get("pending_steps")


def _logged_change_id(target, operation):
    """The change ID jobs.tsv records for the last task that ran ``operation`` on ``target``."""
    found = None
    with open("ensemble/jobs.tsv") as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            attrs = dict(field.partition("=")[::2] for field in fields[1:])
            if attrs.get("target", "").endswith(target) and attrs.get("operation") == operation:
                found = fields[0]
    return found


def test_a_stored_step_holds_only_what_its_place_doesnt_say():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        stored = _stored()
        (listed,) = summary["pending_steps"]
        (steps_listed,) = _steps(runner)
        change_id = _logged_change_id("manual", "configure")
    (key,) = stored
    assert key == "Standard.configure"
    step = stored[key]
    assert list(step) == ["step_id", "changeId", "kind", "workflow", "instructions", "outputs_schema"]
    assert step["changeId"] == change_id
    # commands still name the target and operation, and add the change ID
    for shown in (listed, steps_listed):
        assert shown["target"] == "manual"
        assert (shown["interface"], shown["operation"]) == ("Standard", "configure")
        assert shown["step_id"] == step["step_id"]
        assert shown["changeId"] == change_id
    assert set(listed) - {"changeId"} == {
        "step_id", "target", "workflow", "interface", "operation", "instructions", "outputs_schema", "kind"
    }


def test_a_stored_step_round_trips_to_completion():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        (step,) = summary["pending_steps"]
        assert _stored()["Standard.configure"]["step_id"] == step["step_id"]
        result, job, summary = _complete(runner, 2, step)
        assert _outcome(job, "manual") == "ok"
        assert not _stored()
        assert _steps(runner) == []


def test_step_and_task_ids_dont_depend_on_the_stored_step():
    from unfurl.planrequests import task_id
    from unfurl.planrequests import short_id

    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result, job, summary = _deploy(runner, 1)
        (step,) = summary["pending_steps"]
        (task,) = [t for t in job.workDone.values() if t.target.name == "manual"]
        instructions = step["instructions"]
        expected = short_id(
            [task.target.uri, "configure", instructions, step["outputs_schema"]]
        )
        assert step["step_id"] == expected
        assert task_id(task.target, task.configSpec) == short_id([task.target.uri, "Standard.configure"])
