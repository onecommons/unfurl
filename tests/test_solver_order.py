import json
import os
import subprocess
import sys

from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Zone:
        derived_from: tosca.nodes.Root
      Issuer:
        derived_from: tosca.nodes.Root
      Thing:
        derived_from: tosca.nodes.Root
      Solver:
        derived_from: tosca.nodes.Root
        requirements:
          - secret:
              node: Thing
          - zone:
              node: Zone
              node_filter:
                match:
                  - get_nodes_of_type: Zone
          - host:
              node: Issuer
              node_filter:
                match:
                  - get_nodes_of_type: Issuer
          - backup:
              node: Thing
              occurrences: [0, 2]
              node_filter:
                match:
                  - get_nodes_of_type: Thing
    topology_template:
      node_templates:
        thing:
          type: Thing
        zone:
          type: Zone
        issuer:
          type: Issuer
        other:
          type: Thing
        solver:
          type: Solver
          requirements:
            - secret: thing
"""

EXPECTED = [
    {"secret": "thing"},
    {"zone": {"node": "zone"}},
    {"host": {"node": "issuer"}},
    {"backup": {"node": "thing"}},
    {"backup": {"node": "other"}},
]


def solved_requirements() -> list:
    manifest = YamlManifest(ENSEMBLE)
    node_templates = manifest.manifest.expanded["spec"]["service_template"][
        "topology_template"
    ]["node_templates"]
    return json.loads(json.dumps(node_templates["solver"]["requirements"]))


def test_solved_requirements_follow_the_declared_order() -> None:
    """The solver's matches are added in the type's requirement order and the
    targets in template order, though its map's order varies by process."""
    for _ in range(3):
        assert solved_requirements() == EXPECTED
    script = (
        "import json, tests.test_solver_order as t;"
        "print(json.dumps(t.solved_requirements()))"
    )
    for _ in range(6):
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        )
        assert json.loads(result.stdout.splitlines()[-1]) == EXPECTED
