"""The login that an environment's ConnectsTo.Ansible connection gives Ansible."""

import os
from pathlib import Path
from typing import Any, Dict

import pytest
import unfurl
import tosca
import yaml
from unfurl.configurators.ansible import AnsibleConfigurator
from unfurl.localenv import LocalEnv
from unfurl.testing import create_runner
from unfurl.to_json import to_environments
from unfurl.yamlmanifest import YamlManifest

SSH_TYPE = "unfurl.relationships.ConnectsTo.Ansible"
KEY = "-----BEGIN KEY-----\nabc\n-----END KEY-----"


class Machine(tosca.nodes.Root):
    endpoint: "unfurl.capabilities.EndpointSSH" = tosca.Capability(
        factory=lambda: unfurl.capabilities.EndpointSSH(host="192.0.2.10")
    )

    def configure(self, **kw: Any) -> Any:
        return AnsibleConfigurator(playbook=[{"hosts": "all", "tasks": []}])


def host_vars(**properties: Any) -> Dict[str, Any]:
    """Return the variables the generated inventory has for the machine."""

    class Test(tosca.Namespace):
        ssh = unfurl.relationships.ConnectsToAnsible(
            "ssh", _default_for="ANY", **properties
        )
        machine = Machine()

    _, runner = create_runner(Test)
    ready, not_ready, errors = runner.static_plan().render()
    assert not not_ready
    assert not errors
    task = next(r.task for r in ready if r.task.configSpec.operation == "configure")
    path, _ = task.configurator.get_inventory(task, task.set_work_folder())
    (host,) = yaml.safe_load(Path(path).read_text())["all"]["hosts"].values()
    return host


@pytest.mark.parametrize("pasted", [KEY, f"\n{KEY}\n\n"])
def test_a_pasted_key(pasted: str) -> None:
    host = host_vars(ssh_user="admin", ssh_private_key=pasted)
    assert host["ansible_user"] == "admin"
    key_file = Path(host["ansible_ssh_private_key_file"])
    assert key_file.read_text() == KEY + "\n"
    assert os.stat(key_file).st_mode & 0o077 == 0, "ssh refuses a key others can read"


def test_nothing_set() -> None:
    host = host_vars()
    assert host["ansible_host"] == "192.0.2.10"
    assert "ansible_user" not in host
    assert "ansible_ssh_private_key_file" not in host


def test_hostvars_keep_the_login() -> None:
    host = host_vars(
        ssh_user="admin",
        ssh_private_key=KEY,
        hostvars={"ansible_pipelining": False},
    )
    assert host["ansible_pipelining"] is False
    assert host["ansible_user"] == "admin"
    assert Path(host["ansible_ssh_private_key_file"]).read_text() == KEY + "\n"


def test_credential_and_hostvars_override_the_login() -> None:
    credential = tosca.datatypes.Credential(
        user="shared", token_type="ssh_private_key_file", token="/keys/shared.pem"
    )
    host = host_vars(ssh_user="admin", ssh_private_key=KEY, credential=credential)
    assert host["ansible_user"] == "shared"
    assert host["ansible_ssh_private_key_file"] == "/keys/shared.pem"

    host = host_vars(credential=credential, hostvars={"ansible_user": "root"})
    assert host["ansible_user"] == "root"


def test_a_key_in_the_environments_connections(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_SSH_KEY", KEY)
    (tmp_path / "unfurl.yaml").write_text(f"""\
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    connections:
      ssh:
        type: {SSH_TYPE}
        default_for: ANY
        properties:
          ssh_user: admin
          ssh_private_key: {{get_env: TEST_SSH_KEY}}
""")
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text("""\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        machine:
          type: tosca:Root
""")
    manifest = YamlManifest(localEnv=LocalEnv(str(ensemble)))
    (ssh,) = manifest.rootResource.get_default_relationships(SSH_TYPE)
    assert ssh.attributes["ssh_user"] == "admin"
    assert Path(ssh.attributes["ssh_private_key_file"]).read_text() == KEY + "\n"


def test_the_exported_schema(tmp_path: Path) -> None:
    (tmp_path / "unfurl.yaml").write_text(f"""\
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  staging:
    connections:
      ssh:
        type: {SSH_TYPE}
""")
    db = to_environments(LocalEnv(str(tmp_path / "unfurl.yaml"), can_be_empty=True))
    connection = db["DeploymentEnvironment"]["staging"]["connections"]["ssh"]
    resource_type = db["ResourceType"][connection["type"]]
    assert resource_type["title"] == "SSH"
    properties = resource_type["inputsSchema"]["properties"]
    shown = {k: v for k, v in properties.items() if v.get("visibility") != "hidden"}
    assert shown == {
        "ssh_user": {"title": "SSH user", "type": "string", "user_settable": True},
        "ssh_private_key": {
            "title": "SSH private key",
            "type": "string",
            "user_settable": True,
            "sensitive": True,
            "input_type": "textarea",
        },
    }
