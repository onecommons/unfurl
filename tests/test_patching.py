import traceback
from unfurl.localenv import LocalEnv
import pytest
from unfurl.server.endpoints import (
    ExternalEnsemble,
    _add_externals,
    _apply_ensemble_patch,
    _apply_environment_patch,
    _external_ensemble,
    _imported_templates,
)
from unfurl.server.redacted import Encrypter
from click.testing import CliRunner
from unfurl.testing import run_cmd
from unfurl.to_json import to_environments


create_k8s = {
    "branch": "main",
    "latest_commit": "e2c47cf5318005e1fb9d1384b58b4ee776bf78a0",
    "patch": [
        {
            "name": "k8s",
            "primary_provider": {
                "name": "primary_provider",
                "type": "unfurl.relationships.ConnectsTo.K8sCluster",
                "__typename": "ResourceTemplate",
                "_sourceinfo": {
                    "file": "tosca_plugins/k8s.yaml",
                    "repository": "unfurl",
                    "url": "github.com/onecommons/unfurl",
                },
            },
            "instances": {
                "k8sDefaultIngressController": {
                    "type": "KubernetesIngressController",
                    "name": "k8sDefaultIngressController",
                    "title": "KubernetesIngressController",
                    "__typename": "ResourceTemplate",
                    "properties": [{"name": "annotations", "value": {}}],
                    "dependencies": [],
                    "_sourceinfo": {
                        "file": "k8s.py",
                        "url": "https://unfurl.cloud/onecommons/std.git",
                    },
                }
            },
            "connections": {
                "primary_provider": {
                    "name": "primary_provider",
                    "type": "unfurl.relationships.ConnectsTo.K8sCluster",
                    "__typename": "ResourceTemplate",
                    "_sourceinfo": {
                        "file": "tosca_plugins/k8s.yaml",
                        "repository": "unfurl",
                        "url": "github.com/onecommons/unfurl",
                    },
                }
            },
            "__typename": "DeploymentEnvironment",
        }
    ],
    "commit_msg": "Create environment 'k8s' in user-20240215T230610703Z/dashboard",
}

localConfig = """
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    repositories:
      std:
        url: https://unfurl.cloud/onecommons/std.git
"""

patched = {
    "apiVersion": "unfurl/v1.0.0",
    "kind": "Project",
    "+?include-secrets": "secrets/secrets.yaml",
    "+?include-local": "local/unfurl.yaml",
    "environments": {
        "defaults": {
            "secrets": {"vault_secrets": {"default": None}},
            "repositories": {"std": {"url": "https://unfurl.cloud/onecommons/std.git"}},
        },
        "k8s": {
            "instances": {
                "k8sDefaultIngressController": {
                    "type": "k8s.KubernetesIngressController",
                    "properties": {"annotations": {}},
                    "metadata": {"title": "KubernetesIngressController"},
                }
            },
            "connections": {
                "primary_provider": {
                    "type": "k8s.unfurl.relationships.ConnectsTo.K8sCluster"
                }
            },
            "repositories": {},
            "imports": [
                {"file": "k8s.py", "namespace_prefix": "k8s", "repository": "std"},
                {
                    "file": "tosca_plugins/k8s.yaml",
                    "namespace_prefix": "k8s",
                    "repository": "unfurl",
                },
            ],
        },
    },
}


def test_create_env():
    runner = CliRunner()
    with runner.isolated_filesystem():
        args = [
            "init",
            "--skeleton",
            "dashboard",
        ]
        run_cmd(runner, args)
        local_env = LocalEnv()
        _apply_environment_patch(create_k8s["patch"], local_env)
        local_env.project.localConfig.config.save()
        v1 = local_env.project.localConfig.config.config
        assert v1["environments"]["k8s"] == patched["environments"]["k8s"]

        local_env = LocalEnv()  # reload
        _apply_environment_patch(create_k8s["patch"], local_env)

        local_env.project.localConfig.config.save()
        # should not have changed
        assert (
            local_env.project.localConfig.config.config["environments"]["k8s"]
            == v1["environments"]["k8s"]
        )
        assert (
            local_env.project.localConfig.config.config["environments"]["k8s"]
            == v2["environments"]["k8s"]
        )
        # exported = to_environments(LocalEnv(), "1")
        # print( exported["ResourceType"]["KubernetesIngressController@unfurl.cloud/onecommons/std:k8s"] )


# gdk's: unfurl.cloud's packages are served from the local GitLab
PACKAGE_RULES = (
    "gitlab.com/onecommons/* unfurl.cloud/onecommons/* "
    "unfurl.cloud/onecommons/* http://gdk.test:3000/onecommons/*#main"
)
REWRITTEN_STD = "http://gdk.test:3000/onecommons/std"


def test_an_import_from_a_rewritten_url_reuses_the_repository():
    """An import whose url the package rules rewrote, as an export reports
    it, reuses the repository declared with the url before the rewrite
    instead of adding another for it."""
    import copy

    patch = copy.deepcopy(create_k8s["patch"])
    source = patch[0]["instances"]["k8sDefaultIngressController"]["_sourceinfo"]
    source["url"] = REWRITTEN_STD
    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(runner, ["init", "--skeleton", "dashboard"])
        local_env = LocalEnv(overrides=dict(UNFURL_PACKAGE_RULES=PACKAGE_RULES))
        _apply_environment_patch(patch, local_env)
        k8s = local_env.project.localConfig.config.config["environments"]["k8s"]
        assert k8s["repositories"] == {}
        assert k8s["imports"][0] == {
            "file": "k8s.py",
            "namespace_prefix": "k8s",
            "repository": "std",
        }


def test_a_deployments_import_from_a_rewritten_url_reuses_the_repository():
    """The same, for a template patched into a deployment."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(runner, ["--home", "", "init", "--mono", "--var", "VAULT_PASSWORD", "", "."])
        local_env = LocalEnv(
            "ensemble/ensemble.yaml",
            homePath="",
            overrides=dict(UNFURL_PACKAGE_RULES=PACKAGE_RULES),
        )
        manifest = local_env.get_manifest()
        template = manifest.manifest.config["spec"]["service_template"]
        std = {"url": "https://unfurl.cloud/onecommons/std.git"}
        template["repositories"] = {"std": std}
        tpl_patch = {
            "name": "ingress",
            "type": "KubernetesIngressController",
            "__typename": "ResourceTemplate",
            "_sourceinfo": {"file": "k8s.py", "url": REWRITTEN_STD},
        }
        _apply_ensemble_patch([tpl_patch], manifest, Encrypter(lambda: None))
        assert template["repositories"] == {"std": std}
        assert {"file": "k8s.py", "repository": "std"}.items() <= template["imports"][-1].items()


@pytest.mark.parametrize("file", ["../generic_types.yaml", "/etc/types.yaml"])
def test_an_import_outside_its_repository_is_refused(file):
    """A patch whose template imports a file the loader would refuse, one
    outside its repository, is refused instead of written."""
    import copy
    from unfurl.server import serve as server

    patch = copy.deepcopy(create_k8s["patch"])
    source = patch[0]["instances"]["k8sDefaultIngressController"]["_sourceinfo"]
    source["file"] = file
    runner = CliRunner()
    with runner.isolated_filesystem(), server.app.app_context():
        run_cmd(runner, ["init", "--skeleton", "dashboard"])
        local_env = LocalEnv()
        refused = _apply_environment_patch(patch, local_env)
        assert refused is not None and refused.status_code == 400
        assert file in refused.get_json()["message"]
        environment = local_env.project.localConfig.config.config["environments"]["k8s"]
        assert not [i for i in environment.get("imports") or [] if i["file"] == file]


@pytest.mark.parametrize("file", ["../generic_types.yaml", "/etc/types.yaml"])
def test_a_deployments_import_outside_its_repository_is_refused(file):
    """The same, for a template patched into a deployment."""
    from unfurl.server import serve as server

    runner = CliRunner()
    with runner.isolated_filesystem(), server.app.app_context():
        run_cmd(
            runner, ["--home", "", "init", "--mono", "--var", "VAULT_PASSWORD", "", "."]
        )
        manifest = LocalEnv("ensemble/ensemble.yaml", homePath="").get_manifest()
        template = manifest.manifest.config["spec"]["service_template"]
        tpl_patch = {
            "name": "ingress",
            "type": "KubernetesIngressController",
            "__typename": "ResourceTemplate",
            "_sourceinfo": {
                "file": file,
                "url": "https://unfurl.cloud/onecommons/std.git",
            },
        }
        refused = _apply_ensemble_patch([tpl_patch], manifest, Encrypter(lambda: None))
        assert refused is not None and refused.status_code == 400
        assert not [i for i in template.get("imports") or [] if i["file"] == file]


v2 = {
    "apiVersion": "unfurl/v1.0.0",
    "kind": "Project",
    "+?include-secrets": "secrets/secrets.yaml",
    "+?include-local": "local/unfurl.yaml",
    "environments": {
        "defaults": {
            "secrets": {"vault_secrets": {"default": None}},
            "repositories": {"std": {"url": "https://unfurl.cloud/onecommons/std.git"}},
        },
        "k8s": {
            "instances": {
                "k8sDefaultIngressController": {
                    "type": "k8s.KubernetesIngressController",
                    "properties": {"annotations": {}},
                    "metadata": {"title": "KubernetesIngressController"},
                }
            },
            "connections": {
                "primary_provider": {
                    "type": "k8s.unfurl.relationships.ConnectsTo.K8sCluster"
                }
            },
            "repositories": {},
            "imports": [
                {"file": "k8s.py", "namespace_prefix": "k8s", "repository": "std"},
                {
                    "file": "tosca_plugins/k8s.yaml",
                    "namespace_prefix": "k8s",
                    "repository": "unfurl",
                },
            ],
        },
    },
}


IMPORT_URL = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"


def _connected(url=IMPORT_URL, imported="dashboard:the_app"):
    """A template patch connecting to a service another ensemble deployed."""
    return {
        "__typename": "ResourceTemplate",
        "name": "app",
        "type": "tosca.nodes.Root",
        "directives": ["select"],
        "imported": imported,
        "_importinfo": {"url": url},
    }


@pytest.mark.parametrize(
    "tpl_patch, refused",
    [
        (_connected("file:///etc#:passwd"), "git:// url with a host"),
        (_connected("https://unfurl.cloud/x/y.git#:e.yaml"), "git:// url with a host"),
        (_connected("git:///y.git#:e.yaml"), "git:// url with a host"),
        (_connected("git://user:pw@unfurl.cloud/x/y.git#:e.yaml"), "git:// url with a host"),
        (_connected("git://unfurl.cloud/x/y.git#main:e.yaml"), "can't name a branch"),
        (_connected("git://unfurl.cloud/x/y.git#:../../etc/passwd"), "inside the repository"),
        (_connected("git://unfurl.cloud/x/../y.git#:e.yaml"), "inside the repository"),
        (_connected("git://unfurl.cloud/x/y.git#:/etc/passwd"), "inside the repository"),
        (_connected("git://unfurl.cloud/x/y.git"), "inside the repository"),
        (_connected("git://unfurl.cloud/{x}/y.git#:e.yaml"), "cloudmap key"),
        (_connected(imported=":the_app"), "name the import"),
        ({**_connected(), "_importinfo": "x"}, "must be an object"),
    ],
)
def test_importinfo_is_refused_outside_its_rules(tpl_patch, refused):
    assert refused in _external_ensemble(tpl_patch)


def test_importinfo_is_found_in_a_deployment_blueprint():
    connected = _connected()
    blueprint = {
        "__typename": "DeploymentTemplate",
        "name": "bp",
        "ResourceTemplate": {"app": connected, "plain": {"name": "plain"}},
    }
    assert _imported_templates([blueprint, {**blueprint, "__deleted": True}]) == [
        connected
    ]


def _deployment():
    """The deployment at ensemble/ensemble.yaml in a new project."""
    return LocalEnv("ensemble/ensemble.yaml", homePath="").get_manifest()


def _connect(*tpl_patches):
    """Apply ``tpl_patches`` to the project's deployment, as /update_ensemble
    does, and reload it."""
    manifest = _deployment()
    _add_externals(list(tpl_patches), manifest)
    _apply_ensemble_patch(list(tpl_patches), manifest, Encrypter(lambda: None))
    manifest.manifest.save()
    return _deployment()


def test_a_connected_template_adds_its_external_ensemble():
    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(runner, ["--home", "", "init", "--mono", "--var", "VAULT_PASSWORD", "", "."])
        connected = _connected()
        assert _external_ensemble(connected) == ExternalEnsemble(
            "https://unfurl.cloud/feb20a/dashboard.git",
            "environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
        )
        # without "select" nothing imports from the ensemble
        manifest = _connect({**connected, "directives": []})
        assert manifest.manifest.config["environment"]["external"] == {
            "dashboard": {
                "manifest": {
                    "file": "environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
                    "repository": "dashboard",
                }
            }
        }
        repositories = manifest.manifest.config["spec"]["service_template"]["repositories"]
        assert repositories["dashboard"] == {"url": "https://unfurl.cloud/feb20a/dashboard.git"}
        # so loading the deployment doesn't clone it
        assert manifest.imports["dashboard"].external_instance is None

        # what's there is reused, whichever node is imported
        another_node = _connected(imported="dashboard:db")
        _add_externals([another_node], manifest)
        assert another_node["imported"] == "dashboard:db"
        assert list(manifest.manifest.config["environment"]["external"]) == ["dashboard"]

        # another ensemble under the same import name gets a name of its own
        other = _connected("git://unfurl.cloud/feb20a/other.git#:ensemble.yaml")
        _add_externals([other], manifest)
        assert other["imported"] == "dashboard1:the_app"
        externals = manifest.manifest.config["environment"]["external"]
        assert externals["dashboard1"]["manifest"] == {"file": "ensemble.yaml", "repository": "other"}

        # ... and so does one named after a deployment of the project
        named_as_a_deployment = _connected(imported="ensemble:the_app")
        _add_externals([named_as_a_deployment], manifest)
        assert named_as_a_deployment["imported"] == "ensemble1:the_app"


@pytest.mark.parametrize("repository", ["self", "spec", "project", "unfurl", "mine"])
def test_an_external_ensembles_repository_hides_none_of_the_ensembles(repository):
    """A repository the ensemble already has isn't replaced."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(runner, ["--home", "", "init", "--mono", "--var", "VAULT_PASSWORD", "", "."])
        manifest = _deployment()
        manifest.manifest.config["spec"]["service_template"]["repositories"] = {
            "mine": {"url": "https://example.com/mine.git"}
        }
        url = f"git://unfurl.cloud/feb20a/{repository}.git#:ensemble.yaml"
        _add_externals([_connected(url)], manifest)
        external = manifest.manifest.config["environment"]["external"]["dashboard"]
        assert external["manifest"]["repository"] == repository + "1"
