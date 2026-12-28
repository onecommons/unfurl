# Copyright (c) 2026 OneCommons Co.
# SPDX-License-Identifier: MIT
"""
Deliver files to a new machine through Unfurl Cloud instead of its user data, which anyone who
can view the machine at the cloud provider can read. The user data has only an enrollment token,
which works for one machine and expires.
"""

import json
import time
from http.client import HTTPException, HTTPMessage
from typing import IO, TYPE_CHECKING, Dict, Optional, Union
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from typing_extensions import TypedDict

from ..configurator import Cancel, Configurator, ConfiguratorResult, TaskView
from ..result import Result
from ..support import Status
from ..util import UnfurlError, UnfurlTaskError
from .terraform import TerraformConfigurator

if TYPE_CHECKING:
    from ..manifest import ChangeRecordRecord

ENROLLMENT_TOKEN_VAR = "enrollment_token"
POLL_INTERVAL = 15.0  # seconds


def _changes_nothing(task: TaskView) -> bool:
    return task.dry_run or task.configSpec.operation == "check"


def _is_deleting(task: TaskView) -> bool:
    return (
        task.configSpec.operation == "delete" or task.configSpec.workflow == "undeploy"
    )


class RequestFailed(UnfurlError):
    """Unfurl Cloud couldn't be reached, or answered with an error."""

    def __init__(self, message: str, status: Optional[int]) -> None:
        super().__init__(message)
        self.status = status  # None if there was no answer

    @property
    def is_temporary(self) -> bool:
        return self.status is None or self.status in (408, 429) or self.status >= 500


class _NoRedirects(HTTPRedirectHandler):
    # a redirect would send the access token to another server
    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> None:
        return None


def _is_secure(url: str) -> bool:
    """Is it https, or on this machine?"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" or (
        parts.scheme == "http"
        and (
            host in ("localhost", "127.0.0.1", "::1")
            or host.endswith((".localhost", ".test"))
        )
    )


class MachineEnvironmentSpec(TypedDict, total=False):
    """The ``machine_environment`` input."""

    api_url: str  # ends in "/api/v4"
    project: Union[str, int]  # id or path
    access_token: str
    name: str
    content: str  # the text for the machine


class MachineEnvironment:
    """A machine environment in an Unfurl Cloud project. Its methods raise `UnfurlError`."""

    def __init__(self, spec: MachineEnvironmentSpec) -> None:
        required = ("api_url", "project", "access_token", "name")
        missing = [key for key in required if not spec.get(key)]
        if missing:
            raise UnfurlError(f"machine_environment is missing {', '.join(missing)}")
        if not _is_secure(spec["api_url"]):
            raise UnfurlError("machine_environment's api_url must start with https://")
        self.spec = spec
        # one read from a file can end in a newline
        self.access_token = spec["access_token"].strip()
        project = quote(str(spec["project"]), safe="")
        name = quote(spec["name"], safe="")
        self.url = (
            f"{spec['api_url']}/projects/{project}/oc/machine_environments/{name}"
        )

    def _request(
        self,
        method: str,
        path: str = "",
        data: Optional[Dict[str, str]] = None,
        timeout: float = 30,
    ) -> bytes:
        request = Request(
            self.url + path,
            method=method,
            data=urlencode(data).encode() if data is not None else None,
            headers={"PRIVATE-TOKEN": self.access_token},
        )
        try:
            with build_opener(_NoRedirects).open(request, timeout=timeout) as response:
                return response.read()
        except ValueError:
            # its message has the access token in it
            raise UnfurlError(
                f"{method} {self.url}{path} failed: invalid access token or URL"
            ) from None
        except (OSError, HTTPException) as error:
            reason = error.code if isinstance(error, HTTPError) else error
            if method == "DELETE" and reason == 404:
                return b""
            raise RequestFailed(
                f"{method} {self.url}{path} failed: {reason}",
                error.code if isinstance(error, HTTPError) else None,
            ) from None

    def publish(self) -> None:
        content = self.spec.get("content")
        if content is None:
            raise UnfurlError("machine_environment is missing content")
        self._request("PUT", data={"content": content})

    def create_enrollment_token(self) -> str:
        answer = self._request("POST", "/enrollment_token", data={})
        try:
            return json.loads(answer)["token"]
        except (ValueError, KeyError, TypeError):
            # don't include the answer, it could have the token
            raise UnfurlError(
                f"POST {self.url}/enrollment_token didn't return a token"
            ) from None

    def get_enrolled_at(self) -> Optional[str]:
        """Return when a machine last enrolled, or None if none has."""
        # the job's other tasks can't run during the request
        answer = self._request("GET", timeout=10)
        try:
            return json.loads(answer)["enrolled_at"]
        except (ValueError, KeyError, TypeError):
            raise UnfurlError(f"GET {self.url} didn't return enrolled_at") from None

    def delete(self) -> None:
        self._request("DELETE")


class PublishMachineEnvironment(Configurator):
    """Publish the ``machine_environment`` input, for a machine that already enrolled."""

    def can_dry_run(self, task: TaskView) -> bool:
        return True

    def _redacts(self, task: TaskView, key: str) -> bool:
        return key == "machine_environment"

    def _redact_partly_sensitive(
        self, task: TaskView, key: str, value: Result
    ) -> Optional[object]:
        """Compare a keyed digest of the content, so that a changed secret is published."""
        spec = self._redacts(task, key) and task.inputs.get_copy(key)
        if not spec:
            return None
        parts = {
            name: str(spec.get(name)) for name in ("api_url", "project", "name", "content")
        }
        return task._manifest.digest_secrets("machine_environment", parts)

    def check_digest(self, task: TaskView, changeset: "ChangeRecordRecord") -> bool:
        if (
            task.inputs.get_original("machine_environment")
            and task._manifest.digest_secrets("", {}) is None
        ):
            task.logger.warning(
                "Can't tell if this machine environment's content changed, because the ensemble"
                " has no vault password. Use --force to publish it."
            )
        return super().check_digest(task, changeset)

    def run(self, task: TaskView):
        spec = task.inputs.get_copy("machine_environment")
        if spec and not task.dry_run:
            MachineEnvironment(spec).publish()
        yield task.done(True, modified=bool(spec))


class MachineTerraformConfigurator(TerraformConfigurator):
    """
    Create a machine with Terraform that fetches the ``machine_environment`` input when it starts.

    Each time this applies the configuration it sets the variable ``enrollment_token`` to an unused
    token, because only Terraform knows if it will replace the machine. So the configuration must
    ignore changes to the token, and give the variable a default for when it isn't set.
    """

    @staticmethod
    def _get_environment(task: TaskView) -> Optional[MachineEnvironment]:
        spec = task.inputs.get_copy("machine_environment")
        return MachineEnvironment(spec) if spec else None

    def run(self, task: TaskView):
        if not _changes_nothing(task) and not _is_deleting(task):
            environment = self._get_environment(task)
            if environment:
                environment.publish()
                # in the process environment so that it's not saved with the task's inputs
                task.environ["TF_VAR_" + ENROLLMENT_TOKEN_VAR] = (
                    environment.create_enrollment_token()
                )
        yield from super().run(task)

    def _delete_environment(self, task: TaskView) -> None:
        try:
            spec = task.inputs.get("machine_environment")
            if spec:
                # this doesn't evaluate the content: the app's settings might be gone
                MachineEnvironment(spec).delete()
        except Exception as error:
            # the machine is gone, so don't report that it isn't
            task.logger.warning(
                "Delete this machine environment yourself, it has secrets: %s",
                error if isinstance(error, UnfurlError) else type(error).__name__,
            )

    def done(self, task: TaskView, **kw):
        if kw.get("success") and _is_deleting(task) and not _changes_nothing(task):
            self._delete_environment(task)
        return super().done(task, **kw)


class WaitForMachine(Configurator):
    """
    Wait until a machine enrolls in the ``machine_environment`` input, and fail if none does.

    Inputs:
      machine_environment: The environment. Its ``content`` isn't used.
      machine_id: The machine's id. A deploy waits again after it changes.
      enroll_timeout: How many seconds to wait. If it isn't set, don't wait.

    Any machine that has the enrollment token can enroll, so this doesn't show which one did.
    The job's other tasks run during the wait, except those that depend on this instance.
    """

    exclude_from_digest = ("machine_environment",)
    attribute = "machine_enrollment"

    @staticmethod
    def _get_timeout(task: TaskView) -> float:
        return float(task.inputs.get("enroll_timeout") or 0)

    def can_dry_run(self, task: TaskView) -> bool:
        return True

    def should_run(self, task: TaskView) -> bool:
        # tasks that use this instance's attributes wait for its tasks, even one that does nothing
        return self._get_timeout(task) > 0

    def run(self, task: TaskView):
        # always read these, so that a later deploy runs this again if they change
        machine_id = task.inputs.get("machine_id")
        timeout = self._get_timeout(task)
        spec = task.inputs.get("machine_environment")
        if not spec or _changes_nothing(task) or _is_deleting(task):
            yield task.done(True, modified=False)
            return
        if not machine_id:
            raise UnfurlError("WaitForMachine needs the machine_id input")

        environment = MachineEnvironment(spec)
        last = task.target.attributes.get(self.attribute) or {}
        # Unfurl Cloud keeps the time that the machine this one replaced enrolled
        replaced = (
            last.get("enrolled_at") if last.get("machine_id") != machine_id else None
        )
        task.logger.info("waiting up to %g seconds for a machine to enroll", timeout)
        deadline = time.monotonic() + timeout
        while True:
            problem = ""
            try:
                enrolled_at = environment.get_enrolled_at()
            except RequestFailed as error:
                if not error.is_temporary:
                    raise
                problem = f" The last request failed: {error}"
                task.logger.verbose("will try again: %s", error)
            else:
                if enrolled_at and enrolled_at != replaced:
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield self._failed(
                    task,
                    f"The machine was created, but no machine enrolled within {timeout:g} seconds."
                    " Maybe it can't reach Unfurl Cloud, its setup failed, or something else"
                    f" used its enrollment token.{problem}",
                )
                return
            signal = yield task.suspend(pause=min(POLL_INTERVAL, remaining))
            if isinstance(signal, Cancel):
                yield self._failed(
                    task, f"Stopped waiting for a machine to enroll: {signal.reason}"
                )
                return

        task.logger.info("a machine enrolled at %s", enrolled_at)
        task.target.attributes[self.attribute] = {
            "machine_id": machine_id,
            "enrolled_at": enrolled_at,
        }
        yield task.done(True, modified=False)

    @staticmethod
    def _failed(task: TaskView, message: str) -> ConfiguratorResult:
        UnfurlTaskError(task, message)
        return task.done(False, modified=False, status=Status.error, result=message)
