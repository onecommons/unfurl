"""
  Run a container or docker compose file on Kubernetes using Kompose

  K8sContainerHost:
    derived_from: tosca:Root
    interfaces:
      Standard:
        operations:
          configure:
            implementation: Kompose
            inputs:
              # generates a docker-compose file for conversion
              container: "{{ SELF.container }}"
              image: "{{ SELF.container_image }}" # overrides the container image
              files:
                # TODO: files that aren't named docker-compose.yml are converted to configmaps
                "docker-compose.yml": # overrides "container" and "image"
                    services:
                      app:
                        image: app:latest
                "filename.txt": contents  
              registry_url: "{{ SELF.registry_url }}"
              # if set, create a pull secret:
              registry_user: "{{ SELF.registry_user }}"
              registry_password: "{{ SELF.registry_password }}"
              # if set, creates ingress record:
              expose: true # or "foobar.example.com"
              service_name: my_service # only applies if container is used
              labels: {} # added to the docker service, see https://kompose.io/user-guide/#labels
              annotations: {} # annotations to add to the metadata section
              ingress_extras: {} # merge into ingress record
              env: {} # merged with container.environment
              overlays: {} # merged with resources
              init_containers: [] # run to completion before the container, as the pod's initContainers
              extra_containers: [] # run alongside the container, in the same pod
              protect_volumes: false # if true, teardown keeps the volume claims
Environment variables are moved to a Kubernetes Secret named after the workload ("<name>-env"), except those that already use "valueFrom".

Note overlays and extras won't be in the rendered kompose files but applied when createing the kubernetes resources to deploy

"""

from dataclasses import dataclass
from typing import cast, Union, Optional, TYPE_CHECKING, Dict, Any, List, Mapping, Sequence, Tuple
from toscaparser.elements.portspectype import PortSpec
from ..tosca_plugins.functions import to_dns_label
from ..result import Result, serialize_value
from ..configurator import TaskView, redact_partly_sensitive
from ..planrequests import ConfigurationSpecKeywords
from ..spec import EntitySpec
from .shell import ShellConfigurator, ShellInputs
from .k8s import make_pull_secret, mark_sensitive, ClusterScoped_Kinds
from ..util import UnfurlTaskError, escape_chars, which
from ..yamlloader import yaml
from ..merge import merge_dicts
from ..projectpaths import Folders
from ..support import ContainerImage, Status
from ..runtime import EntityInstance, NodeInstance
from ..logs import getLogger
from base64 import b64encode
from copy import deepcopy
import os
import os.path
import posixpath
import re
import shlex
import subprocess
from pathlib import Path

if TYPE_CHECKING:
    from ..manifest import ChangeRecordRecord


TIMEOUT = int(os.getenv("UNFURL_KOMPOSE_TIMEOUT") or 180)  # default timeout in seconds (3 minutes)
# in a dry run, the address an Ingress waits for: TEST-NET-1 (RFC 5737),
# reserved for documentation, so it never routes
DRYRUN_INGRESS_IP = "192.0.2.1"
NAMEMAX = 52  # max service name length
# a compose pull_policy, or a Kubernetes imagePullPolicy, by lowercased name
PULL_POLICIES = {
    "always": "Always",
    "never": "Never",
    "missing": "IfNotPresent",
    "if_not_present": "IfNotPresent",
    "ifnotpresent": "IfNotPresent",
}
# kompose rewrites each "$NAME" in args as Kubernetes' "$(NAME)" after compose has
# interpolated the file, so every "$" left in args was escaped and is literal
KOMPOSE_ARG_VAR = re.compile(r"\$\(([a-zA-Z0-9]*)\)")
# the first version with that rewrite
MIN_KOMPOSE_VERSION = (1, 28, 0)
# by resolved path, None if its version couldn't be parsed
_kompose_versions: Dict[str, Optional[Tuple[int, int, int]]] = {}

# the compose keys of an extra container that kompose converts, as is
EXTRA_CONTAINER_KEYS = (
    "cap_add",
    "cap_drop",
    "command",
    "entrypoint",
    "expose",
    "image",
    "mem_limit",
    "privileged",
    "read_only",
    "stdin_open",
    "tmpfs",
    "tty",
    "user",
    "working_dir",
)
# and those that Unfurl converts
EXTRA_CONTAINER_OPTIONS = (
    "container_name",
    "depends_on",
    "environment",
    "healthcheck",
    "labels",
    "path",
    "pull_policy",
    "restart",
    "shm_size",
    "volumes",
)
COMPOSE_SIZE = re.compile(r"(\d+)\s*([kmg]?)b?", re.IGNORECASE)
EXTRA_CONTAINER_PATH = re.compile(r"/[^*\s]+")

# not task.logger, which demotes warnings while rendering
logger = getLogger("unfurl")

if TYPE_CHECKING:
    from .templates.docker import unfurl_datatypes_DockerContainer

class KomposeInputs(ShellInputs):
    """
    Use kompose to render a docker-compose template to kubernetes resources

    See `kompose convert` for more information on the conversion process.

    The following inputs are supported:

    :param files: A dictionary of files to write out to the working directory.
      Each key is the filename and the value is a dictionary with a single key
      "contents" that contains the contents of the file.
    :param container: A `unfurl.nodes.Container.Application.Docker` instance
      that provides the image and other container settings.
    :param image: The name of the container image to use.
    :param registry_url: The url of the registry to pull the container image from.
    :param registry_user: The username to use when pulling the container image.
    :param registry_password: The password to use when pulling the container image.
    :param labels: A dictionary of labels to add to the kubernetes service.
    :param annotations: A dictionary of annotations to add to the kubernetes service.
    :param expose: If true, create a kubernetes ingress record. If a string,
      use that string as the host name in the ingress record.
    :param ingress_extras: Additional configuration for the ingress record.
    :param env: A dictionary of environment variables to add to the container.
    :param init_containers: Containers (in the same format as ``container``) to run to completion,
      in order, before the container starts. They are added to the workload as ``initContainers``
      and can only mount volumes that ``container`` or one of ``extra_containers`` also mounts.
    :param extra_containers: Containers (in the same format as ``container``) to run alongside the
      container, in the same pod. They start after the init containers, except those that an init
      container's ``depends_on`` names, which start before it. The containers can reach
      each other by ``container_name``, and ``container`` as "app". Set ``path`` to send the
      requests whose path starts with it to the container's first ``expose`` port.
    :param protect_volumes: If true, teardown keeps the volume claims, and the namespace and cluster
      they are in. A claim that the containers stop using is always kept.
    """
    files: Union[None, Dict[str, Dict[str, Any]]] = None
    container: Union[None, "unfurl_datatypes_DockerContainer"] = None
    image: Optional[str] = None
    service_name: Optional[str] = None
    registry_url: Optional[str] = None
    registry_user: Optional[str] = None
    registry_password: Optional[str] = None
    labels: Union[None, Dict[str, str]] = None
    annotations: Union[None, Dict[str, Any]] = None
    expose: Union[bool, str, None] = None
    ingress_extras: Union[None, Dict[str, Any]] = None
    overlays: Union[None, Dict[str, Dict[str, Any]]] = None
    env: Union[None, Dict[str, str]] = None
    init_containers: Union[None, List["unfurl_datatypes_DockerContainer"]] = None
    extra_containers: Union[None, Sequence["unfurl_datatypes_DockerContainer"]] = None
    protect_volumes: bool = False

def _get_service(compose: dict, service_name: Optional[str] = None) -> dict:
    if service_name:
        return compose["services"][service_name]
    else:
        return list(compose["services"].values())[0]


def _add_labels(service: dict, labels: dict):
    service.setdefault("labels", {}).update(labels)


def _named_volumes(volumes: Sequence[Union[str, dict]]) -> List[str]:
    """Return the named volume sources in compose ``volumes`` (not host paths or anonymous volumes)."""
    names = []
    for volume in volumes:
        if isinstance(volume, dict):
            source = volume.get("source") if volume.get("type") == "volume" else None
        else:
            source, sep, _ = volume.partition(":")
            if not sep:
                source = None
        if source and source[0] not in "/.~" and source not in names:
            names.append(source)
    return names


def render_compose(
    container: dict,
    image="",
    service_name: Optional[str] = None,
    env: Optional[dict] = None,
):
    service: Dict[str, Any] = dict(restart="always")
    service.update({k: escape_chars(v) for k, v in container.items() if v is not None})
    if image:
        service["image"] = image
    else:
        image = service.get("image", "")
    if env:
        service.setdefault("environment", {}).update(escape_chars(env))
    if not service_name:
        service_name = container.get("container_name") or ContainerImage.split(image)[0]
    # without an image the service may be unnamed; KomposeConfigurator._validate rejects it
    assert service_name or not image
    # service names are more constrained than generic kubernetes labels, treat as dns host name
    # the max is 63 but give kompose some room to append to the name
    compose = dict(
        services={cast(str, to_dns_label(service_name, max=NAMEMAX)): service}
    )
    named_volumes = _named_volumes(service.get("volumes") or [])
    if named_volumes:
        compose["volumes"] = {name: {} for name in named_volumes}
    return compose


def _kompose_version(path: str) -> Optional[Tuple[int, int, int]]:
    """Return the version of the kompose at ``path``, running ``kompose version`` once per path."""
    if path not in _kompose_versions:
        try:
            output = subprocess.run(
                [path, "version"], capture_output=True, text=True, timeout=60
            ).stdout
        except (OSError, subprocess.SubprocessError):
            output = ""
        match = re.match(r"\s*v?(\d+)\.(\d+)\.(\d+)", output)
        _kompose_versions[path] = (
            (int(match[1]), int(match[2]), int(match[3])) if match else None
        )
    return _kompose_versions[path]


def _check_kompose_version(task: TaskView, command: str) -> None:
    path = which(command)
    if not path:
        return  # running it reports that it's missing
    version = _kompose_version(os.path.realpath(path))
    required = ".".join(str(n) for n in MIN_KOMPOSE_VERSION)
    if version is None:
        logger.warning(
            'Could not determine the version of kompose at "%s": Unfurl requires kompose %s or later',
            path,
            required,
        )
    elif version < MIN_KOMPOSE_VERSION:
        found = ".".join(str(n) for n in version)
        raise UnfurlTaskError(
            task,
            f"kompose {found} is too old: Unfurl requires kompose {required} or later (found {path})",
        )


def get_ingress_extras(task, ingress_extras):
    if ingress_extras and isinstance(ingress_extras, str):
        if ingress_extras.strip():
            try:
                ingress_extras = yaml.load(ingress_extras)
            except Exception:
                raise UnfurlTaskError(
                    task, f"error parsing ingress_extras:\n{ingress_extras}"
                )
        else:
            return None
    return ingress_extras


class KomposeConfigurator(ShellConfigurator):
    # inputs that often have a sensitive value among others
    _compared_inputs = (
        "container",
        "env",
        "extra_containers",
        "files",
        "ingress_extras",
        "init_containers",
        "overlays",
    )
    _default_cmd = "kompose"
    _default_dryrun_arg = "--dry-run='client'"
    _output_dir = "kompose"

    @classmethod
    def set_config_spec_args(
        cls, kw: ConfigurationSpecKeywords, template: EntitySpec
    ) -> ConfigurationSpecKeywords:
        if not which("kompose"):
            artifact = template.find_or_create_artifact("kompose", predefined=True)
            if artifact:
                kw["dependencies"].append(artifact)
        return kw

    def _redacts(self, task: TaskView, key: str) -> bool:
        return key in self._compared_inputs

    def _redact_partly_sensitive(
        self, task: TaskView, key: str, value: Result
    ) -> Optional[object]:
        """Compare the rest of these inputs when part of one is sensitive."""
        return redact_partly_sensitive(value) if self._redacts(task, key) else None

    def check_digest(self, task: TaskView, changeset: "ChangeRecordRecord") -> bool:
        if super().check_digest(task, changeset):
            return True
        recorded = (changeset.digestKeys or "").split(",")
        if "protect_volumes" not in recorded and task.inputs.get("protect_volumes"):
            return True  # it was added after the last deploy
        missing = [
            name
            for name in self._compared_inputs
            if name in task.inputs and name not in recorded
            # an ensemble deployed before this input existed didn't record it
            and not (name == "extra_containers" and not task.inputs.get(name))
        ]
        if missing:
            # not task.logger, which lowers the level while planning
            logger.warning(
                'Can\'t tell if %s changed for "%s": sensitive values aren\'t compared. '
                "If it has other values, set a vault password and run the task to compare those. "
                "Use --force or --change-detection always to run it anyway.",
                ", ".join(missing),
                task.target.name,
            )
        return False

    def _validate(self, task, compose):
        services = isinstance(compose, dict) and compose.get("services")
        if not services:
            raise UnfurlTaskError(
                task,
                f'docker-compose.yml is invalid: "{compose}"',
            )
        service_name = list(services)[0]
        service = services[service_name]
        if not isinstance(service, dict) or not service.get("image"):
            raise UnfurlTaskError(
                task,
                f'docker-compose.yml does not specify a container image: "{compose}"',
            )
        if service_name != to_dns_label(service_name, max=NAMEMAX):
            raise UnfurlTaskError(
                task,
                f'malformed service name: "{service_name}": must not exceed {NAMEMAX} characters and match [a-z0-9]([-a-z0-9]*[a-z0-9])?',
            )
        return service_name

    def render(self, task: TaskView):
        """
        1. Render the docker_compose template if necessary
        2. Render the kubernetes resources using kompose
        3. create docker-registry pull secret
        """
        files = task.inputs.get_copy("files")
        if files and files.get("docker-compose.yml"):
            compose = files["docker-compose.yml"]
            if isinstance(compose, str):
                compose = yaml.load(compose)
            assert isinstance(compose, dict)
        else:
            container = task.inputs.get_copy("container") or {}
            assert isinstance(container, dict), type(container)
            compose = render_compose(
                container,
                task.inputs.get_copy("image"),
                task.inputs.get_copy("service_name"),
                task.inputs.get_copy("env"),
            )

        service_name = self._validate(task, compose)
        # XXX can be more than one service
        task.target.attributes["name"] = service_name

        # save in secrets folder cuz generated templates can include k8s secrets or sensitive env vars
        cwd = task.set_work_folder(Folders.tasks)
        assert cwd.pending_state
        _, cmd = self._cmd(
            task.inputs.get("command", self._default_cmd), task.inputs.get("keeplines")
        )
        if task.verbose:
            cmd.append("-v")
        main_service = _get_service(compose)
        labels = task.inputs.get_copy("labels") or {}
        for key in list(labels):
            if (
                key.startswith("kompose.service.healthcheck.liveness")
                and "healthcheck" not in main_service
            ):
                # add a default healthcheck
                main_service["healthcheck"] = dict(
                    interval="10s", timeout="10s", retries=3, start_period="30s"
                )
            if key.endswith(".http_get_port") or key.endswith(".tcp_port"):
                if labels[key] is None and main_service.get("ports"):
                    # port isn't specified, set the service's port
                    labels[key] = PortSpec.make(main_service["ports"][0])["source"]
        # kompose ignores compose's pull_policy key, so it's set with kompose's label
        labels["kompose.image-pull-policy"] = _pull_policy(
            task, main_service.pop("pull_policy", None)
        )
        # create the output directory:
        output_dir = cwd.get_current_path(self._output_dir)
        if not os.path.isdir(output_dir):
            os.makedirs(output_dir)

        registry_password = task.inputs.get("registry_password")
        if registry_password:
            pull_secret_name = f"{service_name}-rgstryscrt"
            registry_url = task.inputs.get("registry_url")
            # XXX validate registry_url, shouldn't be a full url
            registry_user = task.inputs.get("registry_user")
            pull_secret = make_pull_secret(
                pull_secret_name,
                registry_url,
                registry_user or "",
                registry_password or "",
            )
            cwd.write_file(
                pull_secret,
                f"{self._output_dir}/{pull_secret_name}.yaml",
                encoding="utf-8",
            )
            labels["kompose.image-pull-secret"] = pull_secret_name
        expose = task.inputs.get("expose")
        if expose:
            labels["kompose.service.expose"] = (
                "true" if isinstance(expose, bool) else expose
            )
        _add_labels(main_service, escape_chars(labels))
        init_containers = task.inputs.get_copy("init_containers") or []
        # init container volumes aren't compose syntax, so compare them with the unescaped paths
        volumes = [
            escape_chars(v, "$$", "$") for v in main_service.get("volumes") or []
        ]
        extra_containers, start_order = _add_extra_services(
            task,
            compose,
            service_name,
            task.inputs.get_copy("extra_containers") or [],
            init_containers,
            volumes,
        )

        # map "files" to configmap
        # XXX
        # env-file creates configmap - it'd be nice if these could be secrets instead:
        # replace configMapKeyRef with secretKeyRef
        # replace configmap kind with secret, add type: Opaque
        # kompose.volume.type	: configMap
        # if there's a volume mapping that points to file use --volumes=configMap option,
        # (see https://github.com/kubernetes/kompose/pull/1216)
        composed = serialize_value(compose, resolveExternal=True)
        task.logger.debug("writing docker-compose:\n%s", composed)
        cwd.write_file(composed, "docker-compose.yml")
        _check_kompose_version(task, cmd[0])
        result = self.run_process(cmd + ["convert", "-o", output_dir], cwd=cwd.cwd)
        ingress_extras = get_ingress_extras(
            task, task.inputs.get_copy("ingress_extras")
        )
        extras = task.inputs.get_copy("overlays") or {}
        if ingress_extras:
            extras["Ingress"] = ingress_extras
        if extras:
            task.logger.debug("setting extras to:\n%s", extras)
        if not self._handle_result(task, result, cwd.cwd):
            raise UnfurlTaskError(task, "kompose convert failed")
        if extra_containers:
            _merge_extra_containers(
                task, output_dir, service_name, volumes, extra_containers
            )
        definitions = self.save_definitions(
            task,
            output_dir,
            extras,
            init_containers,
            [volumes, *(extra.volumes for extra in extra_containers)],
            start_order,
        )
        # deleting a resource that isn't generated anymore needs its definition
        previous = task.target.attributes.get_copy("definitions") or {}
        for name in definitions:
            if name in previous and definitions[name]["kind"] in WORKLOAD_KINDS:
                _clear_removed(definitions[name], previous[name])
        dropped = {name: previous[name] for name in previous if name not in definitions}
        task.target.attributes["definitions"] = {**dropped, **definitions}
        return definitions

    def save_definitions(
        self,
        task,
        out_path,
        extras,
        init_containers: Optional[List[dict]] = None,
        volumes: Optional[List[List[str]]] = None,
        start_order: Optional[List[str]] = None,
    ):
        files = os.listdir(out_path)
        # add each file as a Unfurl k8s resource so unfurl can manage them (in particular, delete them)
        task.logger.verbose(
            "Creating Kubernetes resources from these files: %s", ", ".join(files)
        )
        definitions = {}
        previous_digests = task.target.attributes.get_copy("env_digests") or {}
        env_digests = {}
        for filename in files:
            name = Path(filename).stem
            definition = _load_resource_file(
                task, out_path, filename, extras, init_containers, volumes, start_order
            )
            secret, digest = _move_env_to_secret(
                task, definition, previous_digests.get(f"{name}-env")
            )
            if secret:
                annotations = task.inputs.get_copy("annotations")
                if annotations:
                    secret["metadata"]["annotations"] = annotations
                mark_sensitive(task, secret)
                definitions[f"{name}-env"] = secret
                env_digests[f"{name}-env"] = digest
            mark_sensitive(task, definition)
            definitions[name] = definition
        task.target.attributes["env_digests"] = env_digests
        return definitions

    def _delete_dropped(self, task: TaskView):
        """Delete the resources that a previous run generated and this one didn't, except volume claims.

        Returns whether the deletions succeeded."""
        success = True
        definitions = task.target.attributes.get_copy("definitions") or {}
        for name in [name for name in definitions if name not in task.rendered]:
            if definitions[name]["kind"] == "PersistentVolumeClaim":
                task.logger.warning(
                    'Keeping volume claim "%s": no container uses it, but it may hold data.', name
                )
                continue
            instance = task.target.root.find_instance(name)
            if instance and instance.present:
                if not instance.created or instance.is_managed() or instance.protected:
                    task.logger.verbose('Not deleting "%s": this ensemble didn\'t create it.', name)
                    continue
                request = task.create_sub_task("Standard.delete", instance, inputs={})
                subtask = request and (yield request)
                if not subtask or not subtask.result or not subtask.result.success:
                    task.logger.error('Could not delete "%s", which is no longer used.', name)
                    success = False
                    continue
                instance.local_status = Status.absent
            if isinstance(instance, NodeInstance):
                instance.forget()  # if it's generated again it's a new instance
            del definitions[name]
        task.target.attributes["definitions"] = definitions
        return success

    # XXX when updating compare resources, if nothing has yield the restart operation
    # XXX add a delete operation that deletes child resources
    def run(self, task: TaskView):
        assert task.configSpec.operation in ["configure", "create"]
        # add each file as a Unfurl k8s resource so unfurl can manage them (in particular, delete them)
        deleted = yield from self._delete_dropped(task)
        definitions = task.target.attributes["definitions"] or {}
        protected = {
            name
            for name, definition in definitions.items()
            if definition["kind"] == "PersistentVolumeClaim"
            and (name not in task.rendered or task.inputs.get("protect_volumes"))
        }
        namespace = task.target.query(".hosted_on::[.type=unfurl.nodes.K8sNamespace]")
        resources_used = _resources_used(definitions)
        first = {name for used in resources_used.values() for name in used}
        # a resource's template must exist before a workload's requirement names it
        ordered = sorted(definitions.items(), key=lambda item: (item[0] not in first, item[0]))
        jobRequest, errors = task.update_instances(
            [
                _render_template(
                    task,
                    task.target.name,
                    name,
                    definition["kind"],
                    namespace,
                    resources_used.get(name, ()),
                    name in protected,
                )
                for name, definition in ordered
            ]
        )
        if errors:
            task.logger.error(
                "Errors while creating Kubernetes resources generated by Kompose"
            )
        task.logger.verbose("Scheduling generated Kubernetes resources for deployment in namespace %s", namespace)
        # XXX:
        # errors = self.process_result_template(task, result.__dict__)
        # success = not errors
        yield self.done(task, success=deleted)

    def can_dry_run(self, task):
        return True


def standard_interface(kind: str, timeout: Optional[float]) -> dict:
    timeout = timeout or TIMEOUT
    delay = 10
    configuration: Dict[str, Union[bool, float, Dict[str, str], List[str]]] = {}
    if timeout:
        configuration.update(wait=True, wait_timeout=timeout)
    if kind == "Deployment":
        configuration["wait_condition"] = {"status": "True", "type": "Progressing"}
    inputs: dict = {"configuration": configuration}
    interface: dict = {"inputs": inputs}
    if kind == "Ingress":
        # a delete's result has no status, so only configure waits for an address
        playbook = dict(
            register="rs",
            until="rs.result.status.loadBalancer.ingress is defined",
            retries=int(timeout / delay),
            delay=delay,
        )
        interface["operations"] = dict(configure=dict(inputs=dict(playbook=playbook)))
        ingress = [dict(ip=DRYRUN_INGRESS_IP)]
        inputs["dryrun_resource"] = dict(status=dict(loadBalancer=dict(ingress=ingress)))
    return interface


WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
ENV_DIGEST_ANNOTATION = "unfurl.cloud/env-digest"
SECRET_KEY_INVALID = re.compile(r"[^-._a-zA-Z0-9]")


def _split_volume(task: TaskView, volume: Any) -> Tuple[str, str, bool]:
    if not isinstance(volume, str) or volume.count(":") not in (1, 2):
        raise UnfurlTaskError(task, f'unsupported volume for an init or extra container: "{volume}"')
    source, target, *mode = volume.split(":")
    return source, target, mode == ["ro"]


def _pull_policy(task: TaskView, policy: Optional[str]) -> str:
    """Convert compose's ``pull_policy`` to Kubernetes' ``imagePullPolicy``."""
    pull_policy = str(policy or "always")
    if pull_policy.lower() not in PULL_POLICIES:
        raise UnfurlTaskError(
            task,
            f'pull_policy "{pull_policy}" isn\'t supported on Kubernetes: use one of always, never or missing',
        )
    return PULL_POLICIES[pull_policy.lower()]


def _parse_user(task: TaskView, kind: str, user: Any) -> Tuple[int, Optional[int]]:
    uid, _, gid = str(user).partition(":")
    if not uid.isdigit() or (gid and not gid.isdigit()):
        raise UnfurlTaskError(
            task, f'{kind} container user must be numeric on Kubernetes: "{user}"'
        )
    return int(uid), int(gid) if gid else None


@dataclass
class _ExtraContainer:
    name: str
    service_name: str
    "Its name in the compose file"
    volumes: List[str]
    path: Optional[str]
    port: Optional[int]
    "The port that serves ``path``"
    shm_size: Optional[int] = None
    "The size of /dev/shm in bytes"


def _container_ports(task: TaskView, service: dict) -> List[int]:
    """Return the container ports in a compose service's ``ports`` and ``expose``."""
    ports = []
    for port in (service.get("ports") or []) + (service.get("expose") or []):
        # drop the host address of "127.0.0.1:80:8080"
        spec = port if isinstance(port, dict) else str(port).split(":")[-1].split("/")[0]
        target = str(spec["target"] if isinstance(spec, dict) else spec)
        if not target.isdigit():
            raise UnfurlTaskError(
                task, f'unsupported port when there are extra containers: "{port}"'
            )
        ports.append(int(target))
    return list(dict.fromkeys(ports))


def _parse_size(task: TaskView, size: Union[str, int]) -> int:
    """Convert a compose size such as "256mb" to bytes."""
    match = COMPOSE_SIZE.fullmatch(str(size).strip())
    if not match:
        raise UnfurlTaskError(task, f'not a valid size: "{size}"')
    return int(match[1]) * 1024 ** ["", "k", "m", "g"].index(match[2].lower())


def _depends_on(container: dict) -> Dict[str, str]:
    """Return the condition for each container in a compose ``depends_on``, by name."""
    depends_on = container.get("depends_on") or []
    if not isinstance(depends_on, Mapping):
        depends_on = dict.fromkeys(depends_on)
    return {
        to_dns_label(name): (options or {}).get("condition") or "service_started"
        for name, options in depends_on.items()
    }


def _start_order(
    task: TaskView,
    main: dict,
    init_containers: Dict[str, dict],
    extra_containers: Dict[str, dict],
) -> List[str]:
    """Return the init containers and the extra containers they wait for, in the order they start.

    Return an empty list if they don't wait for any."""
    depends = {
        name: _depends_on(container)
        for name, container in [("app", main), *init_containers.items(), *extra_containers.items()]
    }
    for name, dependencies in depends.items():
        for dependency in dependencies:
            if dependency not in depends:
                raise UnfurlTaskError(
                    task, f'container "{name}" depends on "{dependency}", which doesn\'t exist'
                )

    order: List[str] = []
    starting: List[str] = []

    def start(name: str) -> None:
        if name in order:
            return
        starting.append(name)
        for dependency in depends[name]:
            if dependency == "app":
                raise UnfurlTaskError(
                    task,
                    f'container "{name}" can\'t wait for "app": it starts after the init containers',
                )
            if dependency in starting:
                raise UnfurlTaskError(
                    task, f"containers wait for each other: {', '.join(starting)}"
                )
            start(dependency)
        starting.pop()
        order.append(name)

    previous: Optional[str] = None
    for name in init_containers:
        if previous:
            start(previous)
            if name in order:
                raise UnfurlTaskError(
                    task, f'init container "{name}" must be before the containers that wait for it'
                )
        previous = name
    if previous:
        start(previous)

    for name, dependencies in depends.items():
        for dependency, condition in dependencies.items():
            if dependency in init_containers or condition == "service_started":
                continue
            healthcheck = extra_containers.get(dependency, {}).get("healthcheck")
            if condition != "service_healthy" or dependency not in order:
                raise UnfurlTaskError(
                    task,
                    f'container "{name}" can\'t wait for "{dependency}" on Kubernetes: '
                    f'"{condition}" is only supported if it\'s "service_healthy" and an init container also waits for it',
                )
            if not _healthcheck(healthcheck or {}):
                raise UnfurlTaskError(
                    task,
                    f'container "{name}" waits for "{dependency}" to be healthy, but it has no healthcheck',
                )
    return order if any(name in extra_containers for name in order) else []


def _move_sidecars(pod_spec: dict, start_order: List[str]) -> None:
    """Move the containers in ``start_order`` to the init containers, as sidecars that keep running."""
    containers = {container["name"]: container for container in pod_spec["containers"]}
    init_containers = {init["name"]: init for init in pod_spec["initContainers"]}
    for name in start_order:
        if name in init_containers:
            continue
        sidecar = containers.pop(name)
        sidecar["restartPolicy"] = "Always"
        if "livenessProbe" in sidecar:
            # the next container starts when this succeeds
            sidecar["startupProbe"] = deepcopy(sidecar["livenessProbe"])
        init_containers[name] = sidecar
    pod_spec["containers"] = list(containers.values())
    pod_spec["initContainers"] = [init_containers[name] for name in start_order]


def _healthcheck(healthcheck: dict) -> Optional[dict]:
    """Return a ``healthcheck`` whose command kompose can convert, or None if it's disabled."""
    test = healthcheck.get("test")
    if healthcheck.get("disable") or not test or test == ["NONE"]:
        return None
    if isinstance(test, str):
        test = ["CMD-SHELL", test]
    if test[0] == "CMD-SHELL":  # kompose runs the whole string as the command's name
        test = ["CMD", "sh", "-c", *test[1:]]
    return dict(healthcheck, test=test)


def _extra_service(task: TaskView, name: str, extra: dict) -> dict:
    """Convert an extra container to a compose service, without its volumes."""
    if extra.get("ports"):
        raise UnfurlTaskError(
            task, f'extra container "{name}" can not publish ports, use expose'
        )
    unsupported = [
        key
        for key, value in extra.items()
        if value is not None
        and key not in EXTRA_CONTAINER_KEYS
        and key not in EXTRA_CONTAINER_OPTIONS
        and key != "ports"
    ]
    if unsupported:
        raise UnfurlTaskError(
            task,
            f'extra container "{name}" has settings that aren\'t supported on Kubernetes: {", ".join(unsupported)}',
        )
    if not extra.get("image"):
        raise UnfurlTaskError(task, f'extra container "{name}" must specify an image')
    if extra.get("user"):
        _parse_user(task, "extra", extra["user"])
    if extra.get("restart") not in (None, "always", "unless-stopped"):
        raise UnfurlTaskError(
            task,
            f'extra container "{name}" always restarts on Kubernetes: restart can\'t be "{extra["restart"]}"',
        )
    labels = {
        key: value
        for key, value in (extra.get("labels") or {}).items()
        if key.startswith("kompose.")
    }
    for key in labels:
        if not key.startswith("kompose.volume."):
            raise UnfurlTaskError(
                task, f'extra container "{name}" can\'t set the label "{key}"'
            )
    labels["kompose.image-pull-policy"] = _pull_policy(task, extra.get("pull_policy"))
    service = {key: extra[key] for key in EXTRA_CONTAINER_KEYS if extra.get(key) is not None}
    service.update(container_name=name, restart="always", labels=labels)
    env = {k: v for k, v in (extra.get("environment") or {}).items() if v is not None}
    if env:
        service["environment"] = env
    healthcheck = _healthcheck(extra.get("healthcheck") or {})
    if healthcheck:
        service["healthcheck"] = healthcheck
    return service


def _add_extra_services(
    task: TaskView,
    compose: dict,
    main_name: str,
    extra_containers: List[dict],
    init_containers: List[dict],
    main_volumes: List[Any],
) -> Tuple[List[_ExtraContainer], List[str]]:
    """Add the extra containers to ``compose`` for kompose to convert, each as a service.

    Return them and the names of the containers that start before the main one, if any are extra."""
    if not extra_containers:
        return [], []
    main_service = compose["services"][main_name]
    init_names = [
        to_dns_label(init.get("container_name") or f"init-{index}")
        for index, init in enumerate(init_containers)
    ]
    taken = ["app", main_name, to_dns_label(main_service.get("container_name") or main_name)]
    taken += init_names
    used_ports = _container_ports(task, main_service)
    extras: List[_ExtraContainer] = []
    services: List[dict] = []
    for index, container in enumerate(extra_containers):
        name = to_dns_label(container.get("container_name") or f"extra-{index}")
        if name in taken:
            raise UnfurlTaskError(task, f'two containers are named "{name}"')
        taken.append(name)
        services.append(_extra_service(task, name, container))
        ports = _container_ports(task, container)
        for port in ports:
            if port in used_ports:
                raise UnfurlTaskError(
                    task,
                    f'port {port} of extra container "{name}" is already used: containers share their ports on Kubernetes',
                )
        used_ports += ports
        path = container.get("path")
        if path and not EXTRA_CONTAINER_PATH.fullmatch(path):
            raise UnfurlTaskError(task, f'not a valid path: "{path}"')
        if path and not ports:
            raise UnfurlTaskError(
                task, f'extra container "{name}" has a path so it must expose a port'
            )
        service_name = cast(str, to_dns_label(f"{main_name}-{name}", max=NAMEMAX))
        if service_name in compose["services"]:
            raise UnfurlTaskError(task, f'two services are named "{service_name}"')
        volumes = container.get("volumes") or []
        shm_size = container.get("shm_size")
        extras.append(
            _ExtraContainer(
                name,
                service_name,
                volumes,
                path,
                ports[0] if ports else None,
                None if shm_size is None else _parse_size(task, shm_size),
            )
        )

    start_order = _start_order(
        task,
        main_service,
        dict(zip(init_names, init_containers)),
        {extra.name: container for extra, container in zip(extras, extra_containers)},
    )
    # its containers aren't compose services with those names, so kompose can't find them
    main_service.pop("depends_on", None)
    _share_volumes(task, main_service, main_volumes, extras, services)
    for extra, service in zip(extras, services):
        compose["services"][extra.service_name] = escape_chars(service)
        for volume in _named_volumes(extra.volumes):
            compose.setdefault("volumes", {}).setdefault(volume, {})
    return extras, start_order


def _mounts(task: TaskView, volumes: List[Any]) -> List[Tuple[str, str, bool]]:
    return [
        _split_volume(task, volume)
        for volume in volumes
        if isinstance(volume, str) and volume.count(":") in (1, 2)
    ]


def _share_volumes(
    task: TaskView,
    main_service: dict,
    main_volumes: List[Any],
    extras: List[_ExtraContainer],
    services: List[dict],
) -> None:
    """Set each volume on the first service that mounts it, so kompose creates one claim for it.

    It's read-only if no container writes to it."""
    main_mounts = _mounts(task, main_volumes)
    extra_mounts = [[_split_volume(task, v) for v in extra.volumes] for extra in extras]
    writable = {
        source
        for mounts in [main_mounts, *extra_mounts]
        for source, _, read_only in mounts
        if not read_only
    }
    if main_mounts:
        main_service["volumes"] = [
            volume[: -len(":ro")]
            if isinstance(volume, str)
            and volume.endswith(":ro")
            and escape_chars(volume, "$$", "$").split(":")[0] in writable
            else volume
            for volume in main_service["volumes"]
        ]
    seen = {source for source, _, _ in main_mounts}
    for mounts, service in zip(extra_mounts, services):
        volumes = []
        for source, target, _ in mounts:
            if source not in seen:
                seen.add(source)
                volumes.append(f"{source}:{target}" + ("" if source in writable else ":ro"))
        if volumes:
            service["volumes"] = volumes


def _merge_extra_containers(
    task: TaskView,
    out_path: str,
    main_name: str,
    main_volumes: List[Any],
    extras: List[_ExtraContainer],
) -> None:
    """Move the extra containers from the workloads kompose generated for them to the main one."""
    generated: Dict[Tuple[str, str], Tuple[Path, dict]] = {}
    for path in Path(out_path).iterdir():
        definition = yaml.load(path.read_text())
        kind = "workload" if definition["kind"] in WORKLOAD_KINDS else definition["kind"]
        generated[kind, definition["metadata"]["name"]] = path, definition

    workload_path, workload = generated["workload", main_name]
    pod_spec = workload["spec"]["template"]["spec"]
    for extra in extras:
        path, definition = generated["workload", extra.service_name]
        extra_spec = definition["spec"]["template"]["spec"]
        pod_spec["containers"].extend(extra_spec["containers"])
        extra_volumes = extra_spec.get("volumes") or []
        if extra_volumes:
            pod_spec.setdefault("volumes", []).extend(extra_volumes)
        if any("persistentVolumeClaim" in volume for volume in extra_volumes):
            if workload["kind"] == "DaemonSet" or workload["spec"].get("replicas", 1) > 1:
                raise UnfurlTaskError(
                    task,
                    f'extra container "{extra.name}" has a volume so there can\'t be more than one replica',
                )
            if workload["kind"] == "Deployment":
                # or an update starts a second pod that uses the same files.
                # Kubernetes rejects Recreate if it keeps the default rollingUpdate
                workload["spec"]["strategy"] = dict(type="Recreate", rollingUpdate=None)
        if extra.shm_size is not None:
            shm = f"{extra.service_name}-shm"
            memory = dict(medium="Memory", sizeLimit=str(extra.shm_size))
            pod_spec.setdefault("volumes", []).append(dict(name=shm, emptyDir=memory))
            extra_spec["containers"][0].setdefault("volumeMounts", []).append(
                dict(mountPath="/dev/shm", name=shm)
            )
        path.unlink()
        if ("Service", extra.service_name) in generated:
            generated["Service", extra.service_name][0].unlink()

    claims: Dict[str, str] = {}
    all_volumes = [main_volumes, *(extra.volumes for extra in extras)]
    for container, volumes in zip(pod_spec["containers"], all_volumes):
        by_path = {m["mountPath"]: m for m in container.get("volumeMounts") or []}
        for source, target, read_only in _mounts(task, volumes):
            mount = by_path.get(target) or by_path.get(posixpath.normpath(target))
            if mount:
                claims.setdefault(source, mount["name"])
            else:
                mount = dict(mountPath=target, name=claims[source])
                container.setdefault("volumeMounts", []).append(mount)
            if read_only:
                mount["readOnly"] = True

    names = ["app", *(extra.name for extra in extras)]
    pod_spec["hostAliases"] = [dict(ip="127.0.0.1", hostnames=names)]
    _write_definition(workload_path, workload)

    service_path, service = generated.get(("Service", main_name), (None, None))
    for extra in extras:
        if extra.path:
            ingress_path, ingress = generated.get(("Ingress", main_name), (None, None))
            if not service_path or not service or not ingress_path or not ingress:
                raise UnfurlTaskError(
                    task,
                    f'extra container "{extra.name}" has a path so the main container needs a port and "expose" must be set',
                )
            _add_path(task, service, ingress, extra)
            _write_definition(service_path, service)
            _write_definition(ingress_path, ingress)
    policy = _network_policy(main_name, workload, service)
    _write_definition(Path(out_path) / f"{main_name}-networkpolicy.yaml", policy)


def _write_definition(path: Path, definition: dict) -> None:
    with open(path, "w") as f:
        yaml.dump(definition, f)


def _add_path(task: TaskView, service: dict, ingress: dict, extra: _ExtraContainer) -> None:
    """Route requests for the container's path to it."""
    ports = service["spec"]["ports"]
    if any(port["port"] == extra.port for port in ports):
        raise UnfurlTaskError(
            task,
            f'port {extra.port} of extra container "{extra.name}" is already published by the main container',
        )
    ports.append(dict(name=str(extra.port), port=extra.port, targetPort=extra.port))
    backend = dict(service=dict(name=service["metadata"]["name"], port=dict(number=extra.port)))
    for rule in ingress["spec"]["rules"]:
        rule["http"]["paths"].insert(
            0, dict(path=extra.path, pathType="Prefix", backend=backend)
        )


def _network_policy(name: str, workload: dict, service: Optional[dict]) -> dict:
    """Return a NetworkPolicy that only lets other pods connect to the ports the service publishes."""
    ports = [
        dict(protocol=port.get("protocol", "TCP"), port=port["targetPort"])
        for port in (service["spec"]["ports"] if service else [])
    ]
    return dict(
        apiVersion="networking.k8s.io/v1",
        kind="NetworkPolicy",
        metadata=dict(name=name),
        spec=dict(
            podSelector=dict(matchLabels=dict(workload["spec"]["selector"]["matchLabels"])),
            policyTypes=["Ingress"],
            ingress=[dict(ports=ports)] if ports else [],
        ),
    )


def _render_init_containers(
    task: TaskView, init_containers: List[dict], volumes: List[List[str]], pod_spec: dict
) -> List[dict]:
    """Convert compose-style container specs to Kubernetes initContainers that share the pod's volumes.

    ``volumes`` has the compose volumes of each of the pod's containers."""
    claims = {}
    for pod_container, container_volumes in zip(pod_spec["containers"], volumes):
        mount_names = {
            mount["mountPath"]: mount["name"]
            for mount in pod_container.get("volumeMounts") or []
        }
        for source, target, _ in _mounts(task, container_volumes):
            if target in mount_names:
                claims[source] = mount_names[target]
    rendered = []
    for index, init in enumerate(init_containers):
        if init.get("ports") or init.get("expose"):
            raise UnfurlTaskError(task, "init containers can not publish ports")
        if not init.get("image"):
            raise UnfurlTaskError(task, "init containers must specify an image")
        container: Dict[str, Any] = dict(
            name=to_dns_label(init.get("container_name") or f"init-{index}"),
            image=init["image"],
        )
        if init.get("entrypoint"):
            container["command"] = list(init["entrypoint"])
        command = init.get("command")
        if command:
            container["args"] = shlex.split(command) if isinstance(command, str) else list(command)
        env = init.get("environment") or {}
        if env:
            container["env"] = [
                dict(name=name, value=str(value))
                for name, value in env.items()
                if value is not None
            ]
        if init.get("user"):
            uid, gid = _parse_user(task, "init", init["user"])
            context = dict(runAsUser=uid)
            if gid is not None:
                context["runAsGroup"] = gid
            container["securityContext"] = context
        mounts = []
        for volume in init.get("volumes") or []:
            source, target, read_only = _split_volume(task, volume)
            if source not in claims:
                raise UnfurlTaskError(
                    task,
                    f'init container volume "{volume}" must also be mounted by the container or an extra container on Kubernetes',
                )
            mount: Dict[str, Any] = dict(mountPath=target, name=claims[source])
            if read_only:
                mount["readOnly"] = True
            mounts.append(mount)
        if mounts:
            container["volumeMounts"] = mounts
        rendered.append(container)
    return rendered


def _pod_spec(definition: dict) -> Optional[dict]:
    spec = definition.get("spec") or {}
    if definition["kind"] == "Pod":
        return spec
    if definition["kind"] == "CronJob":
        spec = (spec.get("jobTemplate") or {}).get("spec") or {}
    return (spec.get("template") or {}).get("spec")


def _load_resource_file(
    task,
    out_path,
    filename,
    extras: Dict[str, Any],
    init_containers: Optional[List[dict]] = None,
    volumes: Optional[List[List[str]]] = None,
    start_order: Optional[List[str]] = None,
):
    with open(Path(out_path) / filename) as f:
        definition_str = f.read()
    definition = yaml.load(definition_str)
    assert isinstance(definition, dict)
    pod_spec = _pod_spec(definition)
    if pod_spec:
        for container in pod_spec.get("containers") or []:
            if container.get("args"):
                container["args"] = [KOMPOSE_ARG_VAR.sub(r"$\1", arg) for arg in container["args"]]
    if init_containers and pod_spec and definition["kind"] in WORKLOAD_KINDS:
        pod_spec["initContainers"] = _render_init_containers(
            task, init_containers, volumes or [], pod_spec
        )
        if start_order and "hostAliases" in pod_spec:  # the workload with the extra containers
            _move_sidecars(pod_spec, start_order)
    if extras and definition["kind"] in extras:
        definition = cast(dict, merge_dicts(definition, extras[definition["kind"]]))
    annotations = task.inputs.get("annotations")
    if annotations:
        definition.setdefault("metadata", {}).setdefault("annotations", {}).update(
            annotations
        )
    return definition


def _move_env_to_secret(
    task: TaskView, definition: dict, previous_digest: Optional[str]
) -> Tuple[Optional[dict], Optional[str]]:
    """Replace the values of a workload's environment variables with references to a Secret.

    Return the Secret and the digest of its values, if there are any."""
    pod_spec = _pod_spec(definition)
    if not pod_spec:
        return None, None
    secret_name = f"{definition['metadata']['name']}-env"
    data: Dict[str, str] = {}
    for field in ("containers", "initContainers"):
        for container in pod_spec.get(field) or []:
            for env in container.get("env") or []:
                if env.get("value") is None:
                    continue
                # "/" isn't allowed in a key and "." is, but isn't in a container's name
                key = SECRET_KEY_INVALID.sub("_", f"{container['name']}.{env['name']}")
                data[key] = b64encode(str(env["value"]).encode()).decode()
                env["valueFrom"] = dict(secretKeyRef=dict(name=secret_name, key=key))
                # not deleted: applying is a patch, and Kubernetes rejects
                # valueFrom beside a value left by an earlier version of Unfurl
                env["value"] = ""
    if not data:
        return None, None
    digest = task._manifest.digest_secrets(secret_name, data) or _next_run(previous_digest)
    if definition["kind"] in WORKLOAD_KINDS:
        # pods don't restart when a Secret changes, so change their template too
        metadata = definition["spec"]["template"].setdefault("metadata", {})
        if not metadata.get("annotations"):
            metadata["annotations"] = {}
        metadata["annotations"][ENV_DIGEST_ANNOTATION] = digest
    metadata = dict(name=secret_name)
    secret = dict(apiVersion="v1", kind="Secret", metadata=metadata, type="Opaque", data=data)
    return secret, digest


def _next_run(previous: Optional[str]) -> str:
    """Return a digest that always differs from ``previous``."""
    # there's no vault password to digest the values with, so assume that they changed
    match = re.fullmatch(r"run-(\d+)", previous or "")
    return f"run-{int(match[1]) + 1 if match else 1}"


def _resources_used(definitions: Mapping[str, Mapping]) -> Dict[str, List[str]]:
    """Map each workload's resource name to those of its pods' claims, Secret and NetworkPolicy."""
    claims = {
        definition.get("metadata", {}).get("name"): name
        for name, definition in definitions.items()
        if definition.get("kind") == "PersistentVolumeClaim"
    }
    used: Dict[str, List[str]] = {}
    for name, definition in definitions.items():
        if definition.get("kind") != "Secret" and f"{name}-env" in definitions:
            used.setdefault(name, []).append(f"{name}-env")
        if definition.get("kind") not in WORKLOAD_KINDS:
            continue
        policy = f"{definition.get('metadata', {}).get('name')}-networkpolicy"
        if policy in definitions:
            used.setdefault(name, []).append(policy)
        pod_spec = ((definition.get("spec") or {}).get("template") or {}).get("spec") or {}
        for volume in pod_spec.get("volumes") or []:
            claim = (volume.get("persistentVolumeClaim") or {}).get("claimName")
            if claim in claims:
                used.setdefault(name, []).append(claims[claim])
    return used


def _clear_removed(workload: dict, previous: dict) -> None:
    """Set what ``previous`` has and ``workload`` doesn't to empty, because an update ignores missing keys."""
    pod_spec, old_pod_spec = (d["spec"]["template"]["spec"] for d in (workload, previous))
    for key in ("initContainers", "volumes", "hostAliases"):
        if key in old_pod_spec:
            pod_spec.setdefault(key, [])
    if "strategy" in previous["spec"]:
        workload["spec"].setdefault("strategy", None)


def _render_template(
    task: TaskView,
    rname: str,
    name: str,
    kind: str,
    namespace: Optional[EntityInstance],
    dependencies: Sequence[str] = (),
    protected: bool = False,
) -> dict:
    expr = dict(eval=f"::{rname}::definitions::{name}")
    if kind in ClusterScoped_Kinds:
        type="unfurl.nodes.K8sRawResource"
        namespace = None
    elif kind == "Secret":
        type="unfurl.nodes.K8sSecretResource"
    else:
        type ="unfurl.nodes.K8sResource"

    interface = standard_interface(kind, task.configSpec.timeout)
    if kind in WORKLOAD_KINDS or kind == "Service":
        # replace its lists when updating it: merging them keeps the containers, ports and
        # volumes that were removed, and adds new init containers after the ones that wait for them
        interface["inputs"]["configuration"]["merge_type"] = ["merge"]
    if name in (task.target.attributes.get("env_digests") or {}):
        interface["inputs"]["env_digest"] = dict(eval=f"::{rname}::env_digests::{name}")
    spec = dict(
        name=name,
        template=dict(
            type=type,
            properties=dict(definition=expr),
            interfaces=dict(Standard=interface),
        ),
        protected=protected,
    )
    requirements: List[dict] = []
    if namespace:
        requirements.append({"host": namespace.name})
    else:
        spec["parent"] ="SELF"
    # created before the workload and, on teardown, deleted after it: Kubernetes
    # keeps a claim a running pod mounts until the pod is gone
    requirements.extend({"dependency": name} for name in dependencies)
    if requirements:
        cast(dict, spec["template"])["requirements"] = requirements
    return spec