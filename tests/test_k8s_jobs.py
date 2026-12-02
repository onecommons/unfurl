"""How Unfurl reports Kubernetes Jobs. None of these Jobs needs an image."""

import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import pytest

from unfurl.configurators.k8s import get_job_status
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest

NS = "octest-jobs"

needs_cluster = pytest.mark.skipif(
    "k8s" in os.getenv("UNFURL_TEST_SKIP", ""), reason="UNFURL_TEST_SKIP set"
)


@pytest.mark.parametrize(
    "conditions, expected",
    [
        (None, Status.pending),
        ([("SuccessCriteriaMet", "True")], Status.pending),
        ([("FailureTarget", "True")], Status.pending),
        ([("Suspended", "True")], Status.pending),
        ([("Complete", "False")], Status.pending),
        ([("SuccessCriteriaMet", "True"), ("Complete", "True")], Status.ok),
        ([("FailureTarget", "True"), ("Failed", "True")], Status.error),
    ],
)
def test_job_status(
    conditions: Optional[List[Tuple[str, str]]], expected: Status
) -> None:
    job = dict(apiVersion="batch/v1", kind="Job", status={})
    if conditions:
        job["status"] = dict(
            conditions=[dict(type=type, status=status) for type, status in conditions]
        )
    assert get_job_status(job) == expected
    assert get_job_status(dict(job, apiVersion="example.com/v1")) is None
    for kind in "Deployment", "CronJob":
        assert get_job_status(dict(job, kind=kind)) is None


COMPLETE = "completions: 0"
FAILED = "activeDeadlineSeconds: 1"
RUNNING = "parallelism: 1"
WAIT = "{wait: true, wait_timeout: %s, wait_sleep: 1}"


def ensemble(
    spec: str, configuration: str = "{}", run_once: str = "false"
) -> str:
    return f"""
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    topology_template:
      relationship_templates:
        k8sConnection:
          default_for: ANY
          type: unfurl.relationships.ConnectsTo.K8sCluster
          properties:
            context: {{get_env: [UNFURL_TEST_KUBECONTEXT]}}
            KUBECONFIG: {{get_env: UNFURL_TEST_KUBECONFIG}}
            namespace: {NS}
      node_templates:
        a_job:
          type: unfurl.nodes.K8sJobResource
          properties:
            name: a-job
            run_once: {run_once}
            definition:
              apiVersion: batch/v1
              kind: Job
              spec:
                backoffLimit: 0
                {spec}
                template:
                  spec:
                    restartPolicy: Never
                    containers:
                      - name: main
                        image: unfurl-test/no-such-image
                        imagePullPolicy: Never
          interfaces:
            Standard:
              operations:
                configure:
                  inputs:
                    configuration: {configuration}
        dependent:
          type: tosca.nodes.Root
          requirements:
            - dependency: a_job
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: unfurl.configurators.TemplateConfigurator
                  inputs:
                    run: ran
"""


def kubectl(*args: str) -> str:
    cmd = ["kubectl"]
    if os.getenv("UNFURL_TEST_KUBECONTEXT"):
        cmd += ["--context", os.environ["UNFURL_TEST_KUBECONTEXT"]]
    if os.getenv("UNFURL_TEST_KUBECONFIG"):
        cmd += ["--kubeconfig", os.environ["UNFURL_TEST_KUBECONFIG"]]
    return subprocess.run(
        [*cmd, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def uid() -> str:
    return kubectl(
        "-n", NS, "get", "job", "a-job", "--ignore-not-found", "-o", "jsonpath={.metadata.uid}"
    )


def wait_until(condition: Callable[[], object]) -> None:
    for _ in range(60):
        if condition():
            return
        time.sleep(0.5)
    raise AssertionError("timed out")


def has_condition(name: str) -> bool:
    path = "jsonpath={.status.conditions[*].type}"
    return name in kubectl("-n", NS, "get", "job", "a-job", "-o", path).split()


@pytest.fixture
def namespace() -> Iterator[None]:
    kubectl("create", "namespace", NS)
    try:
        yield
    finally:
        kubectl("delete", "namespace", NS, "--wait=true", "--timeout=60s")


def run(
    manifest: str, workflow: str = "deploy", force: bool = False
) -> Tuple[Job, Dict[str, Status]]:
    options = JobOptions(workflow=workflow, force=force)
    job = Runner(YamlManifest(manifest)).run(options)
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    statuses = {}
    for name in "a_job", "dependent":
        instance = job.rootResource.find_instance(name)
        if instance:
            assert instance.local_status is not None
            statuses[name] = instance.local_status
    return job, statuses


def saved(job: Job) -> str:
    return job.out.getvalue()


def is_created_by_us(job: Job) -> bool:
    instance = job.rootResource.find_instance("a_job")
    return bool(instance and instance.created)


@pytest.mark.parametrize("kind", ["Job", "CronJob"])
def test_a_job_resource_must_be_a_job(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)  # the dry run writes a "planned" folder
    manifest = ensemble(RUNNING).replace("kind: Job", "kind: " + kind)
    job = Runner(YamlManifest(manifest)).run(JobOptions(dryrun=True))
    assert (job.status == Status.error) == (kind != "Job")
    assert ("must be one Kubernetes Job" in caplog.text) == (kind != "Job")


@needs_cluster
def test_a_plain_resource_can_be_a_job(namespace: None) -> None:
    manifest = ensemble(FAILED, WAIT % 90).replace("K8sJobResource", "K8sResource")
    manifest = manifest.replace("            run_once: false\n", "")
    assert run(manifest)[1]["a_job"] == Status.error


@needs_cluster
def test_a_running_job_is_pending_until_it_finishes(namespace: None) -> None:
    job, statuses = run(ensemble(RUNNING))
    assert statuses == dict(a_job=Status.pending, dependent=Status.pending)
    assert job.status == Status.error
    assert job.json_summary()["job"]["blocked"] == 1
    assert is_created_by_us(job)
    first = uid()
    assert run(saved(job), "check")[1]["a_job"] == Status.pending

    # deploying again doesn't replace it, and it's still ours
    job, statuses = run(saved(job))
    assert statuses["a_job"] == Status.pending
    assert is_created_by_us(job)
    assert uid() == first


@needs_cluster
def test_a_failed_job_is_an_error_and_is_not_rerun(namespace: None) -> None:
    job, statuses = run(ensemble(FAILED))
    assert statuses["a_job"] == Status.pending
    wait_until(lambda: has_condition("Failed"))
    first = uid()
    checked, statuses = run(saved(job), "check")
    assert statuses["a_job"] == Status.error
    for manifest in saved(job), saved(checked):
        job, statuses = run(manifest)
        assert statuses["a_job"] == Status.error
        assert statuses.get("dependent") != Status.ok
        assert job.status == Status.error
        assert uid() == first


@needs_cluster
def test_a_completed_job_is_created_again_after_it_is_deleted(namespace: None) -> None:
    job = run(ensemble(COMPLETE, WAIT % 60))[0]
    kubectl("-n", NS, "delete", "job", "a-job")
    job, statuses = run(saved(job), "check")
    assert statuses["a_job"] == Status.absent
    assert run(saved(job))[1]["a_job"] == Status.ok
    assert uid()


@needs_cluster
def test_a_run_once_job_is_not_created_again(namespace: None) -> None:
    job, statuses = run(ensemble(COMPLETE, run_once="true"))
    wait_until(lambda: has_condition("Complete"))
    job, statuses = run(saved(job))
    assert statuses == dict(a_job=Status.ok, dependent=Status.ok)

    def stays_deleted(job: Job) -> Job:
        for workflow in "check", "deploy", "check", "deploy":
            job, statuses = run(saved(job), workflow)
            assert statuses["a_job"] == Status.ok
            assert not uid()
        return job

    kubectl("-n", NS, "delete", "job", "a-job")
    job = stays_deleted(job)
    kubectl("delete", "namespace", NS, "--wait=true", "--timeout=60s")
    kubectl("create", "namespace", NS)
    job = stays_deleted(job)

    def runs_again(manifest: str, force: bool = False) -> None:
        run(manifest, force=force)
        assert uid()
        kubectl("-n", NS, "delete", "job", "a-job")

    runs_again(saved(job), force=True)
    runs_again(saved(job).replace("backoffLimit: 0", "backoffLimit: 1"))
    job, statuses = run(saved(job), "undeploy")
    assert statuses["a_job"] == Status.absent
    runs_again(saved(job))


@needs_cluster
def test_a_run_once_job_deleted_before_it_completes_is_missing(namespace: None) -> None:
    job = run(ensemble(RUNNING, run_once="true"))[0]
    kubectl("-n", NS, "delete", "job", "a-job")
    assert run(saved(job), "check")[1]["a_job"] == Status.absent


@needs_cluster
@pytest.mark.parametrize(
    "spec, expected", [(COMPLETE, Status.ok), (FAILED, Status.error)]
)
def test_waiting_stops_when_the_job_finishes(
    namespace: None, spec: str, expected: Status
) -> None:
    start = time.time()
    job, statuses = run(ensemble(spec, WAIT % 90))
    assert time.time() - start < 60
    assert statuses["a_job"] == expected
    assert (statuses.get("dependent") == Status.ok) == (expected == Status.ok)


@needs_cluster
def test_a_wait_that_times_out_leaves_the_job_running(namespace: None) -> None:
    job, statuses = run(ensemble(RUNNING, WAIT % 2))
    assert statuses["a_job"] == Status.unknown
    assert statuses.get("dependent") != Status.ok
    assert is_created_by_us(job)
    first = uid()
    assert first
    job, statuses = run(saved(job))
    assert statuses["a_job"] == Status.unknown
    assert uid() == first

    # it's ours, so a teardown deletes it
    job, statuses = run(saved(job), "undeploy")
    assert statuses["a_job"] == Status.absent
    wait_until(lambda: not uid())
