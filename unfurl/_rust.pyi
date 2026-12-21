# Types for `unfurl._rust`, the extension module built from `rust/py`, kept by
# hand: the solver's from `rust/solver`, the git-sync binding's from
# `rust/py/src/cloudmap.rs`, the YAML loader's from `rust/py/src/yaml.rs`.

import builtins
from typing import Callable, Dict, List, Optional, Tuple, TypedDict

from .solver import Node
from .util import JsonValue

class QueryType:
    TransitiveRelation: QueryType
    TransitiveRelationType: QueryType
    RequiredBy: QueryType
    RequiredByType: QueryType
    Sources: QueryType
    Targets: QueryType
    PropSource: QueryType
    EntityType: QueryType

Query = List[Tuple[QueryType, str, str]]

class SimpleValue:
    class integer(SimpleValue):
        v: int
        def __init__(self, v: int) -> None: ...

    class string(SimpleValue):
        v: str
        def __init__(self, v: str) -> None: ...

    class boolean(SimpleValue):
        v: bool
        def __init__(self, v: bool) -> None: ...

    class float(SimpleValue):
        v: builtins.float
        def __init__(self, v: builtins.float) -> None: ...

    class list(SimpleValue):
        v: List[ToscaValue]
        def __init__(self, v: List[ToscaValue]) -> None: ...

    class range(SimpleValue):
        v: Tuple[int, int]
        def __init__(self, v: Tuple[int, int]) -> None: ...

    class map(SimpleValue):
        v: Dict[str, ToscaValue]
        def __init__(self, v: Dict[str, ToscaValue]) -> None: ...

class ToscaValue:
    v: SimpleValue
    type_name: Optional[str]
    def __init__(self, value: SimpleValue, name: Optional[str] = None) -> None: ...

class Constraint:
    v: ToscaValue
    class equal(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class greater_than(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class greater_or_equal(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class less_than(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class less_or_equal(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class in_range(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class valid_values(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class length(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class min_length(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class max_length(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class version(Constraint):
        def __init__(self, v: ToscaValue) -> None: ...

    class pattern(Constraint):
        compiled: CompiledPattern
        def __init__(self, v: ToscaValue, compiled: CompiledPattern) -> None: ...

class CompiledPattern:
    @property
    def pattern(self) -> str: ...

class CriteriaTerm:
    class NodeName(CriteriaTerm):
        n: str
        def __init__(self, n: str) -> None: ...

    class NodeType(CriteriaTerm):
        n: str
        def __init__(self, n: str) -> None: ...

    class CapabilityName(CriteriaTerm):
        n: str
        def __init__(self, n: str) -> None: ...

    class CapabilityTypeGroup(CriteriaTerm):
        names: List[str]
        def __init__(self, names: List[str]) -> None: ...

    class PropFilter(CriteriaTerm):
        n: str
        capability: Optional[str]
        constraints: List[Constraint]
        def __init__(
            self, n: str, capability: Optional[str], constraints: List[Constraint]
        ) -> None: ...

    class NodeMatch(CriteriaTerm):
        start_node: str
        query: Query
        def __init__(self, start_node: str, query: Query) -> None: ...

class FieldValue:
    class Property(FieldValue):
        value: Optional[ToscaValue]
        computed: Optional[Tuple[str, Query]]
        def __init__(
            self, value: Optional[ToscaValue], computed: Optional[Tuple[str, Query]]
        ) -> None: ...

    class Capability(FieldValue):
        tosca_type: str
        properties: List[Field]
        def __init__(self, tosca_type: str, properties: List[Field]) -> None: ...

    class Requirement(FieldValue):
        terms: List[CriteriaTerm]
        tosca_type: Optional[str]
        restrictions: List[Field]
        def __init__(
            self,
            terms: List[CriteriaTerm],
            tosca_type: Optional[str],
            restrictions: List[Field],
        ) -> None: ...

class Field:
    name: str
    value: FieldValue
    def __init__(self, name: str, value: FieldValue) -> None: ...
    def has_field_type(self, value: FieldValue) -> bool: ...

def solve(
    nodes: Dict[str, Node], type_parents: Dict[str, List[str]]
) -> Dict[Tuple[str, str], List[Tuple[str, str]]]: ...
def make_pattern_constraint(pattern: str) -> Constraint: ...
def regex_match_exact(pattern: Constraint, text: str) -> bool: ...

class Outcome(TypedDict):
    files_seen: int
    files_parsed: int
    records_upserted: int
    records_deleted: int
    written: List[str]
    caught_up: List[str]
    conflicts: List[Tuple[str, str, str]]
    failed: List[Tuple[str, str]]
    unparsed: List[Tuple[str, str]]
    invalid: List[str]

class GitSyncDB:
    @staticmethod
    def open(repo_path: str, db_url: str, file_path: str) -> GitSyncDB: ...
    def open_on(self, repo_path: str, file_path: str) -> GitSyncDB: ...
    def has_file(self) -> bool: ...
    def scan(self, rebuild_missing: bool = False) -> Outcome: ...
    def find(
        self,
        section: str,
        key: Optional[str] = None,
        type_names: Optional[List[str]] = None,
        subtypes: bool = True,
        alias: bool = True,
    ) -> List[Tuple[str, str, JsonValue, int]]: ...
    def write(
        self, ops: List[Tuple[str, str, Optional[JsonValue], Optional[int]]]
    ) -> Tuple[List[Optional[int]], List[Tuple[str, str, str]]]: ...
    def upsert(self, section: str, key: str, record: JsonValue) -> None: ...
    def delete(self, section: str, key: str) -> None: ...
    def conflicts(self) -> List[Tuple[str, str]]: ...
    def resolve(self, section: str, key: str) -> None: ...
    def save(self) -> Outcome: ...
    def commit(self, message: str) -> Optional[str]: ...
    def wait_for_text_index(self) -> int: ...
    def close(self) -> None: ...

class GitSyncError(Exception): ...
class GitSyncConflict(GitSyncError): ...
class CommitMissing(GitSyncError): ...

def load_yaml(
    text: str,
    path: Optional[str],
    mapping: type,
    sequence: Optional[type],
    tags: Dict[str, Callable[[str], object]],
    expand_aliases: bool = False,
) -> object: ...

class YamlUnsupported(ValueError):
    """``args`` is ``(reason, detail)``."""
