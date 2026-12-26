import copy
import logging
import os.path
import pickle
import unittest

import io
from click.testing import CliRunner
import pytest
from ruamel.yaml.comments import CommentedMap

from unfurl.configurator import Configurator, ConfigurationSpec
from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.merge import (
    expand_doc,
    restore_includes,
    diff_dicts,
    merge_dicts,
    patch_dict,
    parse_merge_key,
)
from unfurl.runtime import Status, Priority, NodeInstance, OperationalInstance
from unfurl.support import NodeState
from unfurl.util import (
    UnfurlError,
    UnfurlValidationError,
    lookup_class,
    API_VERSION,
    path_startswith,
    sensitive_str,
    should_include_path
)
from unfurl.yamlloader import YamlConfig
from unfurl.yamlmanifest import YamlManifest
from unfurl import logs
from unfurl.testing import run_cmd, run_job_cmd

class SimpleConfigurator(Configurator):
    def run(self, task):
        assert self.can_run(task)
        return Status.ok


simpleConfigSpec = ConfigurationSpec("subtask", "instantiate", "Simple", 0)


class TestSubtaskConfigurator(Configurator):
    def run(self, task):
        assert self.can_run(task)
        configuration = yield task.create_sub_task(simpleConfigSpec)
        assert configuration.status == Status.ok, configuration.status
        # print ("running TestSubtaskConfigurator")
        yield task.done(True, Status.ok)


class ExpandDocTest(unittest.TestCase):
    doc = {
        "t1": {"b": 2},
        "t2": {"a": {"b": 1}, "c": "c"},
        "t3": "val",
        "t4": ["a", "b"],
        "t5": {"d": {"e": "val"}},
        "test1": CommentedMap(
            [("+/t2", None), ("a", {"+/t1": None}), ("d", {"+/t3": None}), ("e", "e")]
        ),
        "test2": [1, {"+/t4": ""}, "+t4", {"+/t4": None}],
        "base": {"list": [1]},
        "test3": {"list": [2, 1, 3], "+/base": None},
        "test4": {"+/t2": None, "a": None},
        "test5": {"+/t5": None, "d": {"e": None}},
        "test6": {"d": {"e": None}, "+/t5": "overlay"},
    }

    expected = {
        "test1": {"a": {"b": 2}, "c": "c", "d": "val", "e": "e"},
        "test2": [1, "a", "b", "+t4", "a", "b"],
        # items appended to base list if value wasn't present
        "test3": {"list": [1, 2, 3]},
        # "a" merged even though it was originally None
        "test4": {"a": {"b": 1}, "c": "c"},
        "test5": {"d": {"e": None}},
        "test6": {"d": {"e": "val"}},
    }

    def test_expandDoc(self):
        includes, expanded = expand_doc(self.doc, cls=CommentedMap)
        self.assertEqual(
            includes,
            {
                ("test1",): [(parse_merge_key("+/t2"), None)],
                ("test1", "a"): [(parse_merge_key("+/t1"), None)],
                ("test1", "d"): [(parse_merge_key("+/t3"), None)],
                ("test2", 1): [(parse_merge_key("+/t4"), "")],
                ("test2", 3): [(parse_merge_key("+/t4"), None)],
                ("test3",): [(parse_merge_key("+/base"), None)],
                ("test4",): [(parse_merge_key("+/t2"), None)],
                ("test5",): [(parse_merge_key("+/t5"), None)],
                ("test6",): [(parse_merge_key("+/t5"), "overlay")],
            },
        )
        self.assertEqual(expanded["test1"], self.expected["test1"])
        self.assertEqual(expanded["test2"], self.expected["test2"])
        self.assertEqual(expanded["test3"], self.expected["test3"])
        self.assertEqual(expanded["test4"], self.expected["test4"])
        self.assertEqual(expanded["test5"], self.expected["test5"])
        self.assertEqual(expanded["test6"], self.expected["test6"])
        restore_includes(includes, self.doc, expanded, CommentedMap)
        # restoreInclude should make expanded look like self.doc
        self.assertEqual(expanded["test1"], self.doc["test1"])
        # XXX restoring lists not implemented:
        # self.assertEqual(expanded["test2"], self.doc["test2"])
        # self.assertEqual(expanded["test3"], self.doc["test3"])

    def test_diff(self):
        expectedOld = {"a": 1, "b": {"b1": 1, "b2": 1}, "d": 1, "f": {}}
        old = copy.copy(expectedOld)
        new = {"a": 1, "b": {"b1": 2, "b2": 1}, "c": 2, "e": None, "f": None}
        diff = diff_dicts(old, new)
        self.assertEqual(
            diff,
            {
                "b": {"b1": 2},
                "c": 2,
                "d": {"+%": "whiteout"},
                "e": None,
                "f": {"+%": "nullout"},
            },
        )
        newNew = merge_dicts(old, diff)
        self.assertEqual(newNew, new)
        self.assertEqual(old, expectedOld)
        patch_dict(old, new)
        self.assertEqual(old, new)

    def test_merge_key_isnt_a_replace_key(self):
        # a key named like a character of the merge strategy key still merges its list
        doc = CommentedMap([("a", {"+/b": None, "%": [2]}), ("b", {"%": [1]})])
        includes, expanded = expand_doc(doc, cls=CommentedMap)
        self.assertEqual(expanded["a"]["%"], [1, 2])

    def test_missingInclude(self):
        doc1 = CommentedMap(
            [("+/a/c", None), ("a", {"+/b": None}), ("b", {"c": {"d": 1}})]
        )
        includes, expanded = expand_doc(doc1, cls=CommentedMap)
        self.assertEqual(expanded, {"d": 1, "a": {"c": {"d": 1}}, "b": {"c": {"d": 1}}})
        self.assertEqual(len(includes), 2)

        doc1["missing"] = {"+/include-missing": None}
        with self.assertRaises(UnfurlError) as err:
            includes, expanded = expand_doc(doc1, cls=CommentedMap)

        doc1["missing"] = {"+include": "ensemble-template.yaml"}
        with self.assertRaises(UnfurlError) as err:
            includes, expanded = expand_doc(doc1, cls=CommentedMap)

        doc1["missing"] = {"?+include": "ensemble-template.yaml"}
        includes, expanded = expand_doc(doc1, cls=CommentedMap)

        doc2 = CommentedMap(
            [("+/a/d", None), ("a", {"+/e": None}), ("b", {"c": {"d": 1}})]
        )
        with self.assertRaises(UnfurlError) as err:
            includes, expanded = expand_doc(doc2, cls=CommentedMap)

        doc3 = CommentedMap(
            [("+?/a/d", None), ("a", {"+?/e": None}), ("b", {"c": {"d": 1}})]
        )
        includes, expanded = expand_doc(doc3, cls=CommentedMap)
        # missing includes are removed
        assert expanded == {"b": {"c": {"d": 1}}}, expanded

    def test_recursion(self):
        doc = {"test3": {"a": {"recurse": {"+/test3": None}}}}
        with self.assertRaises(UnfurlError) as err:
            includes, expanded = expand_doc(doc)
        self.assertEqual(
            str(err.exception),
            """recursive include "('test3',)" in "('test3', 'a', 'recurse')" when including +/test3""",
        )

        doc2 = {"test4": {"+../test4": None, "child": {}}}
        with self.assertRaises(UnfurlError) as err:
            includes, expanded = expand_doc(doc2)
        self.assertEqual(
            str(err.exception),
            """recursive include "['test4']" in "('test4',)" when including +../test4""",
        )

    def test_listmerge(self):
        a = {
            "spec": [{"a": "a"}],
        }
        b = {
            "spec": [{"+%": "merge", "b": "b"}]
        }

        expected = {
            "spec": [{"a": "a", "b": "b"}]
        }
        # second argument overrides first
        expanded = merge_dicts(a, b)
        assert expanded == expected

    def test_listmerge_dicts(self):
        a = {
            "spec": [{"a": {1: 1}}, "foo", {"c": "base"}],
        }
        b = {
            "spec": [{"b": "b"}, {"c": "override"}, {"a": {2:2}}]
        }

        expected = {
            "spec": [{"a": {1: 1, 2: 2}}, "foo", {"c": "override"}, {"b": "b"}]
        }
        # second argument overrides first
        expanded = merge_dicts(a, b)
        assert expanded == expected

    def test_listmerge_repeated_keys(self):
        """Items merge by their key only if it's unique in both lists."""

        def peers(*apps):
            return [{"podSelector": {"matchLabels": {"app": app}}} for app in apps]

        def buckets(*names):
            return [{"buckets": name} for name in names]

        def deps(*names):
            return [{"dependency": name} for name in names]

        x, y = [{"host": "x"}], [{"host": "y"}]
        longer = [{"dependency": "a", "z": 1}]
        for name, base, override, expected in [
            (
                "same peers",
                peers("tyk", "webservice", "sidekiq"),
                peers("tyk", "webservice", "sidekiq"),
                peers("tyk", "webservice", "sidekiq"),
            ),
            (
                "one of the peers changed",
                peers("tyk", "webservice", "sidekiq"),
                peers("tyk", "webservice", "other"),
                peers("tyk", "webservice", "sidekiq", "other"),
            ),
            (
                "same buckets",
                buckets("lfs", "a", "b"),
                buckets("lfs", "a", "b"),
                buckets("lfs", "a", "b"),
            ),
            (
                "one more bucket",
                buckets("lfs", "a", "b"),
                buckets("lfs", "a", "b", "new"),
                buckets("lfs", "a", "b", "new"),
            ),
            ("repeated in base, equal item", deps("a", "b"), deps("b"), deps("a", "b")),
            ("repeated in base, new item", deps("a", "b"), deps("c"), deps("a", "b", "c")),
            ("repeated in override", deps("a"), deps("b", "c"), deps("a", "b", "c")),
            ("not in base", x, deps("a", "b"), x + deps("a", "b")),
            ("unique", x + deps("a"), y, y + deps("a")),
            ("unique, beside a repeated key", x + deps("a", "b"), y, y + deps("a", "b")),
            # unique in both lists, so they merge even if they were meant as two items
            ("one peer each", peers("tyk"), peers("webservice"), peers("webservice")),
            ("a longer map isn't matched", longer + deps("b"), deps("c"), longer + deps("c")),
        ]:
            with self.subTest(name):
                merged = merge_dicts({"list": base}, {"list": override})
                assert merged == {"list": expected}

    def test_listmerge_append(self):
        """An item with "+%: append" is added beside an item with the same single key, without the directive."""
        imports = [{"file": "bp_types.yaml"}]
        item = CommentedMap([("+%", "append"), ("file", "types.yaml")])
        setattr(item, "base_dir", "/project/ensemble")
        merged = merge_dicts({"imports": imports}, {"imports": [item]})
        assert merged == {"imports": [{"file": "bp_types.yaml"}, {"file": "types.yaml"}]}
        assert getattr(merged["imports"][1], "base_dir", None) == "/project/ensemble"
        # without the directive it merges into the item with the same key
        assert merge_dicts({"imports": imports}, {"imports": [{"file": "types.yaml"}]}) == {
            "imports": [{"file": "types.yaml"}]
        }
        # an equal item isn't added again
        equal = {"+%": "append", "file": "bp_types.yaml"}
        assert merge_dicts({"imports": imports}, {"imports": [equal]}) == {"imports": imports}

    def test_an_unused_append_directive_is_removed(self):
        doc = CommentedMap([("imports", [CommentedMap([("+%", "append"), ("file", "types.yaml")])])])
        includes, expanded = expand_doc(doc, cls=CommentedMap)
        assert expanded == {"imports": [{"file": "types.yaml"}]}
        # the document itself keeps it
        assert doc["imports"][0]["+%"] == "append"

    def test_listmerge_replace_keys(self):
        base = {
            "flags": [1, 2],
            "inputs": {"x": [1, 2], "y": [1]},
            "other": {"flags": [1, 2], "x": [1, 2]},
        }
        override = {
            "flags": [3],
            "inputs": {"x": [2, 3]},
            "other": {"flags": [3], "x": [2, 3]},
        }
        expanded = merge_dicts(base, override, replaceKeys=["flags", "inputs"])
        assert expanded == {
            # a list whose key is a replace key replaces the base's, at any depth
            "flags": [3],
            # a list under a replace key's map adds the items the base lacks
            "inputs": {"x": [1, 2, 3], "y": [1]},
            # as does a list elsewhere
            "other": {"flags": [3], "x": [1, 2, 3]},
        }

class JobTest(unittest.TestCase):
    def test_lookupClass(self):
        assert lookup_class("Simple") is SimpleConfigurator

    # XXX rewrite
    # def test_runner(self):
    #   rootResource = NodeInstance('root')
    #   configurationSpec = ConfigurationSpec('test', 'instantiate', 'TestSubtaskConfigurator', 0)
    #   specs = [configurationSpec]
    #   runner = Runner(Manifest(rootResource, specs))
    #   job = runner.run(JobOptions(add=True))
    #   assert not job.unexpectedAbort, job.unexpectedAbort.stackInfo


class PickleTest(unittest.TestCase):
    def test_pickle(self):
        path = __file__ + "/../examples/mock-helm-ensemble.yaml"
        manifest = YamlManifest(path=path)
        pickled = pickle.dumps(manifest, -1)
        manifest2 = pickle.loads(pickled)
        # self.assertEqual(manifest.rootResource, manifest2.rootResource)


class OperationalInstanceTest(unittest.TestCase):
    def test_aggregate(self):
        ignoredError = OperationalInstance("error", "ignore")
        assert ignoredError.status == Status.error
        assert ignoredError.priority == Priority.ignore
        assert not ignoredError.operational
        assert not ignoredError.required

        requiredError = OperationalInstance("error", "required")
        assert requiredError.status == Status.error
        assert requiredError.priority == Priority.required
        assert requiredError.required
        assert not requiredError.operational

        aggregateOK = OperationalInstance(Status.ok)
        aggregateOK.dependencies = [ignoredError]
        assert aggregateOK.status == Status.ok

        aggregateError = OperationalInstance(Status.ok)
        aggregateError.dependencies = [ignoredError, requiredError]
        self.assertEqual(aggregateError.status, Status.error)

        aggregateError = OperationalInstance(Status.unknown)
        aggregateError.dependencies = [ignoredError, requiredError]
        self.assertEqual(aggregateError.status, Status.unknown)

        aggregateError = OperationalInstance(Status.ok)
        aggregateError.dependencies = [OperationalInstance("unknown", "optional")]
        self.assertEqual(aggregateError.status, Status.degraded)

        aggregateError = OperationalInstance(Status.unknown)
        aggregateError.dependencies = []
        self.assertEqual(aggregateError.status, Status.unknown)

        aggregateError = OperationalInstance(Status.ok)
        aggregateError.dependencies = []
        self.assertEqual(aggregateError.status, Status.ok)

        aggregate = OperationalInstance(Status.ok)
        aggregate.dependencies = [OperationalInstance("pending", "required")]
        self.assertEqual(aggregate.status, Status.pending)

        aggregateError = OperationalInstance(Status.ok)
        aggregateError.dependencies = [OperationalInstance("absent", "required")]
        self.assertEqual(aggregateError.status, Status.error)

        aggregate = OperationalInstance(Status.absent)
        aggregate.dependencies = [OperationalInstance("absent", "required")]
        self.assertEqual(aggregate.status, Status.absent)

    def test_nodestate(self):
        # considered active if status is error and not node state set
        assert OperationalInstance(Status.error).active
        # unknown status is treated as active too
        assert OperationalInstance(Status.unknown).active
        # but NodeState.error is treated as inactive
        assert not OperationalInstance(Status.error, state=NodeState.error).active
        assert OperationalInstance(state=NodeState.stopping).has_state(NodeState.created)
        assert not OperationalInstance(state=NodeState.stopping).has_state(NodeState.starting)
        assert not OperationalInstance(state=NodeState.deleting).has_state(NodeState.created)
        assert not OperationalInstance(state=NodeState.error).has_state(NodeState.created)

class RunTest(unittest.TestCase):
    """
    XXX:
    test status: report last state, report config changes, report plan
    test discover
    test failing configurations with abort, continue, revert (both capable of reverting and not)
    test incomplete runs
    test unexpected errors, terminations
    test locking
    test required metadata on resources
    """

    def test_manifest(self):
        simple = (
            """
    apiVersion: %s
    kind: Ensemble
    spec:
      instances:
        anInstance:
          template:
            type: unfurl.nodes.Default
            interfaces:
              Standard:
                operations:
                 configure:
                  implementation:    TestSubtask
                  inputs: {}
          readyState: pending
    """
            % API_VERSION
        )
        manifest = YamlManifest(simple)
        runner = Runner(manifest)
        output = io.StringIO()
        job = runner.run(JobOptions(add=True, out=output, startTime="test"))
        assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
        # print(output.getvalue())
        # workDone includes subtasks
        assert len(job.workDone) == 2, job.workDone

        # manifest shouldn't have changed
        manifest2 = YamlManifest(output.getvalue())
        lock = manifest2.manifest.config["lock"]
        # this in-memory manifest doesn't use git repos so no repositories are included in the lock
        assert "runtime" in lock and len(lock["repositories"]) == 0
        self.assertEqual(
            manifest2.lastJob["summary"],
            "2 tasks (2 changed, 2 ok, 0 failed, 0 blocked, 0 unknown, 0 skipped)",
        )
        output2 = io.StringIO()
        job2 = Runner(manifest2).run(JobOptions(add=True, out=output2))
        assert not job2.unexpectedAbort, job2.unexpectedAbort.get_stack_trace()

        # should not find any tasks to run
        assert len(job2.workDone) == 0, job2.workDone
        self.maxDiff = None
        self.assertEqual(output.getvalue(), output2.getvalue())

    def test_template_inheritance(self):
        manifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
configurators:
  step1:
    spec:
      className: "TestSubtaskConfigurator"
      majorVersion: 0
templates:
  base:
    configurations:
      step1:
        +/configurators/step1:
root:
  instances:
    cloud3: #key is resource name
      +/templates/base:
      +/templates/production:
"""
        with self.assertRaises(UnfurlError) as err:
            YamlManifest(manifest)
        self.assertIn("missing includes: ['+/templates/production:']", str(err.exception))

    def test_sensitive_logging(self):
        handler = logging.getLogger().handlers[0]
        assert isinstance(handler, logs.ColorHandler)
        old_stream = handler.stream
        try:
            handler.stream = io.StringIO()

            logger = logs.getLogger("unfurl")
            logger.warning("test1 %s", sensitive_str("sensitive"))

            logger = logging.getLogger("another")
            logger.critical("test2 %s", sensitive_str("sensitive"))

            log_output = handler.stream.getvalue() 
            # rich color handler does weird escaping
            # self.assertIn(sensitive_str.redacted_str, log_output)
            self.assertIn("<REDACTED", log_output)
            self.assertNotIn("sensitive", log_output)
        finally:
            handler.stream = old_stream


class TestInterface:
    def __init__(self, interfaceName, resource):
        self.name = interfaceName
        self.resource = resource


class InterfaceTest(unittest.TestCase):
    """
    .interfaces:
      inherit: ClassName
      default:
      filter:
    """

    def test_interface(self):
        r = NodeInstance("test")
        r.add_interface(TestInterface)
        className = __name__ + ".TestInterface"
        self.assertEqual(r.attributes[".interfaces"], {className: className})
        i = r._get_interface(className)
        assert i, "interface not found"
        self.assertIs(r, i.resource)
        self.assertEqual(i.name, className)
        self.assertIs(r._interfaces[className], i)

    # XXX test ::container[.interfaces=Container]


class FileTestConfigurator(Configurator):
    def run(self, task):
        assert self.can_run(task)
        assert task.target.attributes["file"] == "foo.txt", task.target.attributes
        assert os.path.isabs(task.inputs["path"]), task.inputs
        assert task.inputs["contents"] == "test", task.inputs["contents"]

        filevalue = task.query({"ref": {"file": "foo.txt"}}, wantList='result')
        assert filevalue[0].external.type == "file"

        filevalue = task.query(
            {"ref": {"file": "foo.txt"}, "foreach": "path"}, wantList='result'
        )
        assert filevalue[0].external.type == "file"

        value = task.query({"ref": {"file": "foo.txt"}})
        yield task.done(True, Status.ok, result=value)


class FileTest(unittest.TestCase):
    def test_fileRef(self):
        simple = (
            """
    apiVersion: %s
    kind: Ensemble
    spec:
      service_template:
        topology_template:
          node_templates:
            test:
              type: tosca.nodes.Root
              properties:
                file:
                  eval:
                    file: foo.txt
              interfaces:
                Standard:
                    create:
                      implementation:  FileTest
                      inputs:
                        path:
                          eval: file::path
                        contents:
                          eval: file::contents
    """
            % API_VERSION
        )
        cliRunner = CliRunner()
        with cliRunner.isolated_filesystem():  # as tmpDir
            manifest = YamlManifest(simple, path=".")
            runner = Runner(manifest)
            output = io.StringIO()
            with open("foo.txt", "w") as f:
                f.write("test")
            job = runner.run(JobOptions(add=True, out=output, startTime="test"))
        task = list(job.workDone.values())[0]
        self.assertEqual(task.result.result, "foo.txt")

@pytest.mark.parametrize(
    "readonly",
    [False, True],
)
def test_template_includes(readonly):
        template = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
dsl:
  bar:
    +&: bar
    c: 4
spec:
  a: 1
  b: 2
status: {}
    """
        cliRunner = CliRunner()
        with cliRunner.isolated_filesystem():  # as tmpDir
            with open("template.yaml", "w") as f:
                f.write(template)

            instanceYaml = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
dsl:
  foo:
    +&: foo
    d: 5
  +./bar:
  +./foo:
+include:
  file: template.yaml
+include2:
  file: template.yaml
+?include: missing.yaml
+?include2: missing.yaml
spec:
  +*foo:
  +*bar:
  b: 3
      """

            with open("ensemble.yaml", "w") as f:
                f.write(instanceYaml)

            manifest = YamlManifest(localEnv=LocalEnv(readonly=readonly))
            assert manifest.manifest.expanded["dsl"]["c"] == 4
            assert manifest.manifest.expanded["dsl"]["d"] == 5
            assert manifest.manifest.expanded["spec"]["a"] == 1
            assert manifest.manifest.expanded["spec"]["b"] == 3
            assert manifest.manifest.expanded["spec"]["c"] == 4
            assert manifest.manifest.expanded["spec"]["d"] == 5
            # XXX these shouldn't be in expanded:
            # assert "+include" not in manifest.manifest.expanded
            # assert "+?include" not in manifest.manifest.expanded
            # assert manifest.manifest.config["dsl"]["foo"].anchor.value == "foo"
            # assert manifest.manifest.config["dsl"]["foo"].anchor.always_dump

            if not readonly:
                output = io.StringIO()
                manifest.dump(output)
                config = YamlConfig(output.getvalue())
                assert config.config["+include"] == {"file": "template.yaml"}
                assert config.config["+include2"] == {"file": "template.yaml"}
                assert config.config["+?include"] == "missing.yaml"
                assert config.config["+?include2"] == "missing.yaml"
                assert "a" not in config.config["spec"]

            configYaml = """
kind: Project
+?include: local/unfurl.yaml
a:
  b: 1
"""
            config = YamlConfig(configYaml, readonly=readonly)
            assert config.expanded.base_dir == "."
            assert config.expanded["a"].base_dir == "."

# XXX
# def test_change(self):
#     """
# config parameter: file.path
# run...
# touch file...
# run again...
# assert it triggers update
# """
#


class ImportTestConfigurator(Configurator):
    def run(self, task):
        assert self.can_run(task)
        assert task.target.attributes["test"]
        assert task.target.attributes["mapped1"]
        yield task.done(True, Status.ok)


def test_import(caplog):
    foreign = (
        """
    apiVersion: %s
    kind: Ensemble
    spec:
     instances:
      foreign:
        attributes:
          prop1: ok
          prop2: not-a-number
    """
        % API_VERSION
    )
    runner = CliRunner()
    with runner.isolated_filesystem():
        with open("foreignmanifest.yaml", "w") as f:
            f.write(foreign)

        importer = (
            """
apiVersion: %s
kind: Ensemble
metadata:
  uri: https://myrepos.com/foo.git#:ensemble/ensemble.yaml
environment:
 external:
  test:
    manifest:
      file: foreignmanifest.yaml
    instance: foreign # default is root
    # attributes: # queries into resource
    schema: # expected schema for attributes
      prop2:
       type: number
      prop3:
        type: string
        default: 'default'
spec:
  instances:
    importer:
      template: importer
      readyState: pending
  service_template:
    topology_template:
      node_templates:
        importer:
          type: tosca.nodes.Root
          properties:
            test:
              eval:
                external: test
            mapped1:
              eval:
                external: test
              select: prop1
            mapped2:
              eval:
                external: test
              select: prop2
            mapped3:
              eval:
                external: test
              select: prop3
          interfaces:
            Standard:
                create: ImportTest
      """
            % API_VERSION
        )
        with open("ensemble.yaml", "w") as f:
            f.write(importer)
        local_env = LocalEnv("ensemble.yaml")
        manifest = local_env.get_manifest()
        root = manifest.get_root_resource()
        importerResource = root.find_resource("importer")
        assert manifest.uri == "https://myrepos.com/foo.git#:ensemble/ensemble.yaml", (
            manifest.uri
        )
        assert root.uri == manifest.uri + "?:::root"
        assert importerResource.uri == manifest.uri + "?:::importer"
        # assert importing.attributes['test']
        assert root.imports["test"]
        assert importerResource.attributes["mapped1"] == "ok"
        with pytest.raises(UnfurlValidationError) as err:
            importerResource.attributes["mapped2"]
        assert "schema validation failed" in str(err)
        assert importerResource.attributes["mapped3"] == "default"

        result, job, summary = run_job_cmd(runner)
        assert summary["job"]["changed"] == 1, summary
        manifest.lock()
        with pytest.raises(UnfurlError) as err:
            manifest.lock()  # can't lock twice
        assert "already locked" in str(err)

        manifest.unlock()
        run_job_cmd(runner)
        assert "Loaded manifest from cache" in caplog.text

        with open("foreignmanifest.yaml", "a") as f:
            f.write("\n")
        result, job, summary = run_job_cmd(runner)
        assert summary["job"]["changed"] == 0, summary
        # the cache watches the external ensemble's file
        assert "cache invalidated: file(s) changed" in caplog.text


def test_an_external_ensemble_in_a_repository():
    """An external ``manifest`` naming a ``repository`` is read from it, its
    ``file`` a path within that repository."""
    foreign = (
        """
apiVersion: %s
kind: Ensemble
spec:
  instances:
    foreign:
      attributes:
        prop1: from-the-repository
"""
        % API_VERSION
    )
    importer = """
apiVersion: %s
kind: Ensemble
environment:
  external:
    test:
      manifest:
        file: foreignmanifest.yaml
        repository: other
      instance: foreign
spec:
  service_template:
    repositories:
      other:
        url: file:%s
    topology_template:
      node_templates:
        importer:
          type: tosca.nodes.Root
          properties:
            mapped1:
              eval:
                external: test
              select: prop1
  instances:
    importer:
      template: importer
"""
    with CliRunner().isolated_filesystem():
        os.mkdir("other")
        with open("other/foreignmanifest.yaml", "w") as f:
            f.write(foreign)
        with open("ensemble.yaml", "w") as f:
            f.write(importer % (API_VERSION, os.path.abspath("other")))
        manifest = LocalEnv("ensemble.yaml").get_manifest()
        importer_resource = manifest.get_root_resource().find_resource("importer")
        assert importer_resource.attributes["mapped1"] == "from-the-repository"


def test_an_external_ensemble_without_an_instance_loads_when_imported():
    """An external entry naming no ``instance`` is loaded only for a
    template that imports a node from it."""
    foreign = (
        """
apiVersion: %s
kind: Ensemble
spec:
  instances:
    foreign:
      attributes:
        prop1: from-the-repository
"""
        % API_VERSION
    )
    importer = """
apiVersion: %s
kind: Ensemble
environment:
  external:
    test:
      manifest:
        file: foreignmanifest.yaml
        repository: other
spec:
  service_template:
    repositories:
      other:
        url: file:%s
    topology_template:
      node_templates:
%s
"""
    app = """
        app:
          type: tosca.nodes.Root
          directives: [select]
          imported: test:foreign
"""
    with CliRunner().isolated_filesystem():
        os.mkdir("other")
        with open("other/foreignmanifest.yaml", "w") as f:
            f.write(foreign)
        other = os.path.abspath("other")
        with open("ensemble.yaml", "w") as f:
            f.write(importer % (API_VERSION, other, "        {}"))
        manifest = LocalEnv("ensemble.yaml").get_manifest()
        assert manifest.imports["test"].external_instance is None

        with open("ensemble.yaml", "w") as f:
            f.write(importer % (API_VERSION, other, app))
        manifest = LocalEnv("ensemble.yaml").get_manifest()
        assert manifest.imports["test"].external_instance
        imported = manifest.imports.find_import("test:foreign")
        assert imported.external_instance.attributes["prop1"] == "from-the-repository"


@pytest.mark.parametrize("imported", ["imported: gone:the_app", ""])
def test_an_external_ensemble_that_cant_be_loaded_leaves_its_import_unresolved(
    imported, caplog
):
    """A deployment loads when an ensemble it imports from can't be, its
    select template matching nothing."""
    ensemble = """
apiVersion: %s
kind: Ensemble
environment:
  external:
    gone:
      manifest:
        file: missing.yaml
        repository: other
spec:
  service_template:
    repositories:
      other:
        url: file:%s
    topology_template:
      node_templates:
        app:
          type: tosca.nodes.Root
          directives: [select]
          %s
"""
    with CliRunner().isolated_filesystem():
        os.mkdir("other")
        with open("ensemble.yaml", "w") as f:
            f.write(ensemble % (API_VERSION, os.path.abspath("other"), imported))
        manifest = LocalEnv("ensemble.yaml").get_manifest()
        assert manifest.tosca.topology.node_templates["app"]
        assert manifest.imports["gone"].external_instance is None
        assert 'Can not import external ensemble "gone"' in caplog.text


def test_an_external_ensemble_in_an_undeclared_repository_isnt_loaded(caplog):
    """An external ensemble naming a repository the deployment doesn't
    declare is left unresolved, not read from whatever ensemble the
    current directory leads to."""
    default_ensemble = """
apiVersion: %s
kind: Ensemble
spec:
  instances:
    the_app:
      attributes:
        prop1: the-wrong-ensemble
"""
    deployment = """
apiVersion: %s
kind: Ensemble
environment:
  external:
    gone:
      manifest:
        file: other.yaml
        repository: nosuch
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca.nodes.Root
          directives: [select]
          imported: gone:the_app
"""
    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(runner, ["--home", "", "init", "--mono", "--var", "VAULT_PASSWORD", "", "."])
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(default_ensemble % API_VERSION)
        os.makedirs("deployments/app")
        with open("deployments/app/ensemble.yaml", "w") as f:
            f.write(deployment % API_VERSION)
        manifest = LocalEnv("deployments/app/ensemble.yaml", homePath="").get_manifest()
        assert manifest.imports["gone"].external_instance is None
        assert "can't find 'other.yaml' in repository 'nosuch'" in caplog.text


orphaned_instances_ensemble = """
apiVersion: %s
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca.nodes.Root
        newapp:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              create: Simple
status:
  instances:
    app:
      template: app
      readyState:
        local: ok
        state: started
      instances:
        orphan_child:
          template: removed_child
          readyState:
            local: ok
            state: started
    gone:
      template: removed
      readyState:
        local: ok
        state: started
      attributes:
        url: http://gone
      instances:
        gone_child:
          template: removed_grandchild
          readyState:
            local: ok
            state: started
"""


def test_orphaned_instance_status_is_kept(caplog):
    """An instance whose template was removed keeps its status when a job saves the ensemble."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        with open("ensemble.yaml", "w") as f:
            f.write(orphaned_instances_ensemble % API_VERSION)
        # the second job loads the ensemble from the manifest cache, the third from ensemble.yaml
        for round, env in enumerate(
            [None, None, {"UNFURL_SEARCH_ROOT": ".", "UNFURL_USE_CACHE": "noload"}],
            start=1,
        ):
            caplog.clear()
            args = ["-vvv", "deploy"] + (["--force"] if round > 1 else [])
            result, job, summary = run_job_cmd(runner, args, starttime=round, env=env)
            assert summary["job"]["ok"] == 1, summary
            with open("ensemble.yaml") as f:
                status = YamlConfig(f.read()).config["status"]
            instances = status["instances"]
            assert instances["newapp"]["readyState"]["local"] == "ok"
            assert instances["app"]["instances"]["orphan_child"] == {
                "template": "removed_child",
                "readyState": {"local": "ok", "state": "started"},
            }
            assert instances["gone"]["template"] == "removed"
            assert instances["gone"]["attributes"] == {"url": "http://gone"}
            assert instances["gone"]["instances"]["gone_child"]["template"] == (
                "removed_grandchild"
            )
            if round == 2:
                assert "Loaded manifest from cache" in caplog.text
                continue
            warnings = [
                r.getMessage()
                for r in caplog.records
                if "missing template definition" in r.getMessage()
            ]
            assert all(
                r.levelno == logging.WARNING
                for r in caplog.records
                if "missing template definition" in r.getMessage()
            )
            assert (
                "missing template definition for 'removed' while instantiating instance 'gone': "
                "keeping its status, but it can't be deleted until its template is put back or its status is removed by hand"
            ) in warnings
            assert any("'orphan_child'" in w for w in warnings)


def test_orphaned_instance_warns_when_loaded_under_a_parent(caplog):
    """The server loads ensembles under a parent LocalEnv: that isn't an external import."""
    with CliRunner().isolated_filesystem():
        with open("ensemble.yaml", "w") as f:
            f.write(orphaned_instances_ensemble % API_VERSION)
        parent = LocalEnv("ensemble.yaml")
        LocalEnv("ensemble.yaml", parent=parent).get_manifest()
    assert [
        r.levelno
        for r in caplog.records
        if "missing template definition" in r.getMessage()
    ] == [logging.WARNING, logging.WARNING]


def test_spec_instance_with_a_missing_template_isnt_kept(caplog):
    """Only instances loaded from the ensemble's status are kept."""
    ensemble = orphaned_instances_ensemble.replace(
        """status:
""",
        """  instances:
    unknown:
      template: nosuch
      parent: root
status:
""",
    )
    runner = CliRunner()
    with runner.isolated_filesystem():
        with open("ensemble.yaml", "w") as f:
            f.write(ensemble % API_VERSION)
        run_job_cmd(runner)
        with open("ensemble.yaml") as f:
            status = YamlConfig(f.read()).config["status"]
        assert "gone" in status["instances"]
        assert "unknown" not in status["instances"]
    assert any(
        r.levelno == logging.ERROR
        and "missing template definition for 'nosuch'" in r.getMessage()
        for r in caplog.records
    )


def test_orphaned_instance_fails_a_strict_load(monkeypatch):
    with CliRunner().isolated_filesystem():
        with open("ensemble.yaml", "w") as f:
            f.write(orphaned_instances_ensemble % API_VERSION)
        monkeypatch.setenv("UNFURL_VALIDATION_MODE", "strict_load")
        with pytest.raises(UnfurlValidationError):
            YamlManifest(localEnv=LocalEnv("ensemble.yaml"))


def test_orphaned_instance_in_an_external_ensemble_isnt_an_error(caplog):
    foreign = """
apiVersion: %s
kind: Ensemble
spec:
  instances:
    foreign:
      attributes:
        prop1: ok
status:
  instances:
    stale:
      template: removed
      readyState:
        local: ok
"""
    importer = """
apiVersion: %s
kind: Ensemble
environment:
  external:
    test:
      manifest:
        file: foreignmanifest.yaml
      instance: foreign
spec:
  service_template:
    topology_template:
      node_templates:
        importer:
          type: tosca.nodes.Root
          properties:
            mapped1:
              eval:
                external: test
              select: prop1
  instances:
    importer:
      template: importer
"""
    caplog.set_level(logging.DEBUG)
    with CliRunner().isolated_filesystem():
        with open("foreignmanifest.yaml", "w") as f:
            f.write(foreign % API_VERSION)
        with open("ensemble.yaml", "w") as f:
            f.write(importer % API_VERSION)
        manifest = LocalEnv("ensemble.yaml").get_manifest()
        importer_resource = manifest.get_root_resource().find_resource("importer")
        assert importer_resource.attributes["mapped1"] == "ok"
    records = [
        r for r in caplog.records if "missing template definition" in r.getMessage()
    ]
    assert records
    assert all(r.levelno < logging.INFO for r in records), records


@pytest.mark.parametrize("include_paths, exclude_paths, target_path, expected", [
    (["/path/to/include"], [], "/path/to/include/subdir", True),
    (["/path/to"], ["/path/to/exclude"], "/path/to/exclude/subdir", False),
    ([], [os.path.abspath(".")], "./subdir", False),  # compare by absolute paths
    (["/path/to"], ["/path/to"], "/path/to/exclude/subdir", False), # exclude takes precedence
    ([], [], "/path/to/target", True),
    (["/path/to/include"], ["/"], "/path/to/target", False),
    (["/path/to/target/"], ["/"], "/path/to/target", True),
    (["/path/to/include"], [], "/path/to/include/subdir/subsubdir", True),
    ([], ["/path/to/exclude"], "/path/to/exclude/subdir/subsubdir", False),
])
def test_should_include_path(include_paths, exclude_paths, target_path, expected):
    assert should_include_path(include_paths, exclude_paths, target_path) == expected


ENSEMBLE_JOB_TIMEOUT = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        first_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              create:
                implementation:
                  className: unfurl.configurators.shell.ShellConfigurator
                inputs:
                  command: echo first
        slow_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              create:
                implementation:
                  className: unfurl.configurators.shell.ShellConfigurator
                  timeout: 60
                inputs:
                  command: sleep 30
        fast_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              create:
                implementation:
                  className: unfurl.configurators.shell.ShellConfigurator
                inputs:
                  command: echo done
"""


def test_job_timeout():
    """Job --timeout aborts before running tasks past the deadline."""
    import time

    runner = Runner(YamlManifest(ENSEMBLE_JOB_TIMEOUT))
    start = time.time()

    # long enough for first_node to finish on a slow CI runner, so the
    # deadline falls during slow_node's sleep
    job = runner.run(JobOptions(timeout=3, startTime=1))

    elapsed = time.time() - start
    # Should abort around the timeout, not wait for the full sleep
    assert elapsed < 10, f"Job took too long: {elapsed:.1f}s"

    summary = job.json_summary()
    assert summary == {
        "job": {
            "id": "A01110000000",
            "status": "error",
            "total": 3,
            "ok": 1,
            "error": 2,
            "unknown": 0,
            "skipped": 0,
            "changed": 2,
        },
        "outputs": {},
        "tasks": [
            {
                "status": "ok",
                "target": "first_node",
                "operation": "create",
                "template": "first_node",
                "type": "tosca.nodes.Root",
                "targetStatus": "ok",
                "targetState": "created",
                "changed": True,
                "configurator": "unfurl.configurators.shell.ShellConfigurator",
                "priority": "required",
                "reason": "add",
            },
            {
                "status": "error",
                "target": "slow_node",
                "operation": "create",
                "template": "slow_node",
                "type": "tosca.nodes.Root",
                "targetStatus": "unknown",
                "targetState": "creating",
                "changed": True,
                "configurator": "unfurl.configurators.shell.ShellConfigurator",
                "priority": "required",
                "reason": "add",
            },
            {
                "status": "error",
                "target": "fast_node",
                "operation": "create",
                "template": "fast_node",
                "type": "tosca.nodes.Root",
                "targetStatus": "pending",
                "targetState": "creating",
                "changed": False,
                "configurator": "unfurl.configurators.shell.ShellConfigurator",
                "priority": "required",
                "reason": "add",
                "error": "job timeout exceeded",
            },
        ],
    }


def test_path_startswith():
    sep = os.path.sep
    # equal paths match
    assert path_startswith(f"{sep}a{sep}b", f"{sep}a{sep}b")
    # strict descendant matches
    assert path_startswith(f"{sep}a{sep}b{sep}c", f"{sep}a{sep}b")
    assert path_startswith(f"{sep}a{sep}b{sep}c{sep}d", f"{sep}a{sep}b")
    # false-prefix neighbor does NOT match
    assert not path_startswith(f"{sep}a{sep}bc", f"{sep}a{sep}b")
    assert not path_startswith(f"{sep}a{sep}bb", f"{sep}a{sep}b")
    # unrelated paths don't match
    assert not path_startswith(f"{sep}x{sep}y", f"{sep}a{sep}b")
    # trailing separator on parent is tolerated
    assert path_startswith(f"{sep}a{sep}b{sep}c", f"{sep}a{sep}b{sep}")
    assert path_startswith(f"{sep}a{sep}b", f"{sep}a{sep}b{sep}")
