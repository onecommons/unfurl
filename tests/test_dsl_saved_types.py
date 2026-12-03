"""Attributes are read through the DSL after the ensemble is saved and reloaded."""

import sys
from pathlib import Path
from typing import Any, Tuple, Union

import pytest
import tosca

from unfurl.dsl import _proxy_prop
from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.logs import sensitive
from unfurl.support import Status
from unfurl.util import sensitive_list, sensitive_str

BLUEPRINT = """
import os
from typing import Dict, List, Tuple, Union
import tosca
from tosca import Attribute, tosca_timestamp, tosca_version


class Version(tosca.ValueType, tosca_version):
    pass


class Release(Version):
    pass


class Data(tosca.DataEntity):
    field: Tuple[int, int] = (0, 1)


class App(tosca.nodes.Root):
    attr: Union[TYPE, None] = Attribute(default=None)

    def configure(self, **kw):
        return self.run_it

    def run_it(self, task):
        if os.environ["TEST_STEP"] == "set":
            self.attr = VALUE
        else:
            assert isinstance(self.attr, EXPECTED), type(self.attr)
            assert self.attr == VALUE
        return True


app = App("app")
"""


@pytest.mark.parametrize(
    "type_name,value,expected",
    [
        ("tosca_timestamp", "tosca_timestamp('2026-12-02T00:00:00Z')", "tosca_timestamp"),
        ("tosca_version", "tosca_version('1.2.0')", "tosca_version"),
        ("tosca_version", "tosca_version('1.2')", "tosca_version"),
        ("Version", "Version('1.2')", "tosca_version"),
        ("Release", "Release('1.2')", "tosca_version"),
        ("str", "'1.2'", "str"),
        ("float", "3", "float"),
        ("float", "3.5", "float"),
        ("Tuple[int, int]", "(1, 2)", "tuple"),
        ("tosca.datatypes.NetworkPortDef", "tosca.datatypes.NetworkPortDef(80)", "int"),
    ],
)
def test_a_saved_attribute_can_be_read(
    type_name: str,
    value: str,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "service_template.py").write_text(
        BLUEPRINT.replace("TYPE", type_name).replace("VALUE", value).replace("EXPECTED", expected)
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1alpha1\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: service_template.py\n"
    )

    def forget_modules() -> None:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)

    try:
        for step in ("set", "read"):
            forget_modules()
            monkeypatch.setenv("TEST_STEP", step)
            manifest = LocalEnv(
                str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
            ).get_manifest()
            job = Runner(manifest).run(JobOptions(skip_local_install=True, force=True))
            assert job and not job.unexpectedAbort, job and job.unexpectedAbort
            assert job.status == Status.ok, job.summary()
            assert not [e for task in job.workDone.values() for e in task._errors]
            assert [t.target.name for t in job.workDone.values() if t.result] == ["app"]
    finally:
        forget_modules()


def test_converting_saved_values() -> None:
    def convert(type_: Any, value: Any) -> Any:
        return _proxy_prop(tosca.pytype_to_tosca_type(type_), value)

    secret = sensitive_str("1.2")
    assert convert(tosca.tosca_version, secret) is secret
    assert isinstance(secret, sensitive)
    assert convert(Union[int, tosca.tosca_version], 3) == 3
    assert isinstance(convert(Union[int, tosca.tosca_version], "1.2"), tosca.tosca_version)
    assert type(convert(float, 3)) is float
    assert type(convert(Union[int, float], 3)) is int
    assert convert(Tuple[int, int], [1, 2]) == (1, 2)
    secrets = sensitive_list([1, 2])
    assert convert(Tuple[int, int], secrets) is secrets
    with pytest.raises(TypeError, match="is not type"):
        convert(float, True)
    with pytest.raises(TypeError, match="is not type"):
        convert(float, "3")
    with pytest.raises(TypeError, match="is not type"):
        convert(Tuple[int, int], "12")
    with pytest.raises(TypeError, match="is not type"):
        convert(tosca.tosca_version, 1.2)
    with pytest.raises(TypeError, match="is not type"):
        convert(int, "1.2")
