from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Tuple
import re
import time
import unittest
import urllib.request
from unfurl.testing import *

import click

if TYPE_CHECKING:
    from unfurl.cloudmap import CloudMap
    from unfurl.tosca_plugins.cloudmap_defs import CloudMapRecord


class MotoTest(unittest.TestCase):
    PROJECT_CONFIG = """\
      apiVersion: unfurl/v1alpha1
      kind: Project
      environments:
        defaults:
          connections:
            # declare the primary_provider as a connection to an Amazon Web Services account:
            primary_provider:
              type: unfurl.relationships.ConnectsTo.AWSAccount
              properties:
                  AWS_DEFAULT_REGION: us-east-1
                  endpoints:
                      ec2: http://localhost:5001
                      sts: http://localhost:5001
"""

    def setUp(self):
        from multiprocessing import Process

        from moto.server import main

        self.p = Process(target=main, args=(["-p5001"],))
        self.p.start()

        # under load, a forkserver child takes a while to import moto
        deadline = time.monotonic() + 15
        while self.p.is_alive() and time.monotonic() < deadline:
            time.sleep(0.2)
            try:
                url = "http://localhost:5001/moto-api"  # UI lives here
                urllib.request.urlopen(url)
            except Exception as e:  # URLError
                print(e)
            else:
                return True
        return False

    def tearDown(self):
        try:
            self.p.terminate()
        except:
            pass

def print_config(dir, homedir=None):
    if homedir:
        print("!home")
        with open(Path(homedir) / "unfurl.yaml") as f:
            print(f.read())

        print("!home/local")
        local = Path(homedir) / "local" / "unfurl.yaml"
        if local.exists():
            with open(local) as f:
                print(f.read())
        else:
            print(local, "does not exist")

    print(f"!{dir}!")
    with open(Path(dir) / "unfurl.yaml") as f:
        print(f.read())
    print(f"!{dir}/local!")
    local = Path(dir) / "local" / "unfurl.yaml"
    if local.exists():
        with open(local) as f:
            print(f.read())
    else:
        print(local, "does not exist")


Applied = Dict[str, List[str]]


def second_write_applied(cloud_map: "CloudMap", url: str) -> Tuple[Applied, Applied]:
    """``cloud_map.analyze_url(url, "no")``, and the ``applied`` of the record
    it returns, before and after the last write of that record: the one
    that adds it as what was asked for."""
    import copy
    from unittest.mock import patch
    from unfurl.cloudmap.provenance import ProvenanceTrackingContext, _applied

    seen: List[Tuple[str, Applied, Applied]] = []
    add_record = ProvenanceTrackingContext.add_record

    def applied(record: "CloudMapRecord") -> Applied:
        return copy.deepcopy(_applied(record.asdict()))

    def spy(
        context: ProvenanceTrackingContext, record: "CloudMapRecord", **kw: Any
    ) -> None:
        before = applied(record)
        add_record(context, record, **kw)
        seen.append((record.key, before, applied(record)))

    with patch.object(ProvenanceTrackingContext, "add_record", spy):
        returned = cloud_map.analyze_url(url, "no")
    assert returned is not None
    _key, before, after = [write for write in seen if write[0] == returned.key][-1]
    return before, after


def cloudmap_document(path: str) -> Dict[str, Any]:
    """The cloudmap document saved at ``path``, without empty sections:
    CloudMapDB writes an empty `repositories`, git-sync doesn't add one."""
    from ruamel.yaml import YAML

    document = YAML(typ="safe").load(Path(path).read_text())
    return {k: v for k, v in document.items() if v != {}}


def examples_package_id() -> str:
    """The package id of tests/examples, from this checkout's origin."""
    import os

    from unfurl.graphql import get_package_url
    from unfurl.repo import Repo

    examples = os.path.join(os.path.dirname(os.path.abspath(__file__)), "examples")
    repo = Repo.find_containing_repo(examples)
    assert repo, examples
    return get_package_url(repo.get_url_with_path(examples))


def without_task_ids(plan: Any) -> Any:
    """A copy of a JSON plan summary without its ``task_id`` keys, which depend on the ensemble's location."""
    if isinstance(plan, dict):
        return {k: without_task_ids(v) for k, v in plan.items() if k != "task_id"}
    if isinstance(plan, list):
        return [without_task_ids(item) for item in plan]
    return plan


def plain(text: str) -> str:
    """An error as rich-click prints it, which it colours in CI (GITHUB_ACTIONS):
    without styles or box borders, and with one space between words."""
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", click.unstyle(text)).split())
