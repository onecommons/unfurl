"""Install the Ansible collections that Unfurl's own artifacts pin, from their fallback sources."""

import json
import subprocess
import sys
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Dict, List, Mapping, TypedDict

import yaml
from packaging.specifiers import SpecifierSet

GALAXY = [sys.executable, "-m", "ansible.cli.galaxy", "collection"]


class Pins(TypedDict):
    versions: Dict[str, str]
    sources: List[str]


def load_pins(artifacts: Path) -> Pins:
    """The pinned collections' version specifiers, and the sources that provide them."""
    templates = yaml.safe_load(artifacts.read_text())["topology_template"][
        "node_templates"
    ]
    pins: Pins = {"versions": {}, "sources": []}
    for artifact in templates["configurator-artifacts"]["artifacts"].values():
        if artifact["type"] == "artifact.AnsibleCollection":
            properties = artifact["properties"]
            pins["versions"][artifact["file"]] = properties["version"]
            pins["sources"] += [
                s for s in properties["fallback"] if s not in pins["sources"]
            ]
    return pins


def find_problems(
    folder: Path, versions: Mapping[str, str], ansible_core: str
) -> List[str]:
    """What's missing from an ``ansible_collections`` folder, or has a version that doesn't match."""
    found: Dict[str, str] = {}
    needs = [("unfurl", name, wanted) for name, wanted in versions.items()]
    problems = []
    for manifest in sorted(folder.glob("*/*/MANIFEST.json")):
        info = json.loads(manifest.read_text())["collection_info"]
        name = f"{info['namespace']}.{info['name']}"
        found[name] = info["version"]
        needs += [(name, *needed) for needed in info["dependencies"].items()]
        runtime = yaml.safe_load((manifest.parent / "meta" / "runtime.yml").read_text())
        if ansible_core not in SpecifierSet(runtime.get("requires_ansible", "")):
            problems.append(
                f"{name} needs ansible-core {runtime['requires_ansible']}, not {ansible_core}"
            )
    for needed_by, name, wanted in needs:
        if name not in found:
            problems.append(f"{needed_by} needs {name} {wanted}, which isn't installed")
        elif wanted != "*" and found[name] not in SpecifierSet(wanted):
            problems.append(f"{needed_by} needs {name} {wanted}, not {found[name]}")
    return problems


def main() -> None:
    import unfurl

    folder = Path(sys.argv[1])
    pins = load_pins(Path(unfurl.__file__).parent / "tosca_plugins" / "artifacts.yaml")
    # Galaxy looks up dependencies unless told not to
    subprocess.run(
        [*GALAXY, "install", "--no-deps", "-p", str(folder), *pins["sources"]],
        check=True,
    )
    problems = find_problems(
        folder / "ansible_collections",
        pins["versions"],
        installed_version("ansible-core"),
    )
    if problems:
        sys.exit("\n".join(problems))


if __name__ == "__main__":
    main()
