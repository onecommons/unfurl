from types import SimpleNamespace
from typing import Dict, List

from unfurl.lock import Lock


class FakeRepoView:
    def __init__(self, record: Dict[str, str]) -> None:
        self.record = record
        self.repo = object()

    def lock(self) -> Dict[str, str]:
        return dict(self.record)


def _lock_repositories(packages: list, repositories: list) -> List[Dict[str, str]]:
    ensemble = SimpleNamespace(
        packages={
            record["package_id"]: SimpleNamespace(repositories=[FakeRepoView(record)])
            for record in packages
        },
        repositories={
            record.get("name") or record["url"]: FakeRepoView(record)
            for record in repositories
        },
    )
    return Lock(ensemble).lock_repositories()


def test_lock_repositories_order_is_independent_of_resolution_order() -> None:
    packages = [
        dict(url="https://example.com/b.git", package_id="example.com/b"),
        dict(url="https://example.com/a.git", package_id="example.com/a"),
        dict(url="https://example.com/c.git", package_id="example.com/c"),
    ]
    repositories = [
        dict(url="file:///project", name="self"),
        dict(url="https://example.com/cloudmap.git", name="cloudmap"),
    ]
    first = _lock_repositories(packages, repositories)
    second = _lock_repositories(packages[::-1], repositories[::-1])
    assert first == second
    assert [r.get("package_id") or r["name"] for r in first] == [
        "example.com/a",
        "example.com/b",
        "example.com/c",
        "self",
        "cloudmap",
    ]


def test_tool_versions_are_sorted(tmp_path) -> None:
    from unfurl.localenv import Project

    versions = [f"3.{minor}.1" for minor in (7, 22, 3, 15, 9, 1, 30, 11)]
    (tmp_path / ".tool-versions").write_text("helm " + " ".join(versions) + "\n")
    tool_versions: Dict[str, set] = {}
    Project.get_asdf_paths(str(tmp_path), str(tmp_path / "asdf"), tool_versions)
    ensemble = SimpleNamespace(localEnv=SimpleNamespace(toolVersions=tool_versions))
    assert Lock(ensemble).lock_runtime()["toolVersions"]["helm"] == sorted(versions)
