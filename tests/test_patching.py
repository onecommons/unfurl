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
apiVersion: unfurl/v1alpha1
kind: Project
environments:
  defaults:
    repositories:
      std:
        url: https://unfurl.cloud/onecommons/std.git
"""

patched = {
    "apiVersion": "unfurl/v1alpha1",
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


v2 = {
    "apiVersion": "unfurl/v1alpha1",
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
    _apply_ensemble_patch(list(tpl_patches), manifest)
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
