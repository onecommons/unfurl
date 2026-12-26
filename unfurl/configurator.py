# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
import inspect
import math
import re
import time
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Dict,
    Generator,
    List,
    MutableMapping,
    Optional,
    Tuple,
    Union,
    ValuesView,
    cast,
    MutableSequence,
)
from typing_extensions import TypeGuard
from collections.abc import Mapping
import base64
import os
import copy
from tosca import ToscaInputs, ToscaOutputs
from toscaparser.elements.interfaces import OperationDef
from toscaparser.properties import Property
from .logs import (
    UnfurlLogger,
    Levels,
    LogExtraLevels,
    SensitiveFilter,
    is_sensitive,
    truncate,
)

if TYPE_CHECKING:
    from .manifest import Manifest, ChangeRecordRecord
    from .job import ConfigTask, Job


from .support import (
    AttributeManager,
    NodeState,
    Status,
    ResourceChanges,
    Priority,
    Reason,
    find_connection,
    set_context_vars,
    get_Self,
    is_template,
    _validation_mode,
)
from .result import (
    ChangeRecord,
    ValueSource,
    _Missing,
    InertValue,
    serialize_value,
    ChangeAware,
    Results,
    ResultsMap,
    get_digest,
    is_sensitive_schema,
    Result,
    ResultsItem,
)
from .util import (
    ChainMap,
    register_class,
    validate_schema,
    UnfurlTaskError,
    UnfurlAddingResourceError,
    filter_env,
    to_enum,
    wrap_sensitive_value,
    sensitive,
)
from . import merge
from .eval import Ref, SafeRefContext, _map_value, map_value, RefContext
from .runtime import (
    ListedStep,
    StoredStep,
    ArtifactInstance,
    EntityInstance,
    HasInstancesInstance,
    NodeInstance,
    RelationshipInstance,
    CapabilityInstance,
    Operational,
    TopologyInstance,
)
from .yamlloader import yaml
from .projectpaths import WorkFolder, Folders
from .planrequests import (
    ConfigurationSpecKeywords,
    TaskRequest,
    JobRequest,
    ConfigurationSpec,
    _find_implementation,
    create_task_request,
    find_operation_host,
    conflicting_asdf_version,
    get_artifact_installer_name,
    create_instance_from_spec,
    short_id,
)
from .spec import find_env_vars, EntitySpec, ArtifactSpec

import logging

# Tell mypy the logger is of type UnfurlLogger
logger = cast(UnfurlLogger, logging.getLogger("unfurl.task"))


class Cancel:
    """Sent to a resumed task's configurator to signal cancellation.

    Attributes:
        reason: Why the task was cancelled (e.g. ``"job timeout"``).
        timeout: Elapsed seconds from task start to the deadline that triggered
            cancellation. Zero if no deadline was set.
    """

    def __init__(self, reason: str = "", timeout: float = 0):
        self.reason = reason
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"Cancel({self.reason!r})"


Usage = Dict[str, Union[int, float]]
"What a task consumed: an amount for each meter, like ``{\"input_tokens\": 1200}``."

_METER_NAME = re.compile(r"[a-z][a-z0-9_]*\Z")


def usage_error(usage: Mapping[str, Union[int, float]]) -> Optional[str]:
    """Why ``usage`` isn't a valid usage map, or None if it is."""
    for name, amount in usage.items():
        if not isinstance(name, str) or not _METER_NAME.match(name):
            return f"meter name {name!r} must be lowercase letters, digits and underscores, starting with a letter"
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            return f"meter {name}: {amount!r} isn't a number"
        if amount < 0 or not math.isfinite(amount):
            return f"meter {name}: {amount!r} must be zero or more"
    return None


def add_usage(total: Usage, usage: Mapping[str, Union[int, float]]) -> None:
    """Add each of ``usage``'s amounts to ``total``."""
    for name, amount in usage.items():
        total[name] = total.get(name, 0) + amount


class ConfiguratorResult:
    """
    Represents the result of a task that ran.

    See :py:meth:`TaskView.done` for more documentation.
    """

    def __init__(
        self,
        success: bool,
        modified: Optional[bool],
        status: Optional[Status] = None,
        result: Optional[Union[dict, str]] = None,
        outputs: Optional[dict] = None,
        exception: Optional[UnfurlTaskError] = None,
        resume: bool = False,
        waiting: bool = False,
        usage: Optional[Usage] = None,
    ) -> None:
        self.modified = modified
        self.status = to_enum(Status, status)
        self.result = result
        self.success = success
        self.outputs = outputs
        self.exception = exception
        self.resume = resume
        self.resume_after: float = 0  # monotonic timestamp; 0 means resume immediately
        # the operation didn't run and isn't an error: its result has to come from outside the job
        self.waiting = waiting
        self.usage = usage

    def __str__(self) -> str:
        result = (
            ""
            if self.result is None
            else truncate(str(SensitiveFilter.redact(self.result)), 240, "...")
        )
        return (
            "changes: "
            + (
                " ".join(
                    filter(
                        None,
                        [
                            self.success and "success" or "",
                            self.modified and "modified" or "",
                            self.status is not None and self.status.name or "",
                        ],
                    )
                )
                or "none"
            )
            + "\n   "
            + result
        )


class AutoRegisterClass(type):
    def __new__(mcls, name: str, bases: tuple, dct: dict) -> "type":
        cls = type.__new__(mcls, name, bases, dct)
        if cls.short_name:  # type: ignore
            name = cls.short_name  # type: ignore
        elif name.endswith("Configurator"):
            name = name[: -len("Configurator")]
        if name:
            register_class(cls.__module__ + "." + cls.__name__, cls, name)
        return cls


def _short_digest(digest: str) -> str:
    """6 base32 characters of a hex digest, enough to tell which value changed."""
    return base64.b32encode(bytes.fromhex(digest)).decode().lower()[:6]


def redact_partly_sensitive(value: Result) -> Optional[object]:
    """Return a map or list as it's saved in a change record if only part of it is sensitive, otherwise None."""
    if not isinstance(value.resolved, (Mapping, MutableSequence)) or isinstance(
        value.resolved, sensitive
    ):
        return None
    redacted = SensitiveFilter.sanitize_value(
        serialize_value(value, redact=True, inert=True)
    )
    # sensitive values that weren't decrypted are loaded as this text too
    return redacted if sensitive.redacted_str in str(redacted) else None


def _combine_digests(digests: List[str]) -> str:
    return get_digest(digests) if len(digests) > 1 else digests[0]


def _matches_record(changeset: "ChangeRecordRecord", forms: List[List[str]]) -> bool:
    """Does the record's digest match its keys' digests, each key in any of these forms?"""
    if any(changeset.digestValue == _combine_digests(form) for form in forms):
        return True
    parts = changeset.digestParts.split(",") if changeset.digestParts else []
    if len(parts) != len(forms[0]):
        return False
    chosen = []
    for i, part in enumerate(parts):
        found = next((form[i] for form in forms if _short_digest(form[i]) == part), None)
        if found is None:
            return False
        chosen.append(found)
    # the parts are short: confirm with the full digest
    return changeset.digestValue == _combine_digests(chosen)


def _template_source(value: Result) -> Optional[str]:
    """Return the template a value was rendered from, unless the template itself is sensitive."""
    source = value.original if isinstance(value, ResultsItem) else None
    if is_template(source) and not is_sensitive(source):
        return source
    return None


class Configurator(metaclass=AutoRegisterClass):
    """
    Base class for implementing `Configurators`.
    Subclasses should at least implement a :py:meth:`~Configurator.run`, for example:

    .. code-block:: python

        class MinimalConfigurator(Configurator):
            def run(self, task):
                assert self.can_run(task)
                return Status.ok

    """

    short_name: Optional[str] = None
    """shortName can be used to customize the "short name" of the configurator
    as an alternative to using the full name ("module.class") when setting the implementation on an operation.
    (Titlecase recommended)"""

    exclude_from_digest: Tuple[str, ...] = ()

    attribute_output_metadata_key: Optional[str] = None

    meters: ClassVar[Tuple[str, ...]] = ()
    """The meters this configurator's tasks can report usage on. A budget on one of them pauses the tasks that :py:meth:`task_meters` gives it for."""

    __is_generator: Optional[bool] = None

    @classmethod
    def set_config_spec_args(
        cls, kw: ConfigurationSpecKeywords, template: EntitySpec
    ) -> ConfigurationSpecKeywords:
        return kw

    @classmethod
    def get_dry_run(cls, inputs, template: EntitySpec) -> bool:
        # default: defer to mock implementation if present otherwise defer to runtime check (can_dry_run())
        return False

    def __init__(self, *args: ToscaInputs, **kw) -> None:
        self._inputs: Dict[str, Any] = ToscaInputs._get_inputs(*args, **kw)

    def task_meters(self, task: "TaskView") -> Tuple[str, ...]:
        """The meters ``task`` can use, whose budgets can pause it: :py:attr:`meters` unless overridden."""
        return self.meters

    def _run(self, task: "TaskView") -> Generator:
        # internal function to convert user defined run() to a generator
        result = self.run(task)
        if isinstance(result, ConfiguratorResult):
            yield result
        elif isinstance(result, Status):
            yield task.done(None, None, result)
        elif isinstance(result, (bool, type(None))):
            yield task.done(result)
        elif isinstance(result, ToscaOutputs):
            yield task.done(None, outputs=result.to_yaml())
        else:
            raise UnfurlTaskError(task, "configurator.run() returned a bad value")

    def _is_generator(self):
        if self.__is_generator is None:
            self.__is_generator = inspect.isgeneratorfunction(self.run)
        return self.__is_generator

    def get_generator(self, task: "TaskView") -> Generator:
        if self._is_generator():
            return self.run(task)  # type: ignore
        else:
            return self._run(task)

    def render(self, task: "TaskView") -> Any:
        """
        This method is called during the planning phase to give the configurator an
        opportunity to do early validation and error detection and generate any plan information or configuration files that the user may want to review before the running the deployment task.

        Property access and writes will be tracked and used to establish dynamic dependencies between instances so the plan can be ordered properly. Any updates made to instances maybe reverted if it has dependencies on attributes that might be changed later in the plan, so this method should be idempotent.

        Returns:
            The value returned here will subsequently be available as ``task.rendered``
        """
        return None

    # yields a JobRequest, TaskRequest or a ConfiguratorResult
    def run(
        self, task: "TaskView"
    ) -> Union[Generator, ConfiguratorResult, Status, bool, ToscaOutputs]:
        """
        Subclasses of Configurator need to implement this method.
        It should perform the operation specified in the :class:`ConfigurationSpec`
        on the :obj:`task.target`. It can be either a generator that yields one or more :class:`JobRequest` or :class:`TaskRequest`
        or a regular function.

        Args:
            task (:class:`TaskView`): The task currently running.

        Yields:
            Optionally ``run`` can yield either a :class:`JobRequest`, :class:`TaskRequest` to run subtasks
            and finally a :class:`ConfiguratorResult` when done or to request resumption after yielding.

        Returns:
            If ``run`` is not defined as a generator it must return either a :py:class:`~unfurl.support.Status`, a ``bool`` or a :class:`ConfiguratorResult` to indicate if the task succeeded and any changes to the target's state.
        """
        yield task.done(False)
        return False

    def can_dry_run(self, task: "TaskView") -> bool:
        """
        Returns whether this configurator can handle a dry-runs for the given task.
        (And should check :attr:`.TaskView.dry_run` in during run().

        Args:
            task (:obj:`TaskView`): The task about to be run.

        Returns:
            bool
        """
        return self.get_dry_run(task.inputs, task.target.template)

    def can_run(self, task: "TaskView") -> Union[bool, str]:
        """
        Return whether or not the configurator can execute the given task
        depending on if this configurator support the requested action and parameters
        and given the current state of the target instance?
        Called right before running the task, so the task will have already been rendered.

        Args:
            task (:class:`TaskView`): The task that is about to be run.

        Returns:
            (bool or str): Should return True or a message describing why the task couldn't be run.
        """
        return True

    def should_run(self, task: "TaskView") -> Union[bool, Priority]:
        """Does this configuration need to be run? Called before rendering the task."""
        return task.configSpec.should_run()

    def _exclude_input(self, name: str, task: "TaskView"):
        if name == "arguments":
            return True
        if name in self.exclude_from_digest:
            return True
        return is_sensitive_schema(task.configSpec.input_defs or {}, name)

    def _redact_partly_sensitive(
        self, task: "TaskView", key: str, value: Result
    ) -> Optional[object]:
        """Return what to digest for an input or dependency with a sensitive value in it, or None to leave it out."""
        return redact_partly_sensitive(value)

    def _redacts(self, task: "TaskView", key: str) -> bool:
        """Does ``_redact_partly_sensitive`` handle this input or dependency?"""
        return False

    def _recorded_source(self, task: "TaskView", key: str) -> Optional[str]:
        """Return the unevaluated template of an input or dependency, if it is one, without rendering it."""
        if self._redacts(task, key):
            return None
        if "::" in key:
            path, _, name = key.rpartition("::")
            found = Ref(path).resolve(task.inputs.context, wantList="instance")
            if len(found) != 1 or not isinstance(found[0], EntityInstance):
                return None
            original = found[0].attributes.get_original(name)
        else:
            original = task.inputs.get_original(key)
        if is_template(original) and not is_sensitive(original):
            return original
        return None

    def _digested_form(
        self, task: "TaskView", key: str, value: Result
    ) -> Optional[object]:
        """Return what to digest in place of a sensitive value, or None to leave it out."""
        redacted = self._redact_partly_sensitive(task, key, value)
        if redacted is None and is_sensitive(value):
            return _template_source(value)
        return redacted

    def digest_planned_inputs(self, task: "TaskView") -> Dict[str, str]:
        """The digest of each input that was read to plan the task. A sensitive input's digest is of its template, or it's left out."""
        resolved = dict(cast("ConfigTask", task)._resolved_inputs)
        if task._inputs is not None:
            resolved.update(task._inputs.get_resolved())
        digests: Dict[str, str] = {}
        for name, value in resolved.items():
            if self._exclude_input(name, task):
                continue
            compared: Optional[object] = self._digested_form(task, name, value)
            if compared is None and not is_sensitive(value.resolved):
                compared = value
            if compared is not None:
                digests[name] = get_digest(compared, manifest=task._manifest)
        return digests

    def save_digest(self, task: "TaskView") -> Dict[str, str]:
        """
        Generate a compact, deterministic representation of the current configuration.
        This is saved in the job log and used by `check_digest` in subsequent jobs to
        determine if the configuration changed the operation needs to be re-run.

        The default implementation calculates a SHA1 digest of the values of the inputs
        that where accessed while that task was run, with the exception of
        the input parameters listed in `exclude_from_digest`.

        Args:
            task (:class:`TaskView`) The task that executed this operation.

        Returns:
            Dict[str, str]: Any key that starts with "digest" are saved in the task log entry and passed back to `check_digest`.
        """
        from .yamlmanifest import YamlManifest

        # XXX might throw AttributeError
        inputs = cast("ConfigTask", task)._resolved_inputs

        manifest = task._manifest
        vault = manifest.manifest.vault if isinstance(manifest, YamlManifest) else None
        has_vault_password = bool(vault and vault.secrets)
        keys: List[str] = []
        values: List[Any] = []
        # sensitive values that are left out or only compared in their redacted form
        secret_keys: List[str] = []
        for name, input_result in inputs.items():
            if self._exclude_input(name, task):
                if name != "arguments" and name not in self.exclude_from_digest:
                    secret_keys.append(name)
                continue
            value: Any = input_result
            redacted = self._digested_form(task, name, input_result)
            if redacted is not None or is_sensitive(input_result.resolved):
                # sensitive values are always redacted so no point in including them in the digest
                # (for cleaner output and security-in-depth)
                # (see below for why a vault password is needed)
                secret_keys.append(name)
                value = redacted if has_vault_password else None
                if value is None:
                    continue
            keys.append(name)
            values.append(value)
        changed = set(task._resourceChanges.get_changes_as_expr())
        for dep in task.dependencies:
            assert isinstance(dep, Dependency)
            if not isinstance(dep.expr, str):
                continue
            if dep.write_only:
                # include values that were set but might not have changed
                changed.add(dep.expr)
            elif dep.expected:
                result: Any = dep.expected
                redacted = self._digested_form(task, dep.expr, dep.expected)
                if redacted is not None or is_sensitive(result):
                    # without a vault password its sensitive values reload as "<<REDACTED>>",
                    # so a task that reads them isn't safe to rerun
                    secret_keys.append(dep.expr)
                    result = redacted if has_vault_password else None
                # make sure the instance in the expression is persisted
                if result is not None and Ref(dep.expr).resolve(
                    SafeRefContext(task.target), wantList="instance"
                ):
                    keys.append(dep.expr)
                    values.append(result)

        if keys:
            digests = [get_digest(v, manifest=task._manifest) for v in values]
            inputdigest = get_digest(digests) if len(digests) > 1 else digests[0]
        else:
            inputdigest = ""
            digests = []

        digest = dict(
            digestKeys=",".join(keys),
            digestValue=inputdigest,
            digestPut=",".join(changed),
            values=",".join(digests),
        )
        if digests:
            digest["digestParts"] = ",".join(_short_digest(d) for d in digests)
        if secret_keys:
            digest["digestSecretKeys"] = ",".join(secret_keys)
        task.logger.debug(
            "digest for %s: %s=%s (%s)",
            task.target.name,
            digest["digestKeys"],
            inputdigest,
            digests,
        )
        if changed:
            task.logger.debug(
                "digestPut for %s: %s", task.target.name, digest["digestPut"]
            )
        return digest

    def check_digest(self, task: "TaskView", changeset: "ChangeRecordRecord") -> bool:
        """
        Examine the previous :class:`ChangeRecord` generated by the previous time this operation
        was performed on the target instance and return whether it should be rerun or not.

        The default implementation recalculates the digest of input parameters that
        were accessed in the previous run.

        Args:
            task (:class:`TaskView`): The task that might execute this operation.
            changeset (:class:`ChangeRecordRecord`): The task that might execute this operation.

        Returns:
            bool: True if configuration's digest has changed, False if it is the same.
        """
        _parameters: str = changeset.digestKeys
        if not _parameters:
            task.logger.debug(
                "skipping digest check for %s, previous task did not record any changes",
                task.target.name,
            )
            return False
        current_inputs = {
            k: v
            for k, v in [(k, self._exclude_input(k, task)) for k in task.inputs.keys()]
            if v is not True
        }
        task.logger.debug("checking digest for %s: %s", task.target.name, _parameters)
        old_keys = _parameters.split(",")
        old_inputs = {
            key
            for key in old_keys
            if "::" not in key and self._exclude_input(key, task) is not True
        }
        if old_inputs - current_inputs.keys():
            # an old input was removed
            task._changed_keys = sorted(old_inputs - current_inputs.keys())
            task.logger.verbose(
                "digest keys changed for %s: these inputs were removed: %s",
                task.target.name,
                old_inputs - current_inputs.keys(),
            )
            return True
        # only resolve the inputs and dependencies that were resolved before
        # inputs should be lazily resolved by the task, so we need to avoid resolving them all now
        # (we also won't know if there are new dependencies until the task runs)
        results: List[Result] = []
        # results with a sensitive template's source in place of its value
        compared: List[Result] = []
        # results with nothing redacted, for the second comparison
        revealable: List[Result] = []
        ctx = task.inputs.context
        # inputs and dependencies saved in a redacted form or by their template's source
        secret_keys = set(changeset.digestSecretKeys.split(","))
        for key in old_keys:
            recorded = self._recorded_source(task, key) if key in secret_keys else None
            if recorded is not None:
                # compare the template's text: rendering it now could fail (e.g. an
                # outputsTemplate that reads the task's stdout)
                results.append(Result(recorded))
                compared.append(results[-1])
                revealable.append(results[-1])
                continue
            if "::" in key:
                found = Ref(key).resolve(ctx, wantList="result")
                # resolve_one semantics but with a Result (in order to preserve external values)
                if len(found) != 1:
                    results.append(Result(found if found else None))
                    compared.append(results[-1])
                    revealable.append(results[-1])
                    continue
                result = found[0]
            else:
                result = task.inputs._getresult(key)
            redacted = self._redact_partly_sensitive(task, key, result)
            results.append(result if redacted is None else Result(redacted))
            source = self._digested_form(task, key, result) if redacted is None else None
            compared.append(results[-1] if source is None else Result(source))
            revealable.append(result)
        new_inputs = current_inputs.keys() - old_inputs
        resolved = task.inputs.get_resolved()
        if new_inputs and new_inputs.intersection(resolved):
            # a new input was added and accessed while resolving old inputs and dependencies
            # XXX this check is incomplete if another new input is accessed while the task runs
            task._changed_keys = sorted(new_inputs.intersection(resolved))
            task.logger.verbose(
                "Digest keys changed: old %s, new %s",
                old_inputs,
                current_inputs,
            )
            return True

        def digest_each(values: List[Result], reveal: bool) -> List[str]:
            return [
                get_digest(
                    v, manifest=task._manifest, redact=False, inert=True, reveal=reveal
                )
                for v in values
            ]

        digests = digest_each(compared, False)
        newDigest = _combine_digests(digests)
        # note: digestValue attribute is set in Manifest.load_config_change
        mismatch = changeset.digestValue != newDigest
        # each key's digests, in each form a record can have saved it in
        forms = [digests]
        if mismatch:
            # A recorded value wasn't sensitive when the task ran, but it can be now: a template's
            # result is, if a map it reads has a sensitive value that was already evaluated,
            # and so is a key read from a sensitive map. Compare its text too.
            # Don't log or save these digests, the text can have a secret in it.
            forms.append(digest_each(revealable, True))
            # a record saved before the inert parts of a template's result were left out
            live = [
                Result(v.external.get()) if isinstance(v.external, InertValue) else v
                for v in compared
            ]
            if any(a is not b for a, b in zip(live, compared)):
                forms.append(digest_each(live, False))
            mismatch = not _matches_record(changeset, forms)
        values_mismatch = None
        if mismatch and "use_changelog" in _validation_mode:
            values_mismatch = self._check_values(task, changeset, old_keys, results)
            if values_mismatch is None:
                task.logger.debug("could not load changeset")
            else:
                mismatch = values_mismatch
        if mismatch:
            parts = changeset.digestParts.split(",")
            if len(parts) == len(old_keys):  # records from before it was added don't have it
                task._changed_keys = [
                    key
                    for i, (key, part) in enumerate(zip(old_keys, parts))
                    if part not in (_short_digest(form[i]) for form in forms)
                ]
            task.logger.verbose(
                "Digests didn't match for %s: old %s, new %s",
                _parameters,
                changeset.digestValue,
                newDigest,
            )
            task.logger.debug("New digests were: %s", digests)
        elif values_mismatch is None:
            task.logger.debug("Digests matched")
        return mismatch

    def _check_values(
        self,
        task: "TaskView",
        changeset: "ChangeRecordRecord",
        old_keys: List[str],
        results: List[Result],
    ) -> Optional[bool]:
        """
        Load changes from a job file and compare them with the task's current values.

        Returns:
          bool: True if changes were detected, False otherwise.
        """
        from .yamlmanifest import YamlManifest

        if not isinstance(task._manifest, YamlManifest):
            return None
        # NB: we depend on loading from vault encrypted yaml to see which values are sensitive
        job_changes = task._manifest.load_full_change_record(changeset)
        if not job_changes:
            return None
        old_val: Any = None
        changed = False
        for key, new_val in zip(old_keys, results):
            match = ""
            if "::" in key:
                for dep in job_changes.dependencies:
                    dep = cast(Dependency, dep)
                    dep.target = task.target
                    if dep.expr == key:
                        old_val = dep.expected
                        match = "dependency"
                        break
                else:
                    task.logger.debug("Couldn't find dependency %s", key)
                    changed = True
            elif job_changes.inputs:
                old_val = job_changes.inputs[key]
                match = "input"

            if match:
                new_data = serialize_value(new_val, redact=False, inert=True)
                old_data = serialize_value(old_val, redact=False, inert=True)
                if old_data != new_data:
                    changed = True
                    task.logger.debug(
                        f"{match} changed: %s\nold: %s\nnew: %s",
                        key,
                        old_data,
                        new_data,
                    )
        if not changed:
            msg = "Digest was wrong, no changed detected."
            task.logger.verbose(msg)
            if "use_changelog_error" in _validation_mode:
                raise UnfurlTaskError(task, msg)
        return changed


class MockConfigurator(Configurator):
    def run(self, task: "TaskView") -> Generator:
        yield task.done(True)

    def can_dry_run(self, task: "TaskView") -> bool:
        return True


class _ConnectionsMap(Dict[str, RelationshipInstance]):
    def by_type(self) -> ValuesView[RelationshipInstance]:
        # return unique connection by type
        # reverse so nearest relationships replace less specific ones that have matching names
        # XXX why is rel sometimes a Result?
        by_type = {  # the list() is for Python 3.7
            (
                rel.resolved.template.global_type
                if isinstance(rel, Result)
                else rel.template.global_type
            ): rel
            for rel in reversed(list(self.values()))
        }
        return by_type.values()

    def copy(self):
        return self

    def __missing__(self, key: str) -> RelationshipInstance:
        # the more specific connections are inserted first so this should find
        # the most relevant connection of the given type
        for value in self.values():
            # XXX why is value sometimes a Result?
            if isinstance(value, Result):
                value = value.resolved
            # hackish: match the local name of type
            if key == value.type.rpartition(".")[2]:
                return value
            if value.template.is_compatible_type(key):
                return value
        raise KeyError(key)


class TaskLoggerAdapter(logging.LoggerAdapter, LogExtraLevels):
    def log(self, level, msg, *args, **kwargs):
        """
        Delegate a log call to the underlying logger, after adding
        contextual information from this adapter instance.
        """
        # we override this instead of process() because we need to change the log level
        # note that `self.extra` does NOT replace kwargs['extra']
        if self.isEnabledFor(level):
            task = cast(TaskView, self.extra)
            # e.g. Task configure for test-node (reason: missing)
            task_id = f"{task.configSpec.operation} for {task.target.name}"
            if task.reason:
                task_id += f" (reason: {task.reason})"
            if task._rendering:
                msg = f"Rendering task {task_id} (errors expected): {msg}"
                if level >= Levels.VERBOSE:  # suppress logger severity when rendering
                    level = Levels.VERBOSE
            else:
                msg = f"Task {task_id}: {msg}"
            self.logger.log(level, msg, *args, **kwargs)


_initializing_environ = object()


def listed_step(target: str, key: str, step: StoredStep) -> ListedStep:
    """A stored pending step as commands list it: with the name of its ``target`` and the interface and operation its ``key`` names."""
    interface, _, operation = key.rpartition(".")
    step_id, workflow = step["step_id"], step.get("workflow")
    if step.get("kind") == "pause":  # a pause shows its kind right after its ID
        listed = ListedStep(
            step_id=step_id,
            kind="pause",
            target=target,
            workflow=workflow,
            interface=interface,
            operation=operation,
        )
    else:
        listed = ListedStep(
            step_id=step_id,
            target=target,
            workflow=workflow,
            interface=interface,
            operation=operation,
        )
    if "instructions" in step:
        listed["instructions"] = step["instructions"]
    if "outputs_schema" in step:
        listed["outputs_schema"] = step["outputs_schema"]
    if "kind" in step and "kind" not in listed:
        listed["kind"] = step["kind"]
    if "changeId" in step:
        listed["changeId"] = step["changeId"]
    return listed


def is_listed_step(result: Union[dict, str, None]) -> TypeGuard[ListedStep]:
    """Whether a task's ``result`` is the step it handed out."""
    return isinstance(result, dict) and "step_id" in result and "operation" in result


class TaskView:
    """The interface presented to configurators.

    The following public attributes are available:

    Attributes:
        target: The instance this task is operating on.
        configSpec (ConfigurationSpec)
        reason (str): The reason this operation was planned. See :class:`~unfurl.support.Reason`
        cwd (str): Current working directory
        dry_run (bool): Dry run only
        verbose (int): Verbosity level set for this job (-1 error, 0 normal, 1 verbose, 2 debug)
    """

    def __init__(
        self,
        manifest: "Manifest",
        configSpec: ConfigurationSpec,
        target: EntityInstance,
        reason: Optional[str] = None,
        dependencies: Optional[List["Operational"]] = None,
    ) -> None:
        # public:
        self.configSpec = configSpec
        self.target = target
        self.reason = reason
        self.logger = TaskLoggerAdapter(logger, self)  # type: ignore
        self.cwd: str = os.path.abspath(self.target.base_dir)
        self.rendered: Any = None
        self.dry_run: Optional[bool] = None
        self.verbose = 0  # set by ConfigView
        # private:
        self._errors: List[
            UnfurlTaskError
        ] = []  # UnfurlTaskError objects appends themselves to this list
        self._inputs: Optional[ResultsMap] = None
        self._manifest = manifest
        self.messages: List[Any] = []
        self._addedResources: List[NodeInstance] = []
        self._dependenciesChanged = False
        self._changed_keys: List[str] = []  # set by check_digest()
        self.dependencies: List["Operational"] = dependencies or []
        self._resourceChanges = ResourceChanges()
        self._workFolders: Dict[str, WorkFolder] = {}
        self._failed_paths: List[str] = []
        self._rendering = False
        self._execute_op: Optional[OperationDef] = None
        self._artifact: Optional[ArtifactInstance] = None
        # (_environ type is object because of _initializing_environ)
        self._environ: Optional[object] = None
        self._attributeManager: AttributeManager = None  # type: ignore
        self.job: Optional["Job"] = None
        # public:
        self.operation_host: Optional[HasInstancesInstance] = find_operation_host(
            target, configSpec.operation_host
        )

    @property
    def environ(self) -> Dict[str, str]:
        """The environment variables for this task.

        Returns:
            Dict[str, str]: cached copy of `self.get_environment(False) <TaskView.get_environment>`
        """
        if self._inputs is None or self._environ is _initializing_environ:
            # not ready yet
            return self.target.environ
        if self._environ is None:
            self._environ = _initializing_environ
            self._environ = self.get_environment(False)
        return cast(Dict[str, str], self._environ)

    def set_envvars(self) -> None:
        """
        Update os.environ with the task's environment variables and save the current one so it can be restored by `restore_envvars`.
        """
        self.inputs  # until they exist, `environ` is the target's
        self.target.apex.set_envvars(self.environ, self)

    def restore_envvars(self) -> None:
        """Restore the os.environ to the environment's state before this task ran."""
        self.target.apex.restore_envvars(self)

    @property
    def inputs(self) -> ResultsMap:
        """
        Exposes inputs and task settings as expression variables, so they can be accessed like:

        eval: $inputs::param

        or in jinja2 templates:

        {{ inputs.param }}
        """
        if self._inputs is None:
            assert self._attributeManager
            root = self.target.root
            active = root.attributeManager
            if active is not self._attributeManager:
                # a finished task never gets another turn, so build with its manager during this one
                assert self._finished, f"{self} isn't the task that is running"
                root.set_attribute_manager(self._attributeManager)
            ctx = self.target.attributes.context
            ctx.task = self
            ctx.referenced = self._attributeManager.tracker
            relationship = None
            if isinstance(self.target, RelationshipInstance):
                relationship = self.target
                if self.target.target:
                    target: EntityInstance = self.target.target
                else:
                    target = self.target.root
            else:
                target = self.target
            HOST = (target.parent or target).attributes
            ORCHESTRATOR = target.root.find_instance_or_external("localhost")
            vars: Dict[str, Any] = dict(
                task=self.get_settings(),
                connections=self._get_connections(),
                SELF=self.target.attributes,
                HOST=HOST,
                ORCHESTRATOR=ORCHESTRATOR and ORCHESTRATOR.attributes or {},
                OPERATION_HOST=self.operation_host
                and self.operation_host.attributes
                or {},
            )
            set_context_vars(vars, target.root)
            vars["Self"] = get_Self(ctx)
            if relationship:
                if relationship.source:
                    vars["SOURCE"] = relationship.source.attributes  # type: ignore
                vars["TARGET"] = target.attributes
            # expose inputs lazily to allow self-reference
            ctx.vars = vars
            self._artifact = artifact = self._get_artifact()

            if self.configSpec.artifact and self.configSpec.artifact.base_dir:
                ctx.base_dir = self.configSpec.artifact.base_dir
            elif self.configSpec.base_dir:
                ctx.base_dir = self.configSpec.base_dir
            self._inputs = self._to_resultsmap(ctx)
            if artifact:
                vars["implementation"] = artifact
                artifact.attributes.context.vars = self._inputs.context.vars
            else:
                vars["implementation"] = None
            vars["inputs"] = self._inputs
            vars["arguments"] = dict(eval="$inputs::arguments")
            if active is not self._attributeManager:
                root.set_attribute_manager(active)
        return self._inputs

    @property
    def _finished(self) -> bool:
        """Whether the task has ended and won't run again."""
        return False

    def _get_artifact(self) -> Optional[ArtifactInstance]:
        artifact = None
        if self.configSpec.artifact and self.configSpec.artifact.parentNode:
            parent = self.target.root.find_instance(
                self.configSpec.artifact.parentNode.nested_name
            )
            if parent:
                artifact = parent.artifacts.get(self.configSpec.artifact.name)
                if not artifact:
                    artifact = ArtifactInstance(
                        self.configSpec.artifact.name,
                        template=self.configSpec.artifact,
                        parent=parent,
                    )
        return artifact

    def _to_resultsmap(self, ctx: RefContext) -> ResultsMap:
        inputs: MutableMapping = self.configSpec.inputs
        artifact = self._artifact
        if artifact:
            # copy the ChainMap and insert inputs at the beginning
            attributes = artifact.attributes
            defs = artifact.template.propertyDefs.copy()
            self._execute_op = _find_implementation(
                "unfurl.interfaces.Executable", "execute", artifact.template, True
            )
            if self.configSpec.input_defs:
                defs.update(self.configSpec.input_defs)
            inputs = ChainMap(inputs, attributes)
        else:
            defs = self.configSpec.input_defs or {}
        mode = os.getenv("UNFURL_VALIDATION_MODE")
        validate = not (mode is not None and "nopropcheck" in mode)
        rm = ResultsMap(inputs, ctx, validate, defs)
        if "arguments" not in rm:
            # add to inputs as lazily evaluated expression function
            # (the "_arguments" eval function calls ctx._task._arguments())
            # this way "arguments" is recorded as a input digest key when accessed
            rm._attributes["arguments"] = dict(eval=dict(_arguments=None))
        return rm

    def _match_metadata_key(self, name, val):
        # check this metadata should be applied to this task's operation
        # if its value is a bool return that
        # if its value is a string or a list of strings, compare with the artifact name
        # and matching metadata on the operation or the artifact's execute operation if it set
        if not val:
            return False
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            val = [val]
        if self._artifact and self._artifact.name in val:
            return True

        def match_keys(keys):
            if keys:
                if isinstance(keys, str):
                    return keys in val
                for key in keys:
                    if key in val:
                        return True
            return False

        if self.configSpec.metadata:
            if match_keys(self.configSpec.metadata.get(name)):
                return True
        if match_keys(
            self._execute_op
            and self._execute_op.metadata
            and self._execute_op.metadata.get(name)
        ):
            return True
        return False

    def _get_inputs_from_properties(
        self, attributes: ResultsMap, name: str
    ) -> Dict[str, Any]:
        return {
            p.name: attributes[p.name]
            for p in attributes.defs.values()
            if p.schema.get("metadata", {}).get(name)
        }

    def _arguments(self) -> MutableMapping[str, Any]:
        """
        Return the "arguments" variable.

        The item sources from lowest to highest priority are:
        * inputs set on the artifact's execute operation
        * artifact properties with the ToscaInputs._metadata_key (input_match)
        * target properties with ToscaInputs._metadata_key
        * operation inputs listed in "arguments" metadata key, if set
        * if "arguments" metadata key is missing, operation inputs with the same name as above inputs or the execute operation's input defs
        """
        key = ToscaInputs._metadata_key
        if self._execute_op and self._execute_op.inputs:
            execute_inputs = self._execute_op.inputs
        else:
            execute_inputs = {}
        if self._artifact:  # simple match
            execute_inputs.update(
                self._get_inputs_from_properties(self._artifact.attributes, key)
            )
            # don't include artifact properties:
            op_inputs = cast(ChainMap, self.inputs._attributes)._maps[0]
        else:
            op_inputs = self.inputs
        # full match
        execute_inputs.update(
            {
                p.name: self.target.attributes[p.name]
                for p in self.target.attributes.defs.values()
                if self._match_metadata_key(key, p.schema.get("metadata", {}).get(key))
            }
        )
        if self.configSpec.arguments is not None:
            # these are from input names listed in the operation's "arguments" metadata
            execute_names = set(self.configSpec.arguments)
        else:
            input_defs = self._execute_op and self._execute_op.input_defs
            execute_names = set(execute_inputs) | set(input_defs or [])
        # operation inputs override execute inputs
        for name in execute_names:
            if name in op_inputs:
                execute_inputs[name] = self.inputs[name]
        if self._inputs and self._execute_op:
            # create a ResultsMap now to enable validation
            # otherwise _eval_ref_results() will create one without validation
            return ResultsMap(
                execute_inputs,
                self._inputs.context,
                self._inputs.validate,
                self._execute_op.get_declared_inputs(),
            )
        return execute_inputs

    @property
    def vars(self) -> dict:
        """
        A dictionary of the same variables that are available to expressions when evaluating inputs.
        """
        return self.inputs.context.vars

    @property
    def connections(self) -> _ConnectionsMap:
        return self.inputs.context.vars["connections"]

    @staticmethod
    def _get_connection(
        source: HasInstancesInstance,
        target: Union[
            "NodeInstance",
            "ArtifactInstance",
            "CapabilityInstance",
            "RelationshipInstance",
        ],
        seen: dict,
    ) -> None:
        if source is target:
            return None
        for rel in source.get_requirements(target):
            if id(rel) not in seen:
                seen[id(rel)] = rel

    def _get_connections(self) -> _ConnectionsMap:
        """
        Build a dictionary of connections by looking for instances that the task's implementation
        might to connect to (transitively following the target's hostedOn relationship)
        and adding any connections (relationships) that the operation_host has with those instances.
        Then add any default connections, prioritizing default connections to those instances.
        (Connections that explicitly set a ``default_for`` key that matches those instances.)
        """
        seen: Dict[int, Any] = {}
        target = self.target.owner
        ancestors = [target]
        if isinstance(target, NodeInstance):
            # hosted_on navigates across topologies
            ancestors.extend(target.hosted_on)
        for parent in ancestors:
            # XXX include explicit relationships on host requirement too
            for rel in parent.get_default_relationships():
                if id(rel) not in seen:
                    seen[id(rel)] = rel
            if self.operation_host and not isinstance(parent, TopologyInstance):
                assert isinstance(
                    parent,
                    (
                        NodeInstance,
                        ArtifactInstance,
                        CapabilityInstance,
                        RelationshipInstance,
                    ),
                ), parent
                self._get_connection(self.operation_host, parent, seen)

        # reverse so nearest relationships replace less specific ones that have matching names
        connections = _ConnectionsMap(
            (rel.name, rel) for rel in reversed(seen.values())
        )
        return connections

    def _find_relationship_env_vars(self) -> dict:
        """
        Collect any environment variables set by the connections returned by ``_get_connections()``.

        Motivating example:
        Consider an operation whose target is a Kubernetes cluster hosted on GCP.
        The operation_host's connections to those instances might set KUBECONFIG and GOOGLE_APPLICATION_CREDENTIALS
        respectively and the operation's implementation will probably need both those set when it executes.
        """
        env = {}
        for rel in self.connections.by_type():  # only one per connection type
            env.update(rel.merge_props(find_env_vars, True))

        return env

    def _get_asdf_paths(self) -> List[str]:
        """The directories of the asdf tools this task needs at another version than the one installed by default."""
        paths: List[str] = []
        artifacts = list(self.configSpec.dependencies or [])
        if self.configSpec.artifact:
            artifacts.append(self.configSpec.artifact)
        for artifact in artifacts:
            host = (
                find_operation_host(self.target, self.configSpec.operation_host)
                or self.target.apex
            )
            version = conflicting_asdf_version(
                artifact, host.root.find_instance(get_artifact_installer_name(artifact))
            )
            if version:
                data_dir = os.getenv("ASDF_DATA_DIR") or os.path.expanduser("~/.asdf")
                path = os.path.join(
                    data_dir, "installs", artifact.file, version, "bin"
                )
                if os.path.isdir(path):
                    paths.append(path)
                else:
                    self.logger.warning(
                        "%s %s isn't installed at %s, using the version on the PATH",
                        artifact.file,
                        version,
                        path,
                    )
        return paths

    def get_environment(self, addOnly: bool, env: Optional[dict] = None) -> dict:
        """Return a dictionary of environment variables applicable to this task.

        Args:
          addOnly (bool): If addOnly is False all variables in the current os environment will be included
              otherwise only variables added will be included.

        Returns:
           :dict:

        See `Environment Variables` for a description of how the environment variables are determined.
        """
        if env is None:
            env = self.target.environ

        asdf_paths = self._get_asdf_paths()
        if asdf_paths:
            path = os.pathsep.join([*asdf_paths, env.get("PATH", "")])
            env = dict(env, PATH=path)

        # build rules by order of preference (last overrides first):
        # 1. ensemble's environment
        # 2. variables set by connections
        # 3. operation's environment

        rules = self._find_relationship_env_vars()
        if self.configSpec.environment:
            rules.update(self.configSpec.environment)

        # apply rules
        # NB: Context.environ() calls TaskView.environ() which calls this method during initiation
        # If an expression being evaluated below invokes Context.environ a task error will be raised
        rules = serialize_value(
            map_value(rules, self.inputs.context), resolveExternal=True
        )
        env = filter_env(rules, env, addOnly=addOnly)
        if asdf_paths:
            env.setdefault("PATH", path)  # missing if addOnly

        # add the variables required by TOSCA 1.3 spec
        targets: List[str] = []
        if (
            isinstance(self.target, RelationshipInstance)
            and self.target.capability
            and self.target.target
        ):
            targets = [
                c.tosca_id
                for c in self.target.target.get_capabilities(
                    self.target.capability.template.name
                )
            ]
            env.update(
                dict(
                    TARGETS=",".join(targets),
                    TARGET=self.target.target.tosca_id,
                )
            )
            if self.target.source:
                env["SOURCES"] = ",".join(
                    [
                        r.tosca_id
                        for r in self.target.source.get_requirements(
                            self.target.template.name
                        )
                    ]
                )
                env["SOURCE"] = self.target.source.tosca_id
        return env

    def get_settings(self) -> dict:
        return dict(
            verbose=self.verbose,
            name=self.configSpec.name,
            dryrun=self.dry_run,
            workflow=self.configSpec.workflow,
            operation=self.configSpec.operation,
            timeout=self.configSpec.timeout,
            target=self.target.name,
            reason=self.reason,
            cwd=self.cwd,
        )

    @staticmethod
    def find_connection(
        ctx: RefContext,
        target: EntityInstance,
        relation: str = "tosca.relationships.ConnectsTo",
    ) -> Optional[RelationshipInstance]:
        """
        Find a relationship that this task can use to connect to the given instance.
        First look for relationship between the task's target instance and the given instance.
        If none is found, see if there a default connection of the given type.

        Args:
            target (NodeInstance): The instance to connect to.
            relation (str, optional): The relationship type. Defaults to ``tosca.relationships.ConnectsTo``.

        Returns:
            RelationshipInstance or None: The connection instance.
        """
        return find_connection(ctx, target, relation)

    def sensitive(self, value: object) -> Union[sensitive, object]:
        """Mark the given value as sensitive. Sensitive values will be encrypted or redacted when outputed.

        Returns:
          sensitive: A copy of the value converted the appropriate subtype of :class:`unfurl.logs.sensitive` value or the value itself if it can't be converted.

        """
        return wrap_sensitive_value(value)

    def add_message(self, message: object) -> None:
        self.messages.append(message)

    def find_instance(self, name: str) -> Optional[NodeInstance]:
        root = self.target.root
        if root:
            return cast(Optional[NodeInstance], root.find_instance_or_external(name))
        return None

    # XXX
    # def pending(self, modified=None, sleep=100, waitFor=None, outputs=None):
    #     """
    #     >>> yield task.pending(60)
    #
    #     set modified to True to advise that target has already been modified
    #
    #     outputs to share operation outputs so far
    #     """

    def _is_sensitive_output(self, key: str) -> bool:
        if is_sensitive_schema(self.configSpec.output_defs or {}, key):
            return True
        mapping = self.configSpec.outputs.get(key)
        if isinstance(mapping, dict):
            mapping = mapping.get("mapping")
        if isinstance(mapping, list) and mapping:
            mapping = mapping[-1]
        attribute = mapping if isinstance(mapping, str) else key
        return is_sensitive_schema(self.target.template.attributeDefs, attribute)

    def _set_outputs(self, outputs: Dict[str, Any]) -> None:
        metadata_key = self.configurator.attribute_output_metadata_key  # type: ignore
        for key, value in outputs.items():
            mapping = self.configSpec.outputs.get(key)
            if isinstance(mapping, dict):  # output type definition
                # XXX validate output value with output property
                mapping = mapping.get("mapping")
            if mapping:
                invalid = False
                if isinstance(mapping, list):
                    # XXX support more TOSCA mapping forms, e.g. to capabilities
                    # (see 3.6.15 Attribute Mapping definitions in TOSCA 1.3 spec)
                    if len(mapping) == 2 and mapping[0] == "SELF":
                        mapping = mapping[1]
                    else:
                        invalid = True
                if not isinstance(mapping, str):
                    invalid = True
                if invalid:
                    UnfurlTaskError(
                        self,
                        f"invalid or unsupported mapping for output '{key}': {mapping}",
                    )
                elif mapping == ".status":
                    if value:
                        self.target.local_status = to_enum(Status, value)
                elif mapping == ".state":
                    if value:
                        self.target.state = to_enum(NodeState, value)
                else:
                    self.target.attributes[mapping] = value
            else:
                attr_def = self.target.template.attributeDefs.get(key)
                if attr_def and (metadata := attr_def.schema.get("metadata")):
                    mkey = ToscaOutputs._metadata_key
                    metadata_value = metadata.get(mkey)
                    if self._match_metadata_key(mkey, metadata_value):
                        self.target.attributes[key] = value
                    elif metadata_key:
                        metadata_value = metadata.get(metadata_key)
                        if self._match_metadata_key(metadata_key, metadata_value):
                            self.target.attributes[key] = value

    def suspend(
        self,
        modified: Optional[bool] = None,
        status: Optional[Status] = None,
        pause: float = 0,
        usage: Optional[Usage] = None,
    ) -> ConfiguratorResult:
        """Yield this to pause the task for later resume without finishing.

        The job loop will re-enter the generator on a subsequent cycle,
        sending ``None`` (to continue) or a :class:`Cancel` (to abort).

        >>> signal = yield task.suspend()

        Args:
          modified (bool): (optional) indicates whether the instance was modified so far.
          status (Status): (optional) set if the operation changed the operational status.
          pause (float): (optional) minimum seconds to wait before re-entering.
              If 0, the task resumes on the next cycle.
          usage (dict): (optional) What the operation consumed so far, as in :py:meth:`done`.
              The job adds up the usage of each result the task yields.

        Returns:
              :class:`ConfiguratorResult` with ``resume=True``
        """
        self._check_usage(usage)
        result = ConfiguratorResult(True, modified, status, resume=True, usage=usage or None)
        if pause > 0:
            result.resume_after = time.monotonic() + pause
        return result

    def _step(self, instructions: str, outputs_schema: Optional[dict]) -> StoredStep:
        """The step this task hands out, as its instance stores it: its ID is the same on every run until its content changes."""
        # the uri names the ensemble too, so two ensembles never share a step ID
        content = [self.target.uri, self.configSpec.operation, instructions, outputs_schema]
        return StoredStep(
            step_id=short_id(content),
            workflow=self.job.jobOptions.workflow if self.job else None,
            instructions=instructions,
            outputs_schema=outputs_schema,
        )

    def step_result(
        self, instructions: str, outputs_schema: Optional[dict] = None
    ) -> Optional[Dict[str, Any]]:
        """The result reported with ``--step-result`` for the step these instructions describe, if any.

        It's either ``{"outputs": {...}}`` or ``{"error": "...", "modified": ...}``.
        """
        job = self.job
        if not job or not job.step_results:
            return None
        step_id = self._step(instructions, outputs_schema)["step_id"]
        result = job.step_results.get(step_id)
        if result is not None:
            job.applied_steps.add(step_id)
        return result

    def awaiting(
        self,
        instructions: Optional[str] = None,
        outputs_schema: Optional[dict] = None,
        kind: str = "manual",
    ) -> ConfiguratorResult:
        """Return this to end the task without running its operation, waiting for a result from outside the job.

        The target's status doesn't change, and its state stays at the operation's
        in-progress state, as it does when an operation fails. The rest of its workflow
        is skipped, and tasks that depend on it wait too. A later job runs the operation again.

        With ``instructions``, it records a pending step on the target, which ``unfurl steps``
        lists, and someone reports its result with ``--step-result``. ``outputs_schema`` is the
        JSON Schema for the result's outputs. ``kind`` says who carries the step out:
        "manual" for a person, "prompt" for an AI agent.
        """
        if instructions is None:
            return ConfiguratorResult(False, False, waiting=True)
        if is_sensitive(instructions):
            UnfurlTaskError(
                self,
                "these instructions contain a sensitive value, so they can't be handed out",
            )
            return ConfiguratorResult(False, False)
        step = self._step(instructions, outputs_schema)
        step["kind"] = kind
        pending = dict(self.target.pending_steps or {})
        previous = pending.get(self.configSpec.step_key)
        job = self.job
        if (
            job
            and previous
            and previous["step_id"] != step["step_id"]
            and previous["step_id"] in job.step_results
        ):
            job.superseded_steps.add(previous["step_id"])
            self.logger.warning(
                "The result reported for step %s wasn't used: its instructions changed, so it is now step %s."
                " If they change on every run, for example because they include the time, the step can never complete.",
                previous["step_id"],
                step["step_id"],
            )
        pending[self.configSpec.step_key] = step
        self.target.pending_steps = pending
        # finished() adds the task's change ID to both, once the task has its final one
        listed = listed_step(self.target.name, self.configSpec.step_key, step)
        return ConfiguratorResult(False, False, result=dict(listed), waiting=True)

    def done(
        self,
        success: Optional[bool] = None,
        modified: Optional[Union[Status, bool]] = None,
        status: Optional[Status] = None,
        result: Optional[Union[dict, str]] = None,
        outputs: Optional[dict] = None,
        captureException: Optional[object] = None,
        usage: Optional[Usage] = None,
    ) -> ConfiguratorResult:
        """:py:meth:`unfurl.configurator.Configurator.run` should call this method and return or yield its return value before terminating.

        >>> yield task.done(True)

        Args:

          success (bool):  indicates if this operation completed without an error.
          modified (bool): (optional) indicates whether the physical instance was modified by this operation.
          status (Status): (optional) should be set if the operation changed the operational status of the target instance.
                   If not specified, the runtime will updated the instance status as needed, based
                   the operation preformed and observed changes to the instance (attributes changed).
          result (dict):  (optional) A dictionary that will be serialized as YAML into the changelog, can contain any useful data about these operation.
          outputs (dict): (optional) Operation outputs, as specified in the topology template.
          usage (dict): (optional) What the operation consumed, as a map of meter names to non-negative numbers,
                   e.g. ``{"input_tokens": 1200, "output_tokens": 300}``. The job adds it to its totals.

        Returns:
              :class:`ConfiguratorResult`
        """
        if success is None:
            success = not self._errors
        if isinstance(modified, Status):
            status = modified
            modified = True

        self._check_usage(usage)

        if captureException is not None:
            logLevel = logging.DEBUG if success else logging.ERROR
            exception = UnfurlTaskError(self, captureException, logLevel)
        else:
            exception = None

        if outputs:
            error_count = len(self._errors)
            if isinstance(outputs, Mapping):
                # before validating, because outputs are saved even if they're invalid
                outputs = {
                    key: wrap_sensitive_value(value) if self._is_sensitive_output(key) else value
                    for key, value in outputs.items()
                }
            self._validate_outputs(outputs)
            if len(self._errors) > error_count:
                success = False  # new errors
            else:
                self._set_outputs(outputs)
        return ConfiguratorResult(
            success,
            modified,
            status,
            result,
            outputs,
            exception,
            usage=usage or None,
        )

    def _check_usage(self, usage: Optional[Usage]) -> None:
        error = usage_error(usage) if usage else None
        if error:
            raise UnfurlTaskError(self, f"invalid usage: {error}")

    def _validate_outputs(self, outputs: Dict[str, Any]):
        if not isinstance(outputs, Mapping):
            UnfurlTaskError(self, f"outputs must be a dict, not a {type(outputs)}")
            return
        if self.configSpec.output_defs:
            key = None
            try:
                for key, propDef in self.configSpec.output_defs.items():
                    if key not in outputs:
                        if propDef.required and "default" not in propDef.schema.schema:
                            msg = f'Required output "{key}" is missing.'
                            UnfurlTaskError(self, message=msg)
                    else:
                        propDef._validate(outputs[key])
            except Exception as err:
                msg = f"Validation failure while evaluating operation output '{key}': {err}"
                UnfurlTaskError(self, msg)

    # updates can be marked as dependencies (changes to dependencies changed) or required (error if changed)
    # configuration has cumulative set of changes made it to resources
    # updates update those changes
    # other configurations maybe modify those changes, triggering a configuration change
    def query(
        self,
        query: Union[str, dict],
        dependency: bool = False,
        name: Optional[str] = None,
        required: bool = False,
        wantList: bool = False,
        strict: bool = True,
        vars: Optional[dict] = None,
        throw: bool = False,
        trace: Optional[int] = None,
    ) -> Union[Any, Result, List[Result], None]:
        """
        Executes a query using this task's current context and returns the result.

        Args:
          query (Union[str, dict]): The query to be executed. Can be a string or a dictionary.
          dependency (bool, optional): If True, saves the query result as a dependency. Defaults to False.
          name (Optional[str], optional): The name of the dependency. Defaults to None.
          required (bool, optional): If True, marks the dependency as required. Defaults to False.
          wantList (bool, optional): If True, expects the result to be a list. Defaults to False.
          strict (bool, optional): If True, enforces strict resolution rules. Defaults to True.
          vars (Optional[dict], optional): Variables to be added to the query context. Defaults to None.
          throw (bool, optional): If True, raises an exception on error, otherwise add to task errors and returns None. Defaults to False.
          trace (Optional[int], optional): Trace level for debugging. Defaults to None.

        Returns:
          Union[Any, Result, List[Result], None]: The result of the query, which can be of various types
          depending on the query and options provided. Returns None if an error occurs and throw is False.

        Raises:
          Exception: If an error occurs during query evaluation and throw is True.
        """
        try:
            result = Ref(query, vars=vars, trace=trace).resolve(
                self.inputs.context, wantList, strict
            )
        except Exception:
            if not throw:
                UnfurlTaskError(
                    self, f"error while evaluating query: {query}", logging.WARNING
                )
                return None
            raise

        if dependency:
            self.add_dependency(
                query, Result(result), name=name, required=required, wantList=wantList
            )
        return result

    def add_dependency(
        self,
        expr: Union[str, Mapping],
        expected: Union[Result, Any, None] = None,
        schema: Optional[Mapping] = None,
        name: Optional[str] = None,
        required: bool = True,
        wantList: bool = False,
        target: Optional[EntityInstance] = None,
        write_only: Optional[bool] = None,
    ) -> "Dependency":
        getter = getattr(expr, "as_ref", None)
        if getter:
            # expr is a configuration or resource or ExternalValue
            expr = Ref(getter()).source

        if expected is not None and not isinstance(expected, Result):
            expected = Result(expected)

        dependency = Dependency(
            expr,
            schema,
            name,
            required,
            write_only,
            wantList=wantList,
            target=target,
            expected=expected,
        )
        for i, dep in enumerate(self.dependencies):
            assert isinstance(dep, Dependency)
            if dep.expr == expr or dep.name == name:
                self.dependencies[i] = dependency
                break
        else:
            self.dependencies.append(dependency)
        self._dependenciesChanged = True
        return dependency

    def remove_dependency(self, name: str) -> Optional["Dependency"]:
        for i, dep in enumerate(self.dependencies):
            assert isinstance(dep, Dependency)
            if dep.name == name:
                self.dependencies.pop(i)
                self._dependenciesChanged = True
                return dep
        return None

    # def createConfigurationSpec(self, name, configSpec):
    #     if isinstance(configSpec, str):
    #         configSpec = yaml.load(configSpec)
    #     return self._manifest.loadConfigSpec(name, configSpec)

    def create_sub_task(
        self,
        operation: Optional[Union[str, ConfigurationSpec]] = None,
        resource: Optional[EntityInstance] = None,
        inputs: Optional[dict] = None,
        persist: bool = False,
        required: Optional[bool] = None,
    ) -> Optional[TaskRequest]:
        """Create a subtask that will be executed if yielded by :py:meth:`unfurl.configurator.Configurator.run`

        Args:
          operation (str): The operation call (like ``interface.operation``)
          resource (:class:`NodeInstance`) The current target if missing.

        Returns:
           :class:`TaskRequest`
        """
        if resource is None:
            resource = self.target

        if inputs is None:
            inputs = self.configSpec.inputs

        if not operation:
            operation = f"{self.configSpec.interface}.{self.configSpec.operation}"
        if isinstance(operation, str):
            assert self.job
            taskRequest = create_task_request(
                self.job.jobOptions,
                operation,
                resource,
                "subtask: " + self.configSpec.name,
                inputs,
                # filter has matched this parent task, don't apply it again
                skip_filter=True,
            )
            if not taskRequest or taskRequest.error:
                return None
            else:
                taskRequest.persist = persist
                taskRequest.required = required
                return taskRequest

        # XXX:
        # # Configurations created by subtasks are transient insofar as the are not part of the spec,
        # # but they are recorded as part of the resource's configuration state.
        # # Marking as persistent or required will create a dependency on the new configuration.
        # if persist or required:
        #  expr = "::%s::.configurations::%s" % (configSpec.target, configSpec.name)
        #  self.add_dependency(expr, required=required)

        # otherwise operation should be a ConfigurationSpec
        return TaskRequest(operation, resource, Reason.subtask, persist, required)

    def _update_instance(
        self, existingResource: EntityInstance, resourceSpec: Mapping
    ) -> bool:
        from .manifest import Manifest

        updated = False
        # XXX2 if spec is defined (not just status), there should be a way to
        # indicate this should replace an existing resource or throw an error
        if "readyState" in resourceSpec:
            # we need to set this explicitly for the attribute manager to track status
            # XXX track all status attributes (esp. state and created) and remove this hack
            operational = Manifest.load_status(resourceSpec)
            if operational.local_status is not None:
                self.logger.debug(
                    "setting local status on %s from %s to %s",
                    existingResource.name,
                    existingResource.local_status,
                    operational.local_status,
                )
                existingResource.local_status = operational.local_status
                updated = True
            if operational.state is not None:
                self.logger.debug(
                    "setting node state on %s from %s to %s",
                    existingResource.name,
                    existingResource.state,
                    operational.state,
                )
                existingResource.state = operational.state
                updated = True

        protected = resourceSpec.get("protected")
        if protected is not None and existingResource.protected != bool(protected):
            existingResource.protected = bool(protected)
            updated = True

        if (
            "customized" in resourceSpec
            and existingResource.customized != resourceSpec["customized"]
        ):
            existingResource.customized = resourceSpec["customized"]
            updated = True

        attributes = resourceSpec.get("attributes")
        if attributes:
            ctx = self.inputs.context.copy(existingResource)
            for key, value in attributes.items():
                existingResource.attributes[key] = map_value(value, ctx)
                self.logger.debug(
                    "setting attribute %s on %s with %s",
                    key,
                    existingResource.name,
                    value,
                )
            updated = True

        if resourceSpec.get("artifacts"):
            for key, val in resourceSpec["artifacts"].items():
                artifact = self._manifest._create_entity_instance(
                    ArtifactInstance, key, val, existingResource
                )
                if artifact:
                    cast(ArtifactSpec, artifact.template)._inline = False
                    updated = True
                else:
                    self.logger.error(
                        "unable to create artifact %s on %s with %s",
                        key,
                        existingResource.name,
                        val,
                    )

        template = resourceSpec.get("template")
        if template:
            assert self._manifest.tosca
            if isinstance(template, dict):
                tname = existingResource.template.name
                existingResource.template = (
                    existingResource.template.topology.add_template(tname, template)
                )
            elif (
                isinstance(template, str) and template != existingResource.template.name
            ):
                nodeSpec = existingResource.template.topology.get_node_template(
                    template
                )
                if not nodeSpec:
                    raise UnfurlTaskError(
                        self,
                        f"couldn't update TOSCA template for {existingResource.name}: '{template}' is not defined",
                    )
                existingResource.template = nodeSpec
            updated = True

        return updated

    def _parse_instances_tpl(
        self, instances: Union[str, Mapping, MutableSequence]
    ) -> Tuple[Optional[MutableSequence[Mapping]], Optional[UnfurlTaskError]]:
        if isinstance(instances, str):
            try:
                instances = yaml.load(instances)
            except:
                err = UnfurlTaskError(self, f"unable to parse as YAML: {instances}")
                return None, err

        if isinstance(instances, Mapping):
            instances = [instances]
        elif not isinstance(instances, MutableSequence):
            err = UnfurlTaskError(
                self,
                f"update_instances requires a list of updates, not a {type(instances)}",
            )
            return None, err
        return instances, None

    # # XXX how can we explicitly associate relations with target resources etc.?
    # # through capability attributes and dependencies/relationship attributes
    def update_instances(
        self, instances: Union[str, List[Dict[str, Any]]]
    ) -> Tuple[Optional[JobRequest], List[UnfurlTaskError]]:
        """Notify Unfurl of new or changed instances made while the task is running.

        This will queue a new child job if needed. To immediately run the child job based on the supplied spec, yield the returned JobRequest.

        Args:
          instances: Either a list or a string that is parsed as YAML.

        For example, this snipped creates a new instance and modifies the current target instance.

        .. code-block:: YAML

          # create a new instance:
          - name:     name-of-new-instance
            parent:   HOST # or SELF or <instance name>
            # all other fields should match the YAML in an ensemble's status section
            template: aNodeTemplate
            attributes:
               anAttribute: aValue
            readyState:
              local: ok
              state: started
          # modify an existing instance:
          - name: SELF
            # the following fields are supported (all are optional):
            template: aNodeTemplate
            attributes:
                anAttribute: aNewValue
                ...
            artifacts:
                artifact1:
                  ...
            readyState:
              local: ok
              state: started
            protected: true
            customized: true
        """
        instances, err = self._parse_instances_tpl(instances)  # type: ignore
        if err:
            return None, [err]

        errors: List[UnfurlTaskError] = []
        newResources: List[NodeInstance] = []
        newResourceSpecs = []
        updated_resources = []
        for resourceSpec in instances:
            # we might have items that aren't resource specs
            if not isinstance(resourceSpec, MutableMapping):
                continue
            # XXX deepcopy fails in test_terraform
            # originalResourceSpec = copy.deepcopy(resourceSpec)
            originalResourceSpec = copy.copy(resourceSpec)
            rname = map_value(resourceSpec.get("name", "SELF"), self.inputs.context)
            if rname == ".self" or rname == "SELF":
                existingResource: Optional[EntityInstance] = self.target
                rname = self.target.name
            elif rname == "HOST":
                existingResource = cast(
                    EntityInstance, self.target.parent or self.target.root
                )
            else:
                existingResource = self.find_instance(rname)

            newResource = None
            try:
                if existingResource:
                    updated = self._update_instance(existingResource, resourceSpec)
                    discovered = " " if existingResource is self.target else " dynamic "
                    if updated:
                        self.logger.info(
                            f'updating{discovered}instance "{existingResource.name}"',
                        )
                    else:
                        self.logger.debug(
                            f"no change to{discovered}instance %s",
                            existingResource.name,
                        )
                    if not discovered:
                        updated_resources.append(existingResource)
                else:
                    newResource = create_instance_from_spec(
                        self._manifest, self.target, rname, resourceSpec
                    )
                    if newResource and "priority" not in resourceSpec:
                        # set priority so this resource isn't ignored even if no one if referencing it
                        newResource.priority = Priority.required

                # XXX
                # if resource.required or resourceSpec.get("dependent"):
                #    self.add_dependency(resource, required=resource.required)
            except Exception:
                errors.append(
                    UnfurlAddingResourceError(self, originalResourceSpec, rname)
                )
            else:
                if newResource:
                    newResourceSpecs.append(originalResourceSpec)
                    newResources.append(newResource)

        if newResourceSpecs:
            self._resourceChanges.add_resources(newResourceSpecs, newResources)
            self._addedResources.extend(newResources)
            self.logger.info("add resources %s", newResources)
        if newResourceSpecs:  # XXX or updated_resources:
            jobRequest = JobRequest(newResources, errors)
            if self.job:
                self.job.jobRequestQueue.append(jobRequest)
            return jobRequest, errors
        return None, errors

    def set_work_folder(
        self,
        location: str = "operation",
        preserve: Optional[bool] = None,
        always_apply: bool = False,
    ) -> WorkFolder:
        if preserve is None:
            preserve = True if location in Folders.Persistent else False
        if location in self._workFolders:
            wf = self._workFolders[location]
            wf.preserve = preserve
        else:
            wf = WorkFolder(self, location, preserve)
            self._workFolders[location] = wf
        wf.always_apply = always_apply
        return wf

    def acquire_path(self, path: str) -> Generator[ConfiguratorResult, Any, None]:
        """Generator that yields :meth:`suspend` until ``path`` is exclusively
        held by this task. Use via ``yield from task.acquire_path(path)``
        before doing work that needs sole access to a directory or file.

        Pair with :meth:`release_path` in a ``finally`` block.
        """
        assert self.job is not None
        while not self.job.lock_path(cast("ConfigTask", self), path):
            # Another task currently owns this path; yield to let the
            # scheduler run something else.
            yield self.suspend()

    def release_path(self, path: str) -> None:
        """Drop this task's exclusive lock on ``path``. Safe to call even
        if the lock was never acquired (no-op in that case)."""
        if self.job is not None:
            self.job.unlock_path(cast("ConfigTask", self), path)

    def get_work_folder(self, location: Optional[str] = None) -> WorkFolder:
        # return self.job.getFolder(self, location)
        if location is None:
            if not self._workFolders:
                raise UnfurlTaskError(self, "No task folder was set.")
            # XXX error if there is more than one?
            return next(iter(self._workFolders.values()))
        else:
            if location not in self._workFolders:
                raise UnfurlTaskError(self, f'missing "{location}" task folder')
            return self._workFolders[location]

    def discard_work_folders(self) -> None:
        while self._workFolders:
            _, wf = self._workFolders.popitem()
            wf.discard()

    def fail_work_folders(self) -> None:
        while self._workFolders:
            _, wf = self._workFolders.popitem()
            failed_path = wf.failed()
            if failed_path:
                self._failed_paths.append(failed_path)

    def apply_work_folders(self, *names: str) -> None:
        if not names:  # no args were passed, apply them all
            names = self._workFolders.keys()  # type: ignore
        for name in names:
            wf = self._workFolders.get(name)
            if wf and (wf.always_apply or self.status == Status.ok):  # type: ignore
                wf.apply()


class Dependency(Operational):
    """Represents a runtime dependency for a configuration.

    Dependencies are used to determine if a configuration needs re-run.
    They are automatically created when configurator accesses live attributes
    while handling a task. They also can be created using these apis: `query`, `add_dependency`.
    """

    # XXX enable in `create_sub_task, `update_instances`,

    def __init__(
        self,
        expr: Union[str, Mapping],
        schema: Optional[Mapping] = None,
        name: Optional[str] = None,
        required: bool = False,
        write_only: Optional[bool] = None,
        *,
        wantList: bool = False,
        target: Optional[EntityInstance] = None,
        expected: Optional[Result] = None,
        expected_expr: Any = _Missing,
    ) -> None:
        """
        if schema is not None, validate the result using schema
        if expected is not None, test that result equals expected
        otherwise test that result isn't empty has not changed since the last attempt
        """
        assert not (expected and schema)
        self.expr = expr
        self._expected: Optional[Result] = expected
        # serialized result, needs to be evaluated for ExternalValues
        self._expected_expr = expected_expr
        self.schema = schema
        self._required = required
        if name:
            self.name = name
        elif isinstance(expr, str):
            self.name = str(expr)
        elif target:
            self.name = f"{target.name}:{dict(expr)}"
        else:
            self.name = f"{dict(expr)}"
        self.wantList = wantList  # unused
        self.target = target
        self.write_only = write_only
        # for a validation error: what evaluating ``expr`` read that may change
        # during a job, or None if that isn't known
        self.sources: Optional[List[ValueSource]] = None

    def _set_expected(self, ctx):
        if self._expected_expr is _Missing:
            return
        results = _map_value(self._expected_expr, ctx, wantList="result")
        # resolve_one semantics but with a Result (in order to preserve external values)
        if results is None:
            self._expected = Result(None)
        elif isinstance(results, list) and results and isinstance(results[0], Result):
            if len(results) == 1:
                self._expected = results[0]
            else:
                self._expected = Result(results)
        else:  # XXX distinguish between empty list and empty result
            self._expected = Result(results)

    @property
    def expected(self) -> Optional[Result]:
        if (
            self._expected is None
            and self._expected_expr is not _Missing
            and self.target
        ):
            self._set_expected(RefContext(self.target, wantList="result"))
        return self._expected

    def __repr__(self) -> str:
        return f"Dependency('{self.name}')"

    @property
    def local_status(self) -> Optional[Status]:
        if (
            self.target
            and self.target is not self.target.root
            and not self.target.is_computed()
        ):
            # (only care about local status of instances with live attribute, not their full operational status)
            # (reduces circular dependencies)
            return self.target.local_status
        else:  # the root has inputs which don't have operational status
            return Status.ok

    @property
    def priority(self) -> Priority:
        return Priority.required if self._required else Priority.optional

    def _is_unexpected(self) -> bool:
        if self.target is None:
            return True
        if not self.expected:
            return True
        results = Ref(self.expr).resolve(RefContext(self.target), "result")
        return not self.compare_results(results)

    def compare_results(self, results: List[Result]) -> bool:
        if not self.expected:
            return False
        if not results:
            return self.expected.resolved is None
        elif len(results) > 1:
            return self.expected == results
        else:
            return self.expected == results[0]

    # def refresh(self, config: "ConfigTask") -> None:
    #     if self.expected is not None:
    #         changeId = config.changeId
    #         context = RefContext(
    #             config.target, dict(val=self.expected, changeId=changeId)
    #         )
    #         result = Ref(self.expr).resolve(context, wantList=self.wantList)
    #         assert isinstance(context._lastResource, EntityInstance)
    #         self.target = context._lastResource
    #         self.expected = result

    def validate(self):
        if not self.schema or not self.target:
            return True
        value = Ref(self.expr).resolve(RefContext(self.target))
        if isinstance(self.schema, dict):
            return not validate_schema(value, self.schema)
        else:
            assert isinstance(self.schema, Property), type(self.schema)
            try:
                self.schema._validate(value)
            except Exception:
                return False
        return True

    @staticmethod
    def has_value_changed(
        value: Union[Results, Mapping, MutableSequence, tuple, ChangeAware, Any],
        changeset: ChangeRecord,
    ) -> bool:
        if isinstance(value, Results):
            return Dependency.has_value_changed(value._attributes, changeset)
        elif isinstance(value, Mapping):
            if any(Dependency.has_value_changed(v, changeset) for v in value.values()):
                return True
        elif isinstance(value, (MutableSequence, tuple)):
            if any(Dependency.has_value_changed(v, changeset) for v in value):
                return True
        elif isinstance(value, ChangeAware):
            # XXX all implementations return False
            return value.has_changed(changeset)
        else:
            return False
        return False  # assuming this is what is meant by the function

    def has_changed(self, config: Optional["ChangeRecord"] = None) -> bool:
        if config is None:
            return self._is_unexpected()
        changeId = config.changeId
        if self.target and isinstance(config, ChangeRecordRecord):
            # Manifest.load_config_change sets config.target
            target_instance = self.target.query(config.target)
            if not isinstance(target_instance, EntityInstance):
                return False
            context = RefContext(
                target_instance, dict(val=self.expected, changeId=changeId)
            )
            if self.schema:
                result = Ref(self.expr).resolve_one(context)
                # result isn't as expected, something changed
                if not validate_schema(result, self.schema):
                    return False
            else:
                result = Ref(self.expr).resolve(context, wantList="result")
                if self.expected is not None:
                    if not self.compare_results(result):
                        logger.debug("has_changed: %s != %s", result, self.expected)
                        return True
                elif not result:
                    # if expression no longer true (e.g. a resource wasn't found), then treat dependency as changed
                    return True

            if self.has_value_changed(result, config):
                return True
        return False


class DeployDependency(Dependency):
    """Satisfied once ``target`` has deployed, for a read of what deploying it creates."""

    def validate(self) -> bool:
        status = self.target.local_status if self.target else None
        return status is not None and status in [Status.ok, Status.degraded]
