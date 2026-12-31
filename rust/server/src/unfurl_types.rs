#![allow(unused_imports, dead_code, deprecated, clippy::all)]
use axum::response::IntoResponse;
use serde::{Deserialize, Serialize};
use validator::Validate;
static REGEX_CLOUDMAP_INSTANTIATION_SOURCE: std::sync::LazyLock<regex::Regex> =
    std::sync::LazyLock::new(|| regex::Regex::new("^[^\\s]*$").expect("invalid regex"));
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
#[serde(untagged)]
pub enum AppliedKind {
    #[default]
    String(String),
    Object(serde_json::Value),
}
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
#[serde(untagged)]
pub enum ArrayKind {
    #[default]
    ExportResponseDeployment(ExportResponseDeployment),
    Object(std::collections::HashMap<String, serde_json::Value>),
}
/// JSON body for /batch_patch -- used by the Rust proxy to forward
/// a batch of write requests that share the same branch and latest_commit.
///
/// The ``requests`` list preserves the original submission order so the
/// Python backend can apply each operation sequentially before pushing once.
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct BatchPatchBody {
    /// Branch the batch writes to. Required, as on the requests it batches -- each of those must name it too.
    #[validate(length(min = 1u64))]
    pub branch: String,
    /// Latest known commit hash for optimistic concurrency checks
    pub latest_commit: Option<String>,
    /// Internal version counter, external clients should omit this field
    pub queueid: Option<i64>,
    /// Ordered list of original requests, each with 'endpoint' key and the original body fields
    pub requests: Vec<std::collections::HashMap<String, serde_json::Value>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// What /clear_project_file_cache cleared.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ClearProjectResponse {
    /// How many of the project's cache keys were cleared
    pub cleared: i64,
    /// Whether the project had any clones here
    pub found: bool,
    /// The clones kept for holding work their remote lacks; `force` removes them too
    pub kept: Vec<ClearProjectResponseKeptClone>,
    /// The clones removed, relative to the clone root
    pub removed: Vec<String>,
}
/// A clone /clear_project_file_cache kept, and why.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ClearProjectResponseKeptClone {
    /// The clone's directory, relative to the clone root
    pub path: String,
    /// The work its remote lacks: uncommitted changes, or commits not pushed
    pub reason: String,
}
/// Request body for ``POST /cloudmap/analyze``; mirrors ``unfurl cloudmap analyze``.
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
#[serde(default)]
pub struct CloudMapAnalyzeRequest {
    /// URLs to add a record for: a git URL, a ``pkg:`` PURL, a container image name or a service URL.
    pub add: Option<Vec<String>>,
    /// Whether to analyze repository contents. "save-only" clones the repository without analyzing it; the default analyzes a file named in the URL but not a whole repository. "yes" analyzes a URL already in the cloudmap again; the records it no longer produces stay but no longer list it as a source. "metadata" refreshes an existing repository record from its host without cloning, keeping what earlier analysis found, and otherwise acts like "no"; a URL whose record didn't change is reported as skipped.
    #[default(Some(Default::default()))]
    pub analyze: Option<CloudMapAnalyzeRequestAnalyze>,
    /// Branch to write to; defaults to ``main``.
    pub branch: Option<String>,
    /// Path of the cloudmap file inside the repo.
    pub cloudmap_path: Option<String>,
    /// Whether to commit the new records to git, as ``commit`` on ``POST /cloudmap``: absent, at once with the python server, in the background with the rust one, and not at all in its dev mode.
    pub commit: Option<bool>,
    /// Commit message; falls back to one listing the records added.
    pub commit_msg: Option<String>,
    /// URLs of repositories that no longer exist: their records are kept with ``status: deleted``.
    pub deleted: Option<Vec<String>>,
    /// Last commit oid the client observed. Forwarded to git-level OCC checks.
    pub latest_commit: Option<String>,
    /// Renamed or transferred repositories: the record at the previous URL is kept with ``status: moved`` and ``moved_to`` set. Add the new URL to ``add`` to record the repository there.
    #[validate(nested)]
    pub moved: Option<Vec<CloudMapAnalyzeRequestRepositoryMove>>,
    /// URLs of repositories that are no longer publicly accessible: their records are kept with ``private: true``.
    pub private: Option<Vec<String>>,
    /// Git credential token; can also be sent via the ``X-Git-Credentials`` header.
    pub private_token: Option<String>,
    /// Git credential username; can also be sent via the ``X-Git-Credentials`` header.
    pub username: Option<String>,
}
/// Whether to analyze repository contents. "save-only" clones the repository without analyzing it; the default analyzes a file named in the URL but not a whole repository. "yes" analyzes a URL already in the cloudmap again; the records it no longer produces stay but no longer list it as a source. "metadata" refreshes an existing repository record from its host without cloning, keeping what earlier analysis found, and otherwise acts like "no"; a URL whose record didn't change is reported as skipped.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Deserialize, Serialize, oas3_gen_support::Default)]
pub enum CloudMapAnalyzeRequestAnalyze {
    #[serde(rename = "default")]
    #[default]
    Default,
    #[serde(rename = "yes")]
    Yes,
    #[serde(rename = "no")]
    No,
    #[serde(rename = "save-only")]
    SaveOnly,
    #[serde(rename = "metadata")]
    Metadata,
}
impl core::fmt::Display for CloudMapAnalyzeRequestAnalyze {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Default => write!(f, "default"),
            Self::Yes => write!(f, "yes"),
            Self::No => write!(f, "no"),
            Self::SaveOnly => write!(f, "save-only"),
            Self::Metadata => write!(f, "metadata"),
        }
    }
}
impl core::str::FromStr for CloudMapAnalyzeRequestAnalyze {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "default" => Ok(Self::Default),
            "yes" => Ok(Self::Yes),
            "no" => Ok(Self::No),
            "save-only" => Ok(Self::SaveOnly),
            "metadata" => Ok(Self::Metadata),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "default, yes, no, save-only, metadata"
            )),
        }
    }
}
/// A repository that was renamed or transferred.
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct CloudMapAnalyzeRequestRepositoryMove {
    /// The repository's previous URL.
    #[validate(length(min = 1u64))]
    pub from: String,
    /// The repository's new URL.
    #[validate(length(min = 1u64))]
    pub to: String,
}
/// Response from ``POST /cloudmap/analyze``.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapAnalyzeResponse {
    /// The record each URL that was added or updated resolved to; for a ``moved`` repository, its previous URL.
    pub added: Option<Vec<CloudMapAnalyzeResponseAnalyzedRecord>>,
    /// The repository's commit hash after the request was handled: the new commit when one was made, otherwise the unchanged HEAD.
    pub commit: Option<String>,
    /// URLs that were already in the cloudmap, that failed to produce a record, or (for ``deleted``, ``private`` and ``moved``) whose record isn't in the cloudmap or already said so.
    pub skipped: Option<Vec<String>>,
}
/// The record a URL passed to ``POST /cloudmap/analyze`` resolved to.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapAnalyzeResponseAnalyzedRecord {
    /// Record key within the section.
    pub key: String,
    /// CloudMap section, e.g. ``repositories``.
    pub section: String,
    /// The URL as given in the request.
    pub url: String,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
#[serde(default)]
pub struct CloudMapDocument {
    #[serde(rename = "apiVersion")]
    pub api_version: CloudMapDocumentApiVersion,
    /// Tangible object that instantiates services or other artifacts. Artifact ID is either a package URL (see <https://github.com/package-url/purl-spec>) or repository URL with path.
    pub artifacts: Option<std::collections::HashMap<String, Box<CloudmapArtifact>>>,
    /// Components that are produced or consumed by artifacts and services. Components describe relationships (references, instantiates, dependencies) and are identified by URL or label.
    pub components: Option<std::collections::HashMap<String, Box<CloudmapComponent>>>,
    /// Build and deployment information for artifacts and services. Keys are URLs.
    pub instantiations: Option<std::collections::HashMap<String, Box<CloudmapInstantiation>>>,
    #[default("CloudMap".to_string())]
    pub kind: String,
    /// Metadata of components, services, instantiations, types and the CloudMap itself.
    #[validate(nested)]
    pub metadata: Option<CloudmapMetadata>,
    /// Git repositories. Keys are URLs that start with git://
    pub repositories: Option<std::collections::HashMap<String, CloudmapRepository>>,
    /// Instances of services.
    pub services: Option<std::collections::HashMap<String, Box<CloudmapService>>>,
    /// Type definitions for artifacts, services, software, and capabilities.
    pub types: Option<std::collections::HashMap<String, Box<CloudmapType>>>,
}
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudMapDocumentApiVersion {
    #[serde(rename = "unfurl/v1alpha1")]
    #[default]
    UnfurlV1alpha1,
    #[serde(rename = "unfurl/v1.0.0")]
    UnfurlV100,
}
impl core::fmt::Display for CloudMapDocumentApiVersion {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::UnfurlV1alpha1 => write!(f, "unfurl/v1alpha1"),
            Self::UnfurlV100 => write!(f, "unfurl/v1.0.0"),
        }
    }
}
impl core::str::FromStr for CloudMapDocumentApiVersion {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "unfurl/v1alpha1" => Ok(Self::UnfurlV1alpha1),
            "unfurl/v1.0.0" => Ok(Self::UnfurlV100),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "unfurl/v1alpha1, unfurl/v1.0.0"
            )),
        }
    }
}
/// Pydantic wrapper for :class:`GraphJson`, used by ``@app.output``.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResponse {
    /// Error message when the record is not found
    pub error: Option<String>,
    /// List of root record references (single-record mode)
    pub roots: Option<Vec<CloudMapResponseRecordRef>>,
    /// Map of section name → {url → GraphNodeJson}
    pub sections: Option<
        std::collections::HashMap<
            String,
            std::collections::HashMap<String, CloudMapResponseGraphNodeJson>,
        >,
    >,
    /// True when ``limit`` cut the walk short: a reference past the cut has no ``kind`` and no ``missing``, and no node. Only the Rust server sets it.
    pub truncated: Option<bool>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// A node in the JSON graph representation.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResponseGraphNodeJson {
    pub kind: Option<String>,
    pub rels: Option<std::collections::HashMap<String, Vec<serde_json::Value>>>,
    pub url: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// A reference to a record in the graph, used in relationship lists.
/// Under ``upstream_refs``, ``label`` summarizes how the repository's refs
/// compare with the upstream's, and ``refs`` is its ``upstream_refs`` entry.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResponseRecordRef {
    pub kind: Option<String>,
    pub label: Option<String>,
    pub missing: Option<bool>,
    /// How a repository's branches and tags compare with an upstream repository's.
    pub refs: Option<CloudMapResponseUpstreamRefsDict>,
    pub type_refs: Option<Vec<CloudMapResponseTypeRefJson>>,
    pub url: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// A type reference in the graph, used in relationship lists.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResponseTypeRefJson {
    pub constraints: Option<std::collections::HashMap<String, serde_json::Value>>,
    pub label: Option<String>,
    #[serde(rename = "type")]
    pub r#type: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// How a branch or tag compares with the corresponding ref in an upstream repository.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResponseUpstreamRefDict {
    pub ahead: Option<i64>,
    pub behind: Option<i64>,
    pub commit: Option<String>,
    pub local_commit: Option<String>,
    pub merge_base: Option<String>,
    #[serde(rename = "ref")]
    pub r#ref: Option<String>,
    pub status: Status,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// How a repository's branches and tags compare with an upstream repository's.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResponseUpstreamRefsDict {
    pub branches: Option<std::collections::HashMap<String, CloudMapResponseUpstreamRefDict>>,
    pub tags: Option<std::collections::HashMap<String, CloudMapResponseUpstreamRefDict>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// The queried (and optionally filtered) CloudMap document under ``result``. ``followed``, ``conflicts`` and ``next_page_token`` appear only when the request asked for what they carry, so their absence is meaningful rather than empty.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResult {
    /// The head commit the records were read at: the ``latest_commit`` for a write based on this read. Null for a repository with no commits; absent from a server that doesn't report it.
    pub commit: Option<String>,
    /// Records the response holds more than one version of. Copies -- records sharing a key in two files, or in two branches or repositories a read covers -- come on every read, grouped by the ``origin``, ``branch`` and ``file`` they're in: every copy, the one ``result`` shows included, which is just the first in sort order and carries ``unfurl.server.origin``, ``unfurl.server.branch`` and ``unfurl.server.file`` (a write drops them). The working tree's side of records the database disagrees with, grouped by the ``commit`` that carries them, comes only when the request asked for ``conflicts``; then an empty array means there are none. Grouped rather than merged into ``result`` because a record can be contested from more than one commit, and because the two versions of a record share a key and would otherwise collide. Only records still contested appear: once a write has settled one the decision is made, and it drops out.
    pub conflicts: Option<Vec<CloudMapResultConflict>>,
    /// Records discovered by walking the graph from the records under ``result``. Present only when the request asked to ``follow``.
    pub followed: Option<CloudMapDocument>,
    /// True when ``follow``'s limit left out records the walk would otherwise have returned; absent otherwise.
    pub followed_truncated: Option<bool>,
    /// Cursor to pass as ``page_token`` for the next page. Present only on a ``limit`` request that has one -- its absence ends the walk.
    pub next_page_token: Option<String>,
    pub result: CloudMapDocument,
    /// The ``since_version`` for the next read: it misses nothing written after this one. Absent from a server that doesn't track versions.
    pub version: Option<i64>,
}
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudMapResultConflict {
    /// The branch holding this group's copies.
    pub branch: Option<String>,
    /// Commit carrying this version of the records, or null when the file's content is not in git yet. Set on the working tree's side of a conflict.
    pub commit: Option<String>,
    /// The file holding this group's copies.
    pub file: Option<String>,
    /// ``copies``: the records the group's ``origin``, ``branch`` and ``file`` hold, of keys the response has more than one of. ``conflict``: the working tree's side of records the database disagrees with.
    pub kind: CloudMapResultConflictKind,
    /// The repository holding this group's copies of records the response has more than one of.
    pub origin: Option<String>,
    pub records: CloudMapDocument,
}
/// ``copies``: the records the group's ``origin``, ``branch`` and ``file`` hold, of keys the response has more than one of. ``conflict``: the working tree's side of records the database disagrees with.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudMapResultConflictKind {
    #[serde(rename = "copies")]
    #[default]
    Copies,
    #[serde(rename = "conflict")]
    Conflict,
}
impl core::fmt::Display for CloudMapResultConflictKind {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Copies => write!(f, "copies"),
            Self::Conflict => write!(f, "conflict"),
        }
    }
}
impl core::str::FromStr for CloudMapResultConflictKind {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "copies" => Ok(Self::Copies),
            "conflict" => Ok(Self::Conflict),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "copies, conflict"
            )),
        }
    }
}
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudmapArtifact {
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub contains: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub dependencies: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Cryptographic digest of the artifact.
    pub digest: Option<String>,
    /// Indicates whether the artifact identifier refers to an artifact that will not change.
    pub immutable: Option<bool>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiated_by: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiates: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Human-readable metadata about the artifact.
    pub metadata: Option<serde_json::Value>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub references: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Scheduled Release for an artifact or service.
    pub release_schedule: Option<Vec<serde_json::Value>>,
    pub status: Option<CloudmapLifecycleStatus>,
    /// List of available tags for this artifact (e.g., container image tags).
    pub tags: Option<Vec<String>>,
    /// Type references with optional constraints. Keys are type names, values are either null or objects with constraint properties such as version. The key "metadata" isn't a type name: it holds metadata about the URL these types are given for, such as when it last changed the record (``last_changed``).
    #[serde(rename = "type")]
    pub r#type: Option<Box<CloudmapTypeRef>>,
    /// Artifacts that are variants of this artifact (for example, releases or snapshots). Each artifact inherits the metadata of this one unless overridden in its declaration. Identifiers should share the base ID as this package. If versions share the same digest, the artifact identifier refers to the same physical artifact, such as a tagged container image.
    pub versions: Option<std::collections::HashMap<String, Box<CloudmapArtifact>>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapComponent {
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub contains: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub dependencies: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiated_by: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiates: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Metadata of components, services, instantiations, types and the CloudMap itself.
    #[validate(nested)]
    pub metadata: Option<CloudmapMetadata>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub references: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    pub status: Option<CloudmapLifecycleStatus>,
    /// Type references with optional constraints. Keys are type names, values are either null or objects with constraint properties such as version. The key "metadata" isn't a type name: it holds metadata about the URL these types are given for, such as when it last changed the record (``last_changed``).
    #[serde(rename = "type")]
    pub r#type: Option<Box<CloudmapTypeRef>>,
    /// Components that are variants of this component (for example, different versions or configurations). Each component inherits the metadata of this one unless overridden in its declaration.
    pub versions: Option<std::collections::HashMap<String, Box<CloudmapComponent>>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Metadata discovery information.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudmapDiscovery {
    /// Marks a record ``unfurl cloudmap gc`` can remove, and says what keeps it. ``"owners"``: a chain of owners leads to it from a record without a mark. A record owns the file artifacts it names in ``contains``, the records it names in ``instantiates`` and, for an instantiation, ``instantiated``, and the records whose ``instantiated_by`` or ``source`` names it. ``"namespace"``: the repository its key derives from is kept, the repository of a file artifact (``<repository>#<rev>:<path>``) or the one whose package names a type or component (``Name@<package>``). Analysis sets the mark; a write that isn't from analysis removes it. A cloud map's ``true`` reads as ``"owners"``.
    pub dependent: Option<CloudmapDiscoveryDependent>,
    /// Date and time analysis or a repository host sync last changed the record, conforming to RFC 3339. Each analysis in ``sources`` records when it last changed the record in its own ``last_changed``.
    pub last_changed: Option<chrono::DateTime<chrono::Utc>>,
    /// Date and time of the last metadata check, conforming to RFC 3339.
    pub last_checked: Option<chrono::DateTime<chrono::Utc>>,
    /// Map of URLs that were used for metadata discovery, such as API URLs or PR URLs for manual edits, or of analyzer components, whose entries record what their analysis applied.
    pub sources: Option<std::collections::HashMap<String, Option<CloudmapSource>>>,
}
/// Marks a record ``unfurl cloudmap gc`` can remove, and says what keeps it. ``"owners"``: a chain of owners leads to it from a record without a mark. A record owns the file artifacts it names in ``contains``, the records it names in ``instantiates`` and, for an instantiation, ``instantiated``, and the records whose ``instantiated_by`` or ``source`` names it. ``"namespace"``: the repository its key derives from is kept, the repository of a file artifact (``<repository>#<rev>:<path>``) or the one whose package names a type or component (``Name@<package>``). Analysis sets the mark; a write that isn't from analysis removes it. A cloud map's ``true`` reads as ``"owners"``.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudmapDiscoveryDependent {
    #[serde(rename = "owners")]
    #[default]
    Owners,
    #[serde(rename = "namespace")]
    Namespace,
}
impl core::fmt::Display for CloudmapDiscoveryDependent {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Owners => write!(f, "owners"),
            Self::Namespace => write!(f, "namespace"),
        }
    }
}
impl core::str::FromStr for CloudmapDiscoveryDependent {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "owners" => Ok(Self::Owners),
            "namespace" => Ok(Self::Namespace),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "owners, namespace"
            )),
        }
    }
}
/// **(Deprecated)** Inline artifact
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudmapInlineArtifact {
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapInstantiation {
    /// Cryptographic digest of the document referenced by the instantiation URL.
    pub digest: Option<String>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub inputs: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiated: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Metadata of components, services, instantiations, types and the CloudMap itself.
    #[validate(nested)]
    pub metadata: Option<CloudmapMetadata>,
    /// If instantiation URL references a repository, source control revision of that repository.
    pub revision: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub source: Option<String>,
    /// If source URL references a repository, the branch or tag name.
    pub source_ref: Option<String>,
    /// If source URL references a repository, the source control revision of that repository.
    pub source_revision: Option<String>,
    pub status: Option<CloudmapLifecycleStatus>,
    /// Type references with optional constraints. Keys are type names, values are either null or objects with constraint properties such as version. The key "metadata" isn't a type name: it holds metadata about the URL these types are given for, such as when it last changed the record (``last_changed``).
    #[serde(rename = "type")]
    pub r#type: Option<Box<CloudmapTypeRef>>,
    /// Instantiations that are variants of this instantiation (for example, different deployments or environments). Each instantiation inherits the metadata of this one unless overridden in its declaration.
    pub versions: Option<std::collections::HashMap<String, Box<CloudmapInstantiation>>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudmapLifecycleStatus {
    #[serde(rename = "wishlist")]
    #[default]
    Wishlist,
    #[serde(rename = "model")]
    Model,
    #[serde(rename = "planned")]
    Planned,
    #[serde(rename = "development")]
    Development,
    #[serde(rename = "alpha")]
    Alpha,
    #[serde(rename = "beta")]
    Beta,
    #[serde(rename = "production")]
    Production,
    #[serde(rename = "maintenance")]
    Maintenance,
    #[serde(rename = "unmaintained")]
    Unmaintained,
    #[serde(rename = "deprecated")]
    Deprecated,
    #[serde(rename = "removed")]
    Removed,
}
impl core::fmt::Display for CloudmapLifecycleStatus {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Wishlist => write!(f, "wishlist"),
            Self::Model => write!(f, "model"),
            Self::Planned => write!(f, "planned"),
            Self::Development => write!(f, "development"),
            Self::Alpha => write!(f, "alpha"),
            Self::Beta => write!(f, "beta"),
            Self::Production => write!(f, "production"),
            Self::Maintenance => write!(f, "maintenance"),
            Self::Unmaintained => write!(f, "unmaintained"),
            Self::Deprecated => write!(f, "deprecated"),
            Self::Removed => write!(f, "removed"),
        }
    }
}
impl core::str::FromStr for CloudmapLifecycleStatus {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "wishlist" => Ok(Self::Wishlist),
            "model" => Ok(Self::Model),
            "planned" => Ok(Self::Planned),
            "development" => Ok(Self::Development),
            "alpha" => Ok(Self::Alpha),
            "beta" => Ok(Self::Beta),
            "production" => Ok(Self::Production),
            "maintenance" => Ok(Self::Maintenance),
            "unmaintained" => Ok(Self::Unmaintained),
            "deprecated" => Ok(Self::Deprecated),
            "removed" => Ok(Self::Removed),
            _ => {
                Err(
                    format!(
                        "unknown variant '{}', expected one of: {}", s,
                        "wishlist, model, planned, development, alpha, beta, production, maintenance, unmaintained, deprecated, removed"
                    ),
                )
            }
        }
    }
}
/// Metadata of components, services, instantiations, types and the CloudMap itself.
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapMetadata {
    /// Date and time on which the resource was created, conforming to RFC 3339.
    pub created: Option<chrono::DateTime<chrono::Utc>>,
    /// Human-readable description.
    pub description: Option<String>,
    /// How this metadata was discovered.
    pub discovery: Option<CloudmapDiscovery>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub discussion_url: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub documentation_url: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub fork_of: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub homepage_url: Option<String>,
    /// Informal pointer to source ref (branch or tag name).
    pub source_ref: Option<String>,
    /// Informal pointer to source code revision. Use when deployment information is not available.
    pub source_revision: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub source_url: Option<String>,
    /// License(s) as an SPDX License Expression.
    pub spdx_licenses: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub thumbnail_url: Option<String>,
    /// Human-readable title.
    pub title: Option<String>,
    /// List of topic or categories associated with the resource.
    pub topics: Option<Vec<String>>,
    /// Name of the distributing entity, organization, or individual.
    pub vendor: Option<String>,
    /// Version. The version may match a label or tag in the source code repository or may be Semantic Versioning-compatible.
    pub version: Option<CloudmapSharedMetadataVersion>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Common relationships used by artifacts and components to describe how they relate to other records and types. Each field is a typedURLs map whose key is a URL or label and whose value is an optional type reference.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudmapRelationships {
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub contains: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub dependencies: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiated_by: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiates: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub references: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
}
/// Scheduled Release for an artifact or service.
pub type CloudmapReleaseSchedule = Vec<CloudmapReleaseScheduleCloudmapReleaseSchedule>;
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapReleaseScheduleCloudmapReleaseSchedule {
    /// The date and time the release will happen (RFC 3339 format).
    pub effective_date: Option<chrono::DateTime<chrono::Utc>>,
    pub status: Option<CloudmapLifecycleStatus>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub url: Option<String>,
    /// Version of the upcoming release.
    pub version: Option<CloudmapReleaseScheduleCloudmapReleaseScheduleVersion>,
}
/// Version of the upcoming release.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
#[serde(untagged)]
pub enum CloudmapReleaseScheduleCloudmapReleaseScheduleVersion {
    #[default]
    String(String),
    Number(f64),
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapRepository {
    /// Map of branch names to their commit SHA hashes.
    pub branches: Option<std::collections::HashMap<String, String>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub contains: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Default branch name (e.g., main, master).
    pub default_branch: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub fork_of: Option<String>,
    /// Deprecated: replaced by the record's key (url). URL of the repository, used instead of the key when the cloudmap is loaded.
    #[deprecated]
    pub git: Option<String>,
    /// Initial commit of the default branch.
    pub initial_revision: Option<String>,
    /// Internal identifier from the repository host (e.g., GitHub repository ID).
    pub internal_id: Option<String>,
    /// Metadata about the repository that isn't stored in the git repository itself but might be provided by the host (e.g., metadata found on the repository's GitHub or GitLab project page).
    pub metadata: Option<serde_json::Value>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub mirror_of: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub moved_to: Option<String>,
    /// Repository name.
    pub name: Option<String>,
    /// Deprecated: replaced by contains. Map of repository file paths to either an inline artifact definition (see inlineArtifact) or a {type, artifact} entry, migrated to contains (and artifacts and types) when the cloudmap is loaded.
    #[deprecated]
    pub notable: Option<std::collections::HashMap<String, serde_json::Value>>,
    /// Project path relative to base location of git repositories on the host.
    pub path: Option<String>,
    /// True if the repository is not publicly accessible.
    pub private: Option<bool>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub project_url: Option<String>,
    /// List of protocols available to clone the repository (e.g., https, ssh).
    pub protocols: Option<Vec<String>>,
    /// URL of the service hosting this repository.
    pub service: Option<String>,
    /// Status of the repository (e.g., active, deleted, archived).
    pub status: Option<CloudmapRepositoryStatus>,
    /// Map of tag names to their commit SHA hashes.
    pub tags: Option<std::collections::HashMap<String, String>>,
    /// Map of upstream repository URLs (usually fork_of or mirror_of) to how this repository's branches and tags compare with that repository's. Refs at the same commit as the upstream's are left out, so an empty entry means every ref matched; an upstream with no entry wasn't compared.
    pub upstream_refs: Option<std::collections::HashMap<String, serde_json::Value>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Status of the repository (e.g., active, deleted, archived).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudmapRepositoryStatus {
    #[serde(rename = "active")]
    #[default]
    Active,
    #[serde(rename = "archived")]
    Archived,
    #[serde(rename = "moved")]
    Moved,
    #[serde(rename = "deleted")]
    Deleted,
}
impl core::fmt::Display for CloudmapRepositoryStatus {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Active => write!(f, "active"),
            Self::Archived => write!(f, "archived"),
            Self::Moved => write!(f, "moved"),
            Self::Deleted => write!(f, "deleted"),
        }
    }
}
impl core::str::FromStr for CloudmapRepositoryStatus {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "active" => Ok(Self::Active),
            "archived" => Ok(Self::Archived),
            "moved" => Ok(Self::Moved),
            "deleted" => Ok(Self::Deleted),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "active, archived, moved, deleted"
            )),
        }
    }
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapService {
    /// Access to the service (who can resolve the URL).
    pub access: Option<CloudmapServiceAccess>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub connections: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub endpoints: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiated_by: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Metadata of components, services, instantiations, types and the CloudMap itself.
    #[validate(nested)]
    pub metadata: Option<CloudmapMetadata>,
    /// Service policies and legal information.
    #[validate(nested)]
    pub policies: Option<CloudmapServicePolicies>,
    /// Scheduled Release for an artifact or service.
    pub release_schedule: Option<Vec<serde_json::Value>>,
    pub status: Option<CloudmapLifecycleStatus>,
    /// Type references with optional constraints. Keys are type names, values are either null or objects with constraint properties such as version. The key "metadata" isn't a type name: it holds metadata about the URL these types are given for, such as when it last changed the record (``last_changed``).
    #[serde(rename = "type")]
    pub r#type: Option<Box<CloudmapTypeRef>>,
    /// Services that are variants of this service (for example, different versions or environments). Each service inherits the metadata of this one unless overridden in its declaration. Identifiers should share the base URL as this service.
    pub versions: Option<std::collections::HashMap<String, Box<CloudmapService>>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Access to the service (who can resolve the URL).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudmapServiceAccess {
    #[serde(rename = "public")]
    #[default]
    Public,
    #[serde(rename = "private")]
    Private,
    #[serde(rename = "none")]
    None,
}
impl core::fmt::Display for CloudmapServiceAccess {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Public => write!(f, "public"),
            Self::Private => write!(f, "private"),
            Self::None => write!(f, "none"),
        }
    }
}
impl core::str::FromStr for CloudmapServiceAccess {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "public" => Ok(Self::Public),
            "private" => Ok(Self::Private),
            "none" => Ok(Self::None),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "public, private, none"
            )),
        }
    }
}
/// Service policies and legal information.
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapServicePolicies {
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub privacy_policy: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub terms_of_service: Option<String>,
}
/// Metadata fields shared by every kind of record. Artifact and repository metadata add their own.
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapSharedMetadata {
    /// Date and time on which the resource was created, conforming to RFC 3339.
    pub created: Option<chrono::DateTime<chrono::Utc>>,
    /// Human-readable description.
    pub description: Option<String>,
    /// How this metadata was discovered.
    pub discovery: Option<CloudmapDiscovery>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub discussion_url: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub documentation_url: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub fork_of: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub homepage_url: Option<String>,
    /// Informal pointer to source ref (branch or tag name).
    pub source_ref: Option<String>,
    /// Informal pointer to source code revision. Use when deployment information is not available.
    pub source_revision: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub source_url: Option<String>,
    /// License(s) as an SPDX License Expression.
    pub spdx_licenses: Option<String>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub thumbnail_url: Option<String>,
    /// Human-readable title.
    pub title: Option<String>,
    /// List of topic or categories associated with the resource.
    pub topics: Option<Vec<String>>,
    /// Name of the distributing entity, organization, or individual.
    pub vendor: Option<String>,
    /// Version. The version may match a label or tag in the source code repository or may be Semantic Versioning-compatible.
    pub version: Option<CloudmapSharedMetadataVersion>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Version. The version may match a label or tag in the source code repository or may be Semantic Versioning-compatible.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
#[serde(untagged)]
pub enum CloudmapSharedMetadataVersion {
    #[default]
    String(String),
    Number(f64),
}
/// A source of a record's metadata, such as a PR explaining a manual edit, or an analyzer, whose ``applied`` records what its analysis applied. An analysis merges ``applied`` and ``scopes`` into its analyzer's entry, and ``last_changed`` and ``type`` when it changes the record. It replaces its analyzer's earlier analysis, and that of any analyzer that shares one of its ``scopes``: it undoes what their ``applied`` lists that it doesn't apply (a key they added is removed and a key they replaced or deleted gets its old value back) and removes those four fields from their entries, removing an entry only when nothing is left in it. A write outside analysis removes the keys it changes from every entry's ``applied``.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudmapSource {
    /// The keys the analysis applied, as JSON pointers to the record's leaves without the leading "/" (e.g. "metadata/title"). A bare key is one the record didn't have; a key the analysis replaced or deleted is a one-key map to the value it had, which may be null. Empty only after writes outside analysis took over every key.
    pub applied: Option<Vec<AppliedKind>>,
    /// Explains the source, e.g. what a linked PR changed.
    pub description: Option<String>,
    /// Date and time the analysis last changed the record, conforming to RFC 3339.
    pub last_changed: Option<chrono::DateTime<chrono::Utc>>,
    /// Type names of the scopes the analyzer analyses in: an analysis by another analyzer that shares one replaces this one.
    pub scopes: Option<std::collections::HashMap<String, Option<()>>>,
    /// Type references with optional constraints. Keys are type names, values are either null or objects with constraint properties such as version. The key "metadata" isn't a type name: it holds metadata about the URL these types are given for, such as when it last changed the record (``last_changed``).
    #[serde(rename = "type")]
    pub r#type: Option<Box<CloudmapTypeRef>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct CloudmapType {
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub contains: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub dependencies: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// List of fully-qualified type names (but without versions) that this type extends. Nearest types should come first.
    pub extends: Option<Vec<String>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiated_by: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub instantiates: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// The kind of the type. One of: component, artifact, capability, or facet.
    pub kind: Option<CloudmapTypeKind>,
    /// Metadata of components, services, instantiations, types and the CloudMap itself.
    #[validate(nested)]
    pub metadata: Option<CloudmapMetadata>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub model: Option<String>,
    /// Fully-qualified name of the type. Repeats the key this type is stored under.
    pub name: Option<String>,
    /// JSON Schema describing the properties of instances of this type.
    pub properties: Option<serde_json::Value>,
    /// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
    pub references: Option<std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>>,
    /// A URL, or a relative one such as a path; no whitespace allowed.
    #[validate(regex(path = "REGEX_CLOUDMAP_INSTANTIATION_SOURCE"))]
    pub source: Option<String>,
    /// Maturity level of the type definition.
    pub status: Option<CloudmapTypeStatus>,
    /// Versions of this type, keyed by # and the version of the package it comes from (e.g. #v1.2.0). A version's name is this type's name with its key appended, and it inherits this type's kind unless it declares one.
    pub versions: Option<std::collections::HashMap<String, Box<CloudmapType>>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// The kind of the type. One of: component, artifact, capability, or facet.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudmapTypeKind {
    #[serde(rename = "component")]
    #[default]
    Component,
    #[serde(rename = "artifact")]
    Artifact,
    #[serde(rename = "capability")]
    Capability,
    #[serde(rename = "facet")]
    Facet,
}
impl core::fmt::Display for CloudmapTypeKind {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Component => write!(f, "component"),
            Self::Artifact => write!(f, "artifact"),
            Self::Capability => write!(f, "capability"),
            Self::Facet => write!(f, "facet"),
        }
    }
}
impl core::str::FromStr for CloudmapTypeKind {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "component" => Ok(Self::Component),
            "artifact" => Ok(Self::Artifact),
            "capability" => Ok(Self::Capability),
            "facet" => Ok(Self::Facet),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "component, artifact, capability, facet"
            )),
        }
    }
}
/// Type references with optional constraints. Keys are type names, values are either null or objects with constraint properties such as version. The key "metadata" isn't a type name: it holds metadata about the URL these types are given for, such as when it last changed the record (``last_changed``).
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudmapTypeRef {
    /// Metadata about the URL these types are given for.
    pub metadata: Option<serde_json::Value>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, Option<serde_json::Value>>,
}
/// Maturity level of the type definition.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum CloudmapTypeStatus {
    #[serde(rename = "draft")]
    #[default]
    Draft,
    #[serde(rename = "experimental")]
    Experimental,
    #[serde(rename = "stable")]
    Stable,
    #[serde(rename = "deprecated")]
    Deprecated,
    #[serde(rename = "removed")]
    Removed,
}
impl core::fmt::Display for CloudmapTypeStatus {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Draft => write!(f, "draft"),
            Self::Experimental => write!(f, "experimental"),
            Self::Stable => write!(f, "stable"),
            Self::Deprecated => write!(f, "deprecated"),
            Self::Removed => write!(f, "removed"),
        }
    }
}
impl core::str::FromStr for CloudmapTypeStatus {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "draft" => Ok(Self::Draft),
            "experimental" => Ok(Self::Experimental),
            "stable" => Ok(Self::Stable),
            "deprecated" => Ok(Self::Deprecated),
            "removed" => Ok(Self::Removed),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "draft, experimental, stable, deprecated, removed"
            )),
        }
    }
}
/// Map of URLs with optional type references. Keys are URLs, values are type references with optional constraints or "metadata". Alternatively, keys can be labels and its value a nested typed URL map.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct CloudmapTypedUrLs {
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, Option<Box<CloudmapTypeRef>>>,
}
/// How a branch or tag compares with the corresponding ref in an upstream repository.
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
#[serde(deny_unknown_fields)]
pub struct CloudmapUpstreamRef {
    /// Number of commits on this ref that aren't on the upstream ref.
    #[validate(range(min = 0i64))]
    pub ahead: Option<i64>,
    /// Number of commits on the upstream ref that aren't on this ref.
    #[validate(range(min = 0i64))]
    pub behind: Option<i64>,
    /// Commit SHA of the upstream ref when compared.
    pub commit: Option<String>,
    /// Commit SHA of this repository's ref when compared.
    pub local_commit: Option<String>,
    /// Commit SHA of the merge base of this ref and the upstream ref.
    pub merge_base: Option<String>,
    /// Name of the upstream ref, if it differs from this ref's name.
    #[serde(rename = "ref")]
    pub r#ref: Option<String>,
    /// identical, ahead, behind or diverged: as ahead and behind say. unrelated: the refs share no merge base. missing: the upstream has no corresponding ref. differs: the refs are at different commits, compared without a clone holding both. unknown: the upstream's record lists too many refs to say it has no corresponding ref.
    pub status: Status,
}
/// A URL, or a relative one such as a path; no whitespace allowed.
pub type CloudmapUrlString = String;
/// The 409 body of ``POST /cloudmap``.
///
/// A repository that moved past ``latest_commit`` answers with ``code`` and
/// ``message`` only. A record that failed its optimistic-concurrency check
/// (rust handler only) adds the rest.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ConflictBody {
    /// The first failing record's current ``commit_id``.
    pub actual: Option<String>,
    /// The records written: none in atomic mode, which rolls the batch back; in non-atomic mode, every record that passed.
    pub applied: Option<Vec<PatchResponseAppliedRecord>>,
    /// Error code (e.g. BAD_REQUEST, UNAUTHORIZED, INTERNAL_ERROR)
    pub code: String,
    /// The commit of ``applied``, for a request with ``commit: true`` that applied any; else null.
    pub commit: Option<String>,
    /// Full exception traceback, included when an unexpected error occurs
    pub details: Option<String>,
    /// ``conflict`` for a record that failed its check.
    pub error: Option<String>,
    /// The records not written: in atomic mode the one that rolled the batch back; in non-atomic mode every record skipped.
    pub failed: Option<Vec<FailedRecord>>,
    /// Per-field validation errors, keyed by request location (``json``, ``query``, ...) then by field name. Only set when the request failed validation.
    pub fields:
        Option<std::collections::HashMap<String, std::collections::HashMap<String, Vec<String>>>>,
    /// The first failing record's key.
    pub key: Option<String>,
    /// Human-readable error message
    pub message: String,
    /// The first failing record's section.
    pub section: Option<String>,
}
/// GraphQL-style JSON database returned by /export and /types.
///
/// Each top-level key maps to a dict of named GraphQL objects of that type,
/// reflecting the GraphQL schema defined in unfurl/graphql.py.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ExportResponse {
    /// Map of blueprint name → ApplicationBlueprint object
    #[serde(rename = "ApplicationBlueprint")]
    pub application_blueprint:
        Option<std::collections::HashMap<String, ExportResponseApplicationBlueprint>>,
    /// Map of deployment name → Deployment object (deployment format only)
    #[serde(rename = "Deployment")]
    pub deployment: Option<std::collections::HashMap<String, ExportResponseDeployment>>,
    /// DeploymentEnvironment object (deployment and environments formats)
    #[serde(rename = "DeploymentEnvironment")]
    pub deployment_environment: Option<ExportResponseDeploymentEnvironment>,
    /// Map of path → DeploymentPath object (registered ensemble paths)
    #[serde(rename = "DeploymentPath")]
    pub deployment_path: Option<std::collections::HashMap<String, ExportResponseDeploymentPath>>,
    /// Map of blueprint name → DeploymentTemplate object
    #[serde(rename = "DeploymentTemplate")]
    pub deployment_template:
        Option<std::collections::HashMap<String, ExportResponseDeploymentTemplate>>,
    /// Map of template name → ResourceTemplate object (TOSCA node template)
    #[serde(rename = "ResourceTemplate")]
    pub resource_template:
        Option<std::collections::HashMap<String, ExportResponseResourceTemplate>>,
    /// Map of type name → ResourceType object (TOSCA node type)
    #[serde(rename = "ResourceType")]
    pub resource_type: Option<std::collections::HashMap<String, ExportResponseResourceType>>,
    /// Branch, or version tag, the export was made from
    pub branch: Option<String>,
    /// The repository's default branch, present only when the request determined it: absent for a local project, for a tag list served by the package proxy, and for a remote that advertises no symbolic HEAD.
    pub default_branch: Option<String>,
    /// Embedded deployment exports (present when include_all_deployments=true)
    pub deployments: Option<ExportResponseDeployments>,
    /// Latest commit hash observed by the export; clients can use this for cache validation
    pub latest_commit: Option<String>,
    /// Monotonic version assigned to this uncommitted write operation.
    pub queueid: Option<i64>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct ExportResponseApplicationBlueprint {
    #[serde(rename = "__typename")]
    #[validate(length(min = 1u64))]
    pub typename: String,
    #[serde(rename = "blueprintPath")]
    pub blueprint_path: Option<String>,
    #[serde(rename = "deploymentTemplates")]
    pub deployment_templates: Option<Vec<String>>,
    pub description: Option<String>,
    pub image: Option<String>,
    #[serde(rename = "livePreview")]
    pub live_preview: Option<String>,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    #[validate(length(min = 1u64))]
    pub name: String,
    pub primary: Option<String>,
    #[serde(rename = "primaryDeploymentBlueprint")]
    pub primary_deployment_blueprint: Option<String>,
    #[serde(rename = "projectIcon")]
    pub project_icon: Option<String>,
    #[serde(rename = "projectPath")]
    pub project_path: Option<String>,
    #[serde(rename = "sourceCodeUrl")]
    pub source_code_url: Option<String>,
    pub title: Option<String>,
    pub visibility: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ExportResponseDeployment {
    #[serde(rename = "__typename")]
    pub typename: String,
    #[serde(rename = "deployTime")]
    pub deploy_time: Option<String>,
    #[serde(rename = "deploymentTemplate")]
    pub deployment_template: Option<String>,
    pub description: Option<String>,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    pub name: String,
    pub packages: Option<std::collections::HashMap<String, serde_json::Value>>,
    pub primary: Option<String>,
    pub resources: Option<Vec<String>>,
    pub status: Option<ExportResponseStatus>,
    pub summary: Option<String>,
    pub title: Option<String>,
    pub url: Option<String>,
    pub visibility: Option<String>,
    pub workflow: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ExportResponseDeploymentEnvironment {
    pub connections: Option<std::collections::HashMap<String, ExportResponseResourceTemplate>>,
    pub instances: std::collections::HashMap<String, ExportResponseResourceTemplate>,
    pub name: Option<String>,
    pub primary_provider: Option<ExportResponseResourceTemplate>,
    pub repositories: Option<std::collections::HashMap<String, serde_json::Value>>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct ExportResponseDeploymentPath {
    #[serde(rename = "__typename")]
    #[validate(length(min = 1u64))]
    pub typename: String,
    pub branch: Option<String>,
    pub description: Option<String>,
    #[validate(length(min = 1u64))]
    pub environment: String,
    pub incremental_deploy: bool,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    #[validate(length(min = 1u64))]
    pub name: String,
    pub pipelines: Vec<std::collections::HashMap<String, serde_json::Value>>,
    pub project_id: Option<String>,
    pub title: Option<String>,
    pub visibility: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct ExportResponseDeploymentTemplate {
    #[serde(rename = "ResourceTemplate")]
    pub resource_template:
        Option<std::collections::HashMap<String, ExportResponseResourceTemplate>>,
    #[serde(rename = "__typename")]
    #[validate(length(min = 1u64))]
    pub typename: String,
    pub blueprint: Option<String>,
    pub branch: Option<String>,
    pub cloud: Option<String>,
    #[serde(rename = "commitTime")]
    pub commit_time: Option<String>,
    pub description: Option<String>,
    #[serde(rename = "environmentVariableNames")]
    pub environment_variable_names: Option<Vec<String>>,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    #[validate(length(min = 1u64))]
    pub name: String,
    pub primary: Option<String>,
    #[serde(rename = "resourceTemplates")]
    pub resource_templates: Option<Vec<String>>,
    pub slug: Option<String>,
    pub source: Option<String>,
    pub title: Option<String>,
    pub visibility: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Embedded deployment exports (present when include_all_deployments=true)
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
#[serde(untagged)]
pub enum ExportResponseDeployments {
    #[default]
    Array(Vec<ArrayKind>),
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct ExportResponseImportDef {
    #[validate(length(min = 1u64))]
    pub file: String,
    pub incomplete: Option<bool>,
    pub prefix: Option<String>,
    pub repository: Option<String>,
    pub url: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ExportResponseRequirement {
    #[serde(rename = "__typename")]
    pub typename: String,
    pub constraint: Box<ExportResponseRequirementConstraint>,
    pub description: Option<String>,
    #[serde(rename = "match")]
    pub r#match: Option<String>,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    pub name: String,
    pub target: Option<String>,
    pub title: Option<String>,
    pub visibility: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct ExportResponseRequirementConstraint {
    #[serde(rename = "__typename")]
    #[validate(length(min = 1u64))]
    pub typename: String,
    #[validate(length(min = 1u64))]
    pub badge: String,
    pub description: Option<String>,
    #[validate(length(min = 1u64))]
    pub icon: String,
    #[serde(rename = "inputsSchema")]
    pub inputs_schema: std::collections::HashMap<String, serde_json::Value>,
    #[serde(rename = "match")]
    pub r#match: Option<String>,
    pub max: i64,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    pub min: i64,
    #[validate(length(min = 1u64))]
    pub name: String,
    pub node_filter: Option<std::collections::HashMap<String, serde_json::Value>>,
    #[serde(rename = "requirementsFilter")]
    #[validate(nested)]
    pub requirements_filter: Option<Vec<ExportResponseRequirementConstraint>>,
    #[serde(rename = "resourceType")]
    #[validate(length(min = 1u64))]
    pub resource_type: String,
    pub title: Option<String>,
    pub visibility: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ExportResponseResourceTemplate {
    #[serde(rename = "__typename")]
    pub typename: String,
    pub dependencies: Option<Vec<ExportResponseRequirement>>,
    pub description: Option<String>,
    pub directives: Option<Vec<String>>,
    pub imported: Option<String>,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    pub name: String,
    pub properties: Option<Vec<std::collections::HashMap<String, serde_json::Value>>>,
    pub title: Option<String>,
    #[serde(rename = "type")]
    pub r#type: Option<String>,
    pub visibility: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct ExportResponseResourceType {
    #[serde(rename = "__typename")]
    #[validate(length(min = 1u64))]
    pub typename: String,
    #[serde(rename = "_sourceinfo")]
    #[validate(nested)]
    pub sourceinfo: Option<ExportResponseImportDef>,
    pub badge: Option<String>,
    #[serde(rename = "computedPropertiesSchema")]
    pub computed_properties_schema: Option<std::collections::HashMap<String, serde_json::Value>>,
    pub description: Option<String>,
    pub details_url: Option<String>,
    pub directives: Option<Vec<String>>,
    pub extends: Vec<String>,
    pub icon: Option<String>,
    pub implementation_requirements: Option<Vec<String>>,
    pub implementations: Option<Vec<String>>,
    #[serde(rename = "inputsSchema")]
    pub inputs_schema: std::collections::HashMap<String, serde_json::Value>,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    #[validate(length(min = 1u64))]
    pub name: String,
    #[serde(rename = "outputsSchema")]
    pub outputs_schema: Option<std::collections::HashMap<String, serde_json::Value>>,
    #[validate(nested)]
    pub requirements: Vec<ExportResponseRequirementConstraint>,
    pub title: Option<String>,
    pub visibility: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum ExportResponseStatus {
    #[serde(rename = "0")]
    #[default]
    Value0,
    #[serde(rename = "1")]
    Value1,
    #[serde(rename = "2")]
    Value2,
    #[serde(rename = "3")]
    Value3,
    #[serde(rename = "4")]
    Value4,
    #[serde(rename = "5")]
    Value5,
}
impl core::fmt::Display for ExportResponseStatus {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Value0 => write!(f, "0"),
            Self::Value1 => write!(f, "1"),
            Self::Value2 => write!(f, "2"),
            Self::Value3 => write!(f, "3"),
            Self::Value4 => write!(f, "4"),
            Self::Value5 => write!(f, "5"),
        }
    }
}
impl core::str::FromStr for ExportResponseStatus {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "0" => Ok(Self::Value0),
            "1" => Ok(Self::Value1),
            "2" => Ok(Self::Value2),
            "3" => Ok(Self::Value3),
            "4" => Ok(Self::Value4),
            "5" => Ok(Self::Value5),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "0, 1, 2, 3, 4, 5"
            )),
        }
    }
}
/// Response body for ``GET /cloudmap/facets``.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct FacetsResult {
    /// One entry per distinct group value: array elements, object keys, or the scalar itself at the ``group_by`` path. Keys are strings; a non-string value appears as its canonical JSON text (minified, object keys sorted), so structured keys parse back to JSON. Empty when no selected record has the path.
    pub groups: std::collections::HashMap<String, FacetsResultFacetGroup>,
    /// Names the dimensions of a ``/cloudmap/facets`` result, echoing
    /// the request parameters that produced it in normalized form.
    pub meta: FacetsResultFacetsMeta,
    /// Distinct records matched by the selection parameters, whether or not they produced a group value. The denominator for the counts in ``groups``, which may overlap and need not sum to it.
    pub total: i64,
}
/// One group in a ``/cloudmap/facets`` response.
#[serde_with::skip_serializing_none]
#[derive(
    Debug, Clone, PartialEq, Serialize, Deserialize, validator::Validate, oas3_gen_support::Default,
)]
pub struct FacetsResultFacetGroup {
    /// Number of distinct selected records whose ``group_by`` path yielded this group's key. Independent of any facet columns.
    #[validate(range(min = 0i64))]
    pub count: i64,
    /// Omitted when the request had no ``facet`` parameters. Aligned by index with ``meta.facets``: the i-th map is the i-th column's breakdown for this group, mapping facet value to distinct-record count -- present for every requested column, even when empty. Composite-column keys are the canonical JSON array of the member values in path order. Counts need not sum to ``count``: a record carrying several values is counted under each, and a record with none contributes to ``count`` only.
    pub facets: Option<Vec<std::collections::HashMap<String, i64>>>,
    /// Present with ``sample``: the group's first records, shaped as ``/cloudmap``'s ``result``.
    #[validate(nested)]
    pub sample: Option<CloudMapDocument>,
    /// Present with ``sample`` and ``facet``. Aligned by index with ``facets``: the i-th map takes each of the i-th column's values to its first records, shaped as ``/cloudmap``'s ``result``.
    pub samples: Option<Vec<std::collections::HashMap<String, CloudMapDocument>>>,
}
/// Names the dimensions of a ``/cloudmap/facets`` result, echoing
/// the request parameters that produced it in normalized form.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
#[serde(default)]
pub struct FacetsResultFacetsMeta {
    /// One entry per facet column, in request order: the normalized member paths (or ``$kind``) of that column. A simple facet is a one-element entry; a comma-composed facet lists each member. Empty when the request did not facet.
    pub facets: Option<Vec<Vec<String>>>,
    /// Normalized JSON Pointer of the grouping path, or ``$kind`` -- what the keys of ``groups`` are values of.
    pub group_by: String,
    /// The request's ``missing``.
    #[default(Some(false))]
    pub missing: Option<bool>,
    /// True when subtype-closure rollup was actually applied: a ``type`` column was present and ``subtypes`` was not disabled. Group and facet buckets then overlap up the type hierarchy instead of partitioning the records.
    #[default(Some(false))]
    pub subtypes: Option<bool>,
}
/// One record that did not apply during a CloudMap batch write.
///
/// Returned in :attr:`ConflictBody.failed`.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct FailedRecord {
    /// The row's current ``commit_id`` at the time of the conflict.
    pub actual: Option<String>,
    /// Short error label, e.g. ``conflict`` or ``not_found``.
    pub error: Option<String>,
    /// Record key within the section.
    pub key: String,
    /// CloudMap section, e.g. ``artifacts``.
    pub section: String,
}
/// Count the selected records grouped by the value at ``group_by``, with an optional per-group breakdown for each ``facet`` column. Record selection (``kind`` / ``type`` / ``filter``) works exactly as on ``GET /cloudmap``; the response carries counts only, no records. Copies of a record (the same ``path`` and ``key`` in several files, or in several of the worktrees the request reads) count as one record. ``$kind`` in place of a path stands for the section a record is in, so ``group_by=$kind&facet=type`` counts each section's types in one request.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetCloudmapFacetsRequest {
    #[validate(nested)]
    pub query: GetCloudmapFacetsRequestQuery,
}
impl GetCloudmapFacetsRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct GetCloudmapFacetsRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Commit hash used to validate the cache entry
    pub latest_commit: Option<String>,
    /// Git branch name
    pub branch: Option<String>,
    /// Path of the cloudmap file inside the repo. Without it, the Python server reads the project's cloudmap file, ``cloudmap.yaml`` by default, and the Rust server every cloudmap file in the worktree.
    pub cloudmap_path: Option<String>,
    /// Top-level CloudMap section to select records from; if omitted every section is considered.
    pub kind: Option<String>,
    /// Fully-qualified type name; select only records whose ``type`` declares this type or a type that (transitively) ``extends`` it, per the ``types`` section of the CloudMap. Repeatable: unlike ``filter``, a record declaring any one of the types, or a subtype of one, is selected.
    #[serde(rename = "type")]
    pub r#type: Option<Vec<String>>,
    /// Filter on the contents of each record: a JSON Pointer path (RFC 6901) with an optional operator and value. Repeatable: (they AND together),
    ///
    /// ```text
    /// /metadata/topics=library                       equals, or array-contains
    /// /metadata/topics=["documentation","library"]   exact array match
    /// /metadata/topics!=library                      the opposite of =
    /// /metadata/homepage_url^=https://unfurl.cloud/  prefix (strings only)
    /// /metadata/discovery                            the path exists
    /// !/metadata/discovery                           the path doesn't exist
    /// /type<:tosca.nodes.Compute                     the type or a subtype
    /// /dependencies/implementation_requirements:>X   the type or a supertype
    /// $key^=git://example.com/                       the record's key
    /// /upstream_refs/*/branches/*/status=ahead       any member or element
    /// /upstream_refs/git:~1~1unfurl.cloud~1*         members whose key starts so
    /// ```
    ///
    /// ``=`` matches when the value at the path equals the value or is an array containing it; an array literal is an exact match instead -- same elements, same order -- and an object literal is rejected. ``!=`` matches exactly the records ``=`` doesn't, those without the path included. ``^=`` needs a string at the path, or a string element of an array there, that starts with the value; a number never matches a prefix. A path with no operator at all matches when the path resolves, counting a ``null`` or an empty array or object as present. A ``!`` before a term negates it: ``!/private=true`` is ``/private!=true``, and ``!/metadata/discovery`` matches when the path doesn't resolve.
    ///
    /// ``<:`` and ``:>`` test values that are type names, against the ``extends`` lists of the ``types`` section: ``<:`` matches when a value at the path is the type or one of its subtypes, ``:>`` when it's the type or one of its supertypes. The value is a type name, or a JSON array of them meaning any (``:>["A","B"]``). The values at the path are a string itself, an array's elements and an object's keys; anything else never matches. A type without a record is only itself.
    ///
    /// The path ``$key`` is the record's key, not a value in it: ``=``, ``!=`` and ``^=`` compare its value, always read as text, with the record's key and the keys of its versions. A record matches when any of them does, and ``!=`` or a ``!`` matches when none does. ``$key`` takes no other operator; ``/$key`` is a member named ``$key``.
    ///
    /// A path segment ``*`` steps into every member of an object and every element of an array, and a segment ``<prefix>*`` into every member of an object whose key starts with the prefix, after ``~1`` and ``~0`` are unescaped. The term matches when it matches at any value the path reaches; a ``!`` or ``!=`` matches when it matches at none. A ``*`` anywhere else in a segment is an error, as is a path with a ``*`` and an array value, ``<:`` or ``:>``. In a quoted path, ``*`` is part of a key: ``"/tags/*"=x``.
    ///
    /// A bare path runs to the first ``=``, ``<:`` or ``:>``. A path or a value in double quotes is a JSON string, with JSON's escapes, so it can hold ``=``, ``,``, ``!``, ``^`` and ``:``: ``"/metadata/a=b"=x``. No path segment but a ``<prefix>*`` can hold a ``"`` or a ``\``. Values are read as JSON: ``true``, ``false``, ``null`` and numbers keep their type, a value starting with ``[`` is an array (``["a","b"]``, not ``[a,b]``), a quoted value is always a string (``="42"``), and anything else is a string. Combines with the other selection parameters: a record has to match all of them.
    pub filter: Option<Vec<String>>,
    /// Comma-separated ``filter`` terms, of which a record has to match at least one: ``/metadata/topics=db,!/metadata/topics``. Repeatable: every ``any`` has to match, and they combine with the other selection parameters. A comma ends a term except inside a quoted path or value or an array literal, so quote a value that holds one: ``/metadata/title="a, b"``.
    pub any: Option<Vec<String>>,
    /// Select only records that contain this text, ignoring the case of ASCII letters, in their key, a string value, or an object key with a character outside ``[A-Za-z0-9_]`` (a URL or a qualified type name, not a field name) other than their own ``type``'s. Numbers and booleans aren't searched, and a match lies within one key or value. The text needs 3 letters or digits in a row, no line break, and at most 256 characters; otherwise the request is a 400. Combines with the other selection parameters.
    pub text: Option<String>,
    /// A JSON Pointer path (RFC 6901) that has to exist in the record, like a ``filter`` with no operator but read whole, so a key may contain ``=``: ``/metadata/discovery/sources/pkg:oci~1x?a=b``. A ``*`` segment and a ``<prefix>*`` segment are wildcards, as in a ``filter``; use a ``filter`` with a quoted path for a key with a ``*``. Repeatable; combines with the other selection parameters.
    pub exists: Option<Vec<String>>,
    /// JSON Pointer path (RFC 6901) to group the selected records by; a path without a leading ``/`` gets one prepended. The value found at the path becomes the group: each element of an array, each key of an object, or the scalar itself. A record without the path lands in no group (but still counts toward ``total``). The special path ``$kind`` groups by the section each record is in, spelled as ``kind`` spells it (``artifacts``, ``types``, ...).
    #[validate(length(min = 1u64))]
    pub group_by: String,
    /// Repeatable: each occurrence adds one facet column, a value-to-count breakdown within every group. A comma-separated list of paths in a single occurrence composes one column keyed by the tuple of values, counting their per-record combinations -- pairing is per record, not per array element, so to correlate fields of the same array element, facet on their parent (the whole element becomes the value) rather than on the fields separately. A record missing any of a column's paths is absent from that column. A path can be ``$kind``, as in ``group_by``.
    pub facet: Option<Vec<String>>,
    /// When true (the default), a column whose path is exactly ``type`` also counts each record under every ancestor of its declared types, per the ``types`` section's ``extends`` graph -- so a base type's bucket includes its subtypes' records, mirroring what the ``type`` selection parameter would match. Buckets then overlap and do not sum to the record count. Pass false to count exact declared names only. Has no effect on other paths.
    #[default(Some(true))]
    pub subtypes: Option<bool>,
    /// Also return, beside each count, the first this many records behind it, in ``/cloudmap``'s paging order: a group's under its ``sample``, a facet value's under ``samples``. Each is shaped as ``/cloudmap``'s ``result`` is and reduced by ``select``. A record under several values is in each one's sample.
    pub sample: Option<i64>,
    /// As ``/cloudmap``'s ``select``: comma-separated JSON Pointer paths, or ``$key``, that each sampled record is reduced to. Ignored without ``sample``.
    pub select: Option<String>,
    /// Count a record with no value at ``group_by`` or at a facet path -- the path doesn't resolve, or holds an empty array or object -- under the key ``$missing`` instead of leaving it out. A ``null`` is a value. In a composite column, a member without a value is ``"$missing"`` at its position.
    #[default(Some(false))]
    pub missing: Option<bool>,
}
/// Response types for GetCloudmapFacetsResponse
#[derive(Debug, Clone)]
pub enum GetCloudmapFacetsResponse {
    ///200: Group and facet counts for the selected records
    Ok(FacetsResult),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for GetCloudmapFacetsResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Return the CloudMap dependency graph as JSON, optionally filtered to a single URL.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetCloudmapGraphRequest {
    pub query: GetCloudmapGraphRequestQuery,
}
impl GetCloudmapGraphRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct GetCloudmapGraphRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Commit hash used to validate the cache entry
    pub latest_commit: Option<String>,
    /// Git branch name
    pub branch: Option<String>,
    /// Path of the cloudmap file inside the repo. Without it, the Python server reads the project's cloudmap file, ``cloudmap.yaml`` by default, and the Rust server every cloudmap file in the worktree.
    pub cloudmap_path: Option<String>,
    /// Optional artifact or instantiation URL to filter the graph to
    pub url: Option<String>,
    /// With ``url``, keep only the records within this many hops of the roots; without it the walk has no depth bound. The Python server ignores it and returns the whole walk.
    pub depth: Option<i64>,
    /// With ``url``, the most records past the roots, 1000 by default. A walk it cuts short sets ``truncated``. The Python server ignores it and returns the whole walk.
    pub limit: Option<i64>,
}
/// Response types for GetCloudmapGraphResponse
#[derive(Debug, Clone)]
pub enum GetCloudmapGraphResponse {
    ///200: CloudMap dependency graph as JSON
    Ok(CloudMapResponse),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for GetCloudmapGraphResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Return the CloudMap document under ``result`` — the raw CloudMap, or the subset selected by ``kind`` / ``key`` / ``type`` / ``filter``.
///
/// Two further keys appear only when the request asked for what they carry, so a client can tell 'you didn't ask' from 'there is none': ``followed`` holds the records reached by walking the graph, and is present only when ``follow`` > 0 with a ``key``; ``next_page_token`` is the cursor for the next page, and is present only on a ``limit`` request that has one.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetCloudmapRequest {
    pub query: GetCloudmapRequestQuery,
}
impl GetCloudmapRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct GetCloudmapRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Commit hash used to validate the cache entry
    pub latest_commit: Option<String>,
    /// Git branch name
    pub branch: Option<String>,
    /// Path of the cloudmap file inside the repo. Without it, the Python server reads the project's cloudmap file, ``cloudmap.yaml`` by default, and the Rust server every cloudmap file in the worktree.
    pub cloudmap_path: Option<String>,
    /// Top-level CloudMap section to select records from; if omitted every section is considered.
    pub kind: Option<String>,
    /// Fully-qualified type name; select only records whose ``type`` declares this type or a type that (transitively) ``extends`` it, per the ``types`` section of the CloudMap. Repeatable: unlike ``filter``, a record declaring any one of the types, or a subtype of one, is selected.
    #[serde(rename = "type")]
    pub r#type: Option<Vec<String>>,
    /// Filter on the contents of each record: a JSON Pointer path (RFC 6901) with an optional operator and value. Repeatable: (they AND together),
    ///
    /// ```text
    /// /metadata/topics=library                       equals, or array-contains
    /// /metadata/topics=["documentation","library"]   exact array match
    /// /metadata/topics!=library                      the opposite of =
    /// /metadata/homepage_url^=https://unfurl.cloud/  prefix (strings only)
    /// /metadata/discovery                            the path exists
    /// !/metadata/discovery                           the path doesn't exist
    /// /type<:tosca.nodes.Compute                     the type or a subtype
    /// /dependencies/implementation_requirements:>X   the type or a supertype
    /// $key^=git://example.com/                       the record's key
    /// /upstream_refs/*/branches/*/status=ahead       any member or element
    /// /upstream_refs/git:~1~1unfurl.cloud~1*         members whose key starts so
    /// ```
    ///
    /// ``=`` matches when the value at the path equals the value or is an array containing it; an array literal is an exact match instead -- same elements, same order -- and an object literal is rejected. ``!=`` matches exactly the records ``=`` doesn't, those without the path included. ``^=`` needs a string at the path, or a string element of an array there, that starts with the value; a number never matches a prefix. A path with no operator at all matches when the path resolves, counting a ``null`` or an empty array or object as present. A ``!`` before a term negates it: ``!/private=true`` is ``/private!=true``, and ``!/metadata/discovery`` matches when the path doesn't resolve.
    ///
    /// ``<:`` and ``:>`` test values that are type names, against the ``extends`` lists of the ``types`` section: ``<:`` matches when a value at the path is the type or one of its subtypes, ``:>`` when it's the type or one of its supertypes. The value is a type name, or a JSON array of them meaning any (``:>["A","B"]``). The values at the path are a string itself, an array's elements and an object's keys; anything else never matches. A type without a record is only itself.
    ///
    /// The path ``$key`` is the record's key, not a value in it: ``=``, ``!=`` and ``^=`` compare its value, always read as text, with the record's key and the keys of its versions. A record matches when any of them does, and ``!=`` or a ``!`` matches when none does. ``$key`` takes no other operator; ``/$key`` is a member named ``$key``.
    ///
    /// A path segment ``*`` steps into every member of an object and every element of an array, and a segment ``<prefix>*`` into every member of an object whose key starts with the prefix, after ``~1`` and ``~0`` are unescaped. The term matches when it matches at any value the path reaches; a ``!`` or ``!=`` matches when it matches at none. A ``*`` anywhere else in a segment is an error, as is a path with a ``*`` and an array value, ``<:`` or ``:>``. In a quoted path, ``*`` is part of a key: ``"/tags/*"=x``.
    ///
    /// A bare path runs to the first ``=``, ``<:`` or ``:>``. A path or a value in double quotes is a JSON string, with JSON's escapes, so it can hold ``=``, ``,``, ``!``, ``^`` and ``:``: ``"/metadata/a=b"=x``. No path segment but a ``<prefix>*`` can hold a ``"`` or a ``\``. Values are read as JSON: ``true``, ``false``, ``null`` and numbers keep their type, a value starting with ``[`` is an array (``["a","b"]``, not ``[a,b]``), a quoted value is always a string (``="42"``), and anything else is a string. Combines with the other selection parameters: a record has to match all of them.
    pub filter: Option<Vec<String>>,
    /// Comma-separated ``filter`` terms, of which a record has to match at least one: ``/metadata/topics=db,!/metadata/topics``. Repeatable: every ``any`` has to match, and they combine with the other selection parameters. A comma ends a term except inside a quoted path or value or an array literal, so quote a value that holds one: ``/metadata/title="a, b"``.
    pub any: Option<Vec<String>>,
    /// Select only records that contain this text, ignoring the case of ASCII letters, in their key, a string value, or an object key with a character outside ``[A-Za-z0-9_]`` (a URL or a qualified type name, not a field name) other than their own ``type``'s. Numbers and booleans aren't searched, and a match lies within one key or value. The text needs 3 letters or digits in a row, no line break, and at most 256 characters; otherwise the request is a 400. Combines with the other selection parameters.
    pub text: Option<String>,
    /// A JSON Pointer path (RFC 6901) that has to exist in the record, like a ``filter`` with no operator but read whole, so a key may contain ``=``: ``/metadata/discovery/sources/pkg:oci~1x?a=b``. A ``*`` segment and a ``<prefix>*`` segment are wildcards, as in a ``filter``; use a ``filter`` with a quoted path for a key with a ``*``. Repeatable; combines with the other selection parameters.
    pub exists: Option<Vec<String>>,
    /// Record key (URL). The records at it or with a version at it: with ``kind``, in that section, or a 404; without, in every section.
    pub key: Option<String>,
    /// If > 0, walk the CloudMap graph outward from every record the query selected and return what it reaches under ``followed``. Records already in the result are never repeated under ``followed``, and the value caps how many are returned. Follow doesn't know about paging; a record reachable from two pages appears on both unless ``exclude`` rules it out.
    #[default(Some(0i64))]
    pub follow: Option<i64>,
    /// With ``follow``, the paths the walk takes from the records the query selected, comma-separated like ``select``. A path names a relationship per hop, separated by ``/`` (e.g. ``source/repository``), and ends at its last hop; a bare relationship is one hop. A relationship is a record field that names other records in the CloudMap schema, such as ``source`` or ``dependencies``, or the synthesized key ``repository`` to follow an artifact's own repository. A type named under one without a url is looked up in ``types``. The walk returns every record a path reaches except those the query selected, those in ``exclude`` and those ``since_version`` leaves out, which it still walks through. Any other name, more than 4 hops in a path or more than 8 paths is a 400. Without it, ``follow`` takes every relationship as far as its limit allows.
    pub rels: Option<String>,
    /// Also return the working tree's side of any record the query selected that the database and the file disagree about, under ``conflicts``. Off by default, so an ordinary read sees one version of each record -- the database's, which is what a write acts on. Turn it on to see what a write carrying ``unfurl.server.resolve: true`` would discard. Copies of a record held in two files or branches are under ``conflicts`` whatever this says. Requires the rust git-sync backend.
    #[default(Some(false))]
    pub conflicts: Option<bool>,
    /// When set, return only records whose ``unfurl.server.version`` is greater than this value, including records deleted since then -- those come back carrying ``unfurl.server.deleted: true`` so a client catching up can drop them, which it could not otherwise learn (a deleted record simply stops being returned). Pass the ``version`` of the previous response. A value from before the branch's history was rewritten (a reset, rebase or force-push) answers 409 with the code ``RESET``: records may have left without tombstones, so drop what you hold, read again without ``since_version`` and resume from that response's ``version``. Requires the rust git-sync backend; ignored by the Python YAML fallback, which reports neither versions nor deletions.
    pub since_version: Option<i64>,
    /// Comma-separated list of record primary-key ids (``unfurl.server.id`` values) to exclude from the response. Used by clients with a warm cache to avoid re-receiving records they already hold during a ``follow`` walk. Requires the rust git-sync backend; ignored by the Python YAML fallback.
    pub exclude: Option<String>,
    /// Comma-separated list of JSON Pointer paths (RFC 6901, e.g. ``/type,/metadata/title``); when set, each record in the response (both elements of the pair) is reduced to only the selected properties, keeping their nested structure. Paths without a leading ``/`` get one prepended. The special entry ``$key`` adds the record's key to the reduced record under ``"$key"``. Paths that don't resolve are omitted.
    pub select: Option<String>,
    /// Return about this many records, delivered under ``result`` with a ``next_page_token`` key alongside when more remain. Pass it back as ``page_token`` to get the next one. ``next_page_token`` is absent on the last page, its presence says whether a walk is finished. Records are ordered by section then key, so a walk is stable across writes. A page never splits one ``(section, key)``: where several records share one, the page can exceed ``limit`` to take them all. Cannot be combined with ``key`` (which selects one key's records); ``follow`` and ``exclude`` have no effect on a paged request, whose ``follow`` half is always empty. Combines with ``kind``, ``type``, ``filter`` and ``select``, which all apply before the page is cut.
    pub limit: Option<i64>,
    /// Opaque cursor from a previous paged response's ``next_page_token``: resume after the record it names. Only meaningful together with ``limit``. A token stays valid when the record it names is deleted.
    pub page_token: Option<String>,
}
/// Response types for GetCloudmapResponse
#[derive(Debug, Clone)]
pub enum GetCloudmapResponse {
    ///200: The filtered CloudMap document, plus follow/paging keys when requested
    Ok(CloudMapResult),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for GetCloudmapResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// One ``data:`` frame per watched write as it settles, ending with ``{"status": "done"}``. The client must close the stream on that frame: `EventSource` reopens one that merely ends.
///
/// The body is a stream of ``QueuedWriteEvent``, which OpenAPI 3.1 cannot express -- the schema below describes one frame, not the body.
///
/// Served by the rust proxy when a write queue is configured. This backend has no queue, so nothing is ever pending and it sends ``done`` at once.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetEventsRequest {
    pub query: GetEventsRequestQuery,
}
impl GetEventsRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct GetEventsRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// One ``{branch}:{latest_commit}:{queueid}`` per queued write to report on, repeated rather than comma-joined because a branch name may contain a comma. Up to 32, each naming a distinct ``(branch, commit)``.
    pub watch: Option<Vec<String>>,
}
/// Response types for GetEventsResponse
#[derive(Debug)]
pub enum GetEventsResponse {
    ///200: Stream of data frames, one per watched write as it settles, ending with a terminal frame whose status is done. Declared without a schema deliberately: OpenAPI 3.1 has no way to say a stream of these, since a response schema describes the whole body, and oas3-gen generates an EventStream wrapper for a typed text/event-stream that does not compile. The frame shape is QueuedWriteEvent in schemas.py. OpenAPI 3.2 added event streaming and would let this be declared properly.
    Ok,
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for GetEventsResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok => http::StatusCode::OK.into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Export an ensemble or service template in a JSON format suitable for the frontend. Supports 'deployment', 'blueprint', and 'environments' formats.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetExportRequest {
    pub query: GetExportRequestQuery,
}
impl GetExportRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct GetExportRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Commit hash used to validate the cache entry
    pub latest_commit: Option<String>,
    /// Git branch name
    pub branch: Option<String>,
    /// The project's branch, when the ensemble is on its own branch. ``branch`` and ``latest_commit`` are then the ensemble's.
    pub project_branch: Option<String>,
    /// Setting this enables asynchronous writes
    pub queueid: Option<i64>,
    /// Pretty-print the JSON response
    #[default(Some(false))]
    pub pretty: Option<bool>,
    /// Git username (alternative to X-Git-Credentials header)
    pub username: Option<String>,
    /// Repository visibility
    pub visibility: Option<String>,
    /// Export format
    #[default(Some(Default::default()))]
    pub format: Option<GetExportRequestQueryFormat>,
    /// Path to the deployment within the project
    pub deployment_path: Option<String>,
    /// Environment name (used with 'environments' format)
    pub environment: Option<String>,
    /// Include all deployment exports embedded in the response
    #[default(Some(String::new()))]
    pub include_all_deployments: Option<String>,
    /// Return any cache hit without checking if it's out of date.
    pub stale: Option<String>,
}
/// Export format
#[derive(Debug, Clone, PartialEq, Eq, Hash, Deserialize, Serialize, oas3_gen_support::Default)]
pub enum GetExportRequestQueryFormat {
    #[serde(rename = "deployment")]
    #[default]
    Deployment,
    #[serde(rename = "blueprint")]
    Blueprint,
    #[serde(rename = "environments")]
    Environments,
}
impl core::fmt::Display for GetExportRequestQueryFormat {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Deployment => write!(f, "deployment"),
            Self::Blueprint => write!(f, "blueprint"),
            Self::Environments => write!(f, "environments"),
        }
    }
}
impl core::str::FromStr for GetExportRequestQueryFormat {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "deployment" => Ok(Self::Deployment),
            "blueprint" => Ok(Self::Blueprint),
            "environments" => Ok(Self::Environments),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "deployment, blueprint, environments"
            )),
        }
    }
}
/// Health check
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetHealthRequest {}
impl GetHealthRequest {}
/// Response types for GetHealthResponse
#[derive(Debug, Clone)]
pub enum GetHealthResponse {
    ///200: Successful response
    Ok,
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for GetHealthResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok => http::StatusCode::OK.into_response(),
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Report each base commit with writes queued against it, so a client can tell whether the queueid it holds is still current without paying for an export.
///
/// Served by the rust proxy when a write queue is configured. This backend has no queue, so it answers with no commits -- which is the truthful answer here, not a stub: without a queue no write is ever pending.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetQueueStateRequest {
    #[validate(nested)]
    pub query: GetQueueStateRequestQuery,
}
impl GetQueueStateRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct GetQueueStateRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Branch whose write queue is reported.
    #[validate(length(min = 1u64))]
    pub branch: String,
}
/// Response types for GetQueueStateResponse
#[derive(Debug, Clone)]
pub enum GetQueueStateResponse {
    ///200: Queued writes by base commit
    Ok(QueueStateResult),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for GetQueueStateResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Export all available TOSCA resource types, optionally augmented from a CloudMap project.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetTypesRequest {
    pub query: GetTypesRequestQuery,
}
impl GetTypesRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct GetTypesRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Commit hash used to validate the cache entry
    pub latest_commit: Option<String>,
    /// Git branch name
    pub branch: Option<String>,
    /// The project's branch, when the ensemble is on its own branch. ``branch`` and ``latest_commit`` are then the ensemble's.
    pub project_branch: Option<String>,
    /// Setting this enables asynchronous writes
    pub queueid: Option<i64>,
    /// Pretty-print the JSON response
    #[default(Some(false))]
    pub pretty: Option<bool>,
    /// Git username (alternative to X-Git-Credentials header)
    pub username: Option<String>,
    /// Repository visibility
    pub visibility: Option<String>,
    /// Filename used as template context
    #[default(Some(String::new()))]
    pub file: Option<String>,
    /// CloudMap project ID to merge types from, e.g. 'onecommons/cloudmap'
    pub cloudmap: Option<String>,
}
/// Response types for GetTypesResponse
#[derive(Debug, Clone)]
pub enum GetTypesResponse {
    ///200: GraphQL-style JSON database of TOSCA types
    Ok(ExportResponse),
    ///304: Not Modified (ETag matched)
    NotModified,
    ///401: Unauthorized
    Unauthorized(HTTPError),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///500: Internal error
    InternalServerError(HTTPError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for GetTypesResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::NotModified => http::StatusCode::NOT_MODIFIED.into_response(),
            Self::Unauthorized(data) => {
                (http::StatusCode::UNAUTHORIZED, axum::Json(data)).into_response()
            }
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::InternalServerError(data) => {
                (http::StatusCode::INTERNAL_SERVER_ERROR, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Server version
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct GetVersionRequest {}
impl GetVersionRequest {}
/// Error response returned by all endpoints on failure.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct HTTPError {
    /// Error code (e.g. BAD_REQUEST, UNAUTHORIZED, INTERNAL_ERROR)
    pub code: String,
    /// Full exception traceback, included when an unexpected error occurs
    pub details: Option<String>,
    /// Per-field validation errors, keyed by request location (``json``, ``query``, ...) then by field name. Only set when the request failed validation.
    pub fields:
        Option<std::collections::HashMap<String, std::collections::HashMap<String, Vec<String>>>>,
    /// Human-readable error message
    pub message: String,
}
/// JSON body for /create_ensemble, /update_ensemble, and /create_provider.
///
/// Extends PatchEnvironmentBody with ensemble-specific fields.
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct PatchEnsembleBody {
    /// Remote blueprint URL to clone when creating an ensemble
    pub blueprint_url: Option<String>,
    /// Branch to write to. Required: a write is rejected rather than applied to ``main``, which needn't be the branch the client read.
    #[validate(length(min = 1u64))]
    pub branch: String,
    /// URL for cloud variables used for vault secret encryption
    pub cloud_vars_url: Option<String>,
    /// Git commit message
    pub commit_msg: Option<String>,
    /// Name of the deployment blueprint to use when creating an ensemble
    pub deployment_blueprint: Option<String>,
    /// Path for the deployment within the project
    pub deployment_path: Option<String>,
    /// /create_ensemble only: create the ensemble on its own branch, named after ``deployment_path``. ``branch`` and ``latest_commit`` are the project's.
    pub ensemble_branch: Option<bool>,
    /// Deployment environment name
    pub environment: Option<String>,
    /// Latest known commit hash for optimistic concurrency checks
    pub latest_commit: Option<String>,
    /// /delete_ensemble only: don't keep the history of an ensemble that is on its own branch in a ``deleted/<branch>`` tag.
    pub no_tag: Option<bool>,
    /// List of patch operations describing the changes to apply
    pub patch: Vec<std::collections::HashMap<String, serde_json::Value>>,
    /// Git personal access token or password
    pub private_token: Option<String>,
    /// /update_ensemble only: the project's branch, when the ensemble is on its own branch. ``branch`` and ``latest_commit`` are then the ensemble's.
    pub project_branch: Option<String>,
    /// Setting this enables asynchronous writes
    pub queueid: Option<i64>,
    /// Git username for pushing the commit
    pub username: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// JSON body for /delete_deployment, /delete_ensemble, /update_environment, and /delete_environment.
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct PatchEnvironmentBody {
    /// Branch to write to. Required: a write is rejected rather than applied to ``main``, which needn't be the branch the client read.
    #[validate(length(min = 1u64))]
    pub branch: String,
    /// Git commit message
    pub commit_msg: Option<String>,
    /// Latest known commit hash for optimistic concurrency checks
    pub latest_commit: Option<String>,
    /// /delete_ensemble only: don't keep the history of an ensemble that is on its own branch in a ``deleted/<branch>`` tag.
    pub no_tag: Option<bool>,
    /// List of patch operations describing the changes to apply
    pub patch: Vec<std::collections::HashMap<String, serde_json::Value>>,
    /// Git personal access token or password
    pub private_token: Option<String>,
    /// Setting this enables asynchronous writes
    pub queueid: Option<i64>,
    /// Git username for pushing the commit
    pub username: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Response from write endpoints.
///
/// Either ``commit`` (a git commit hash) or ``queueid`` (a monotonic
/// version counter) used as a optimistic-concurrency
/// token the client should echo back on its next write.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct PatchResponse {
    /// Per-record results for batch CloudMap writes. Empty for single-record endpoints. In non-atomic mode, contains the records that committed even though the batch reported a conflict.
    pub applied: Option<Vec<PatchResponseAppliedRecord>>,
    /// The repository's commit hash after the request was handled: the new commit when one was made, otherwise the unchanged HEAD (which the client can echo back as ``latest_commit``). Null only when the repository has no commits at all.
    pub commit: Option<String>,
    /// Records this request wrote that the working tree disagrees with, grouped by the commit carrying the working tree's version. The writes were staged but will not reach the file until the conflict is settled -- re-send the record with ``unfurl.server.resolve: true`` to settle it in favour of the write. Absent when the request contested nothing.
    pub conflicts: Option<Vec<CloudMapResultConflict>>,
    /// /delete_ensemble only: each deleted deployment's folder.
    pub deleted_ensembles: Option<Vec<PatchResponseDeletedEnsembleRecord>>,
    /// Monotonic version assigned to this uncommitted write operation.
    pub queueid: Option<i64>,
}
/// One record successfully applied during a CloudMap batch write.
///
/// Returned in :attr:`PatchResponse.applied`.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct PatchResponseAppliedRecord {
    /// The branch whose draft the write landed in, where not the one written to: an overlay branch owning the record's file.
    pub branch: Option<String>,
    /// Record key within the section.
    pub key: String,
    /// CloudMap section, e.g. ``artifacts``.
    pub section: String,
    /// ``unfurl.server.version`` stamped on the row by this write.
    pub version: i64,
}
/// What /delete_ensemble did with one deleted deployment's folder.
///
/// Returned in :attr:`PatchResponse.deleted_ensembles`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct PatchResponseDeletedEnsembleRecord {
    /// The deleted ``DeploymentPath``'s name.
    pub deployment_path: String,
    /// How many tracked files it removed from its folder; staged but not committed when the repository had uncommitted changes.
    pub files_deleted: i64,
    /// Why its files were kept, or empty when they were deleted.
    pub kept_reason: String,
}
/// JSON body for /populate_cache.
///
/// A push touches whatever files it touches, and all of them share the commit,
/// branch and visibility that decide what their cache entries are -- so they
/// travel together and a push is one request.
///
/// Optional, because the per-file `path` and `removed` query parameters remain
/// accepted: that is what a caller predating the batch sends.
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct PopulateCacheBody {
    /// The files whose cache entries to populate or delete
    #[validate(nested)]
    pub files: Option<Vec<PopulateCacheFile>>,
}
/// One file in a /populate_cache batch.
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
#[serde(default)]
pub struct PopulateCacheFile {
    /// File path relative to the project root
    #[validate(length(min = 1u64))]
    pub path: String,
    /// Delete this path's cache entry instead of populating it
    #[default(Some(false))]
    pub removed: Option<bool>,
}
/// Used by the Rust proxy to forward a batch of write requests that share the same branch and latest_commit.  Each request in the ``requests`` list is applied in order; a single push is performed at the end.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostBatchPatchRequest {
    pub query: PostBatchPatchRequestQuery,
    #[validate(nested)]
    pub body: Option<BatchPatchBody>,
}
impl PostBatchPatchRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostBatchPatchRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Response types for PostBatchPatchResponse
#[derive(Debug, Clone)]
pub enum PostBatchPatchResponse {
    ///200: Successful response
    Ok(PatchResponse),
    ///401: Unauthorized
    Unauthorized(HTTPError),
    ///409: Conflict (repository at wrong revision)
    Conflict(HTTPError),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///500: Internal error
    InternalServerError(HTTPError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for PostBatchPatchResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::Unauthorized(data) => {
                (http::StatusCode::UNAUTHORIZED, axum::Json(data)).into_response()
            }
            Self::Conflict(data) => (http::StatusCode::CONFLICT, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::InternalServerError(data) => {
                (http::StatusCode::INTERNAL_SERVER_ERROR, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Clear cache and cloned files for a project
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostClearProjectFileCacheRequest {
    pub query: PostClearProjectFileCacheRequestQuery,
}
impl PostClearProjectFileCacheRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostClearProjectFileCacheRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Remove the project's clones even where they hold work their remote lacks
    #[default(Some(false))]
    pub force: Option<bool>,
}
/// Response types for PostClearProjectFileCacheResponse
#[derive(Debug, Clone)]
pub enum PostClearProjectFileCacheResponse {
    ///200: Successful response
    Ok(ClearProjectResponse),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for PostClearProjectFileCacheResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Like ``unfurl cloudmap analyze``: analyze each URL and add the records it produces to ``cloudmap.yaml``; with ``analyze: yes``, a URL already there is analyzed again, and the records it no longer produces stay but no longer list it as a source. Records are written the same way as ``POST /cloudmap``, through the rust cloudmap server when one is configured. ``file:`` and ``git-local:`` URLs are rejected, and a bare name is always taken to be a container image.
///
/// ``deleted``, ``private`` and ``moved`` report what happened to repositories already in the cloudmap; their records are updated, never removed.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostCloudmapAnalyzeRequest {
    pub query: PostCloudmapAnalyzeRequestQuery,
    #[validate(nested)]
    pub body: Option<CloudMapAnalyzeRequest>,
}
impl PostCloudmapAnalyzeRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostCloudmapAnalyzeRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Analyze against what a read of the project naming no branch reads, and save the records it makes as ``POST /cloudmap?submit=true`` does; a body naming a ``branch`` is refused. Without it, the project's own cloudmap is read and written, on the body's ``branch``, else its default one.
    #[default(Some(false))]
    pub submit: Option<bool>,
}
/// Response types for PostCloudmapAnalyzeResponse
#[derive(Debug, Clone)]
pub enum PostCloudmapAnalyzeResponse {
    ///200: the records added and the resulting commit
    Ok(CloudMapAnalyzeResponse),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for PostCloudmapAnalyzeResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Request body for ``POST /cloudmap``.
///
/// A CloudMap document portion plus request-only envelope/control fields
/// (``atomic`` / ``latest_commit`` / ``cloudmap_path`` / ``username``
/// / ``private_token`` / ``commit_msg``).
///
/// Declared as a flat object — the cloudmap section maps and the
/// envelope keys live side-by-side at the top level. The endpoint
/// splits them apart by name; the JSON-Schema validation only runs on
/// the cloudmap-document subset.
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostCloudmapRequest {
    #[serde(rename = "apiVersion")]
    pub api_version: Option<String>,
    /// Tangible object that instantiates services or other artifacts. Artifact ID is either a package URL (see <https://github.com/package-url/purl-spec>) or repository URL with path.
    pub artifacts: Option<std::collections::HashMap<String, Box<CloudmapArtifact>>>,
    /// When ``true`` (default), the batch is all-or-nothing: any per-record OCC failure rolls everything back. When ``false``, per-record failures are skipped and the rest of the batch is written; the 409 body lists ``applied`` and ``failed`` arrays, and, with ``commit: true``, the commit of what was applied as ``commit`` (null when nothing was). Honoured by the rust local handler only — the Python YAML fallback is implicitly atomic.
    pub atomic: Option<bool>,
    /// Branch to write to; defaults to ``main``.
    pub branch: Option<String>,
    /// Path of the cloudmap file inside the repo.
    pub cloudmap_path: Option<String>,
    /// Whether to commit the write to git. ``true``: committed in the request; sent with a body that carries no records at all, the handler commits whatever is already pending. ``false``: staged, for a later commit to take. Absent or null: the python handler commits at once; the rust handler stages it and commits it in the background, with the writes staged by then (none in dev mode, where it stays staged).
    pub commit: Option<bool>,
    /// Commit message for the local commit; falls back to a generated default.
    pub commit_msg: Option<String>,
    /// Components that are produced or consumed by artifacts and services. Components describe relationships (references, instantiates, dependencies) and are identified by URL or label.
    pub components: Option<std::collections::HashMap<String, Box<CloudmapComponent>>>,
    /// Build and deployment information for artifacts and services. Keys are URLs.
    pub instantiations: Option<std::collections::HashMap<String, Box<CloudmapInstantiation>>>,
    pub kind: Option<String>,
    /// Last commit oid the client observed. Forwarded to git-level OCC checks.
    pub latest_commit: Option<String>,
    pub metadata: Option<std::collections::HashMap<String, serde_json::Value>>,
    /// Git credential token; can also be sent via the ``X-Git-Credentials`` header.
    pub private_token: Option<String>,
    /// Git repositories. Keys are URLs that start with git://
    pub repositories: Option<std::collections::HashMap<String, CloudmapRepository>>,
    /// Instances of services.
    pub services: Option<std::collections::HashMap<String, Box<CloudmapService>>>,
    /// Type definitions for artifacts, services, software, and capabilities.
    pub types: Option<std::collections::HashMap<String, Box<CloudmapType>>>,
    /// Git credential username; can also be sent via the ``X-Git-Credentials`` header.
    pub username: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
/// Apply a batch of add / update / delete operations to ``cloudmap.yaml``. Top-level keys split between an envelope (``latest_commit`` / ``cloudmap_path`` / ``username`` / ``private_token`` / ``commit_msg``) and the cloudmap sections (``repositories``, ``artifacts``, ``services``, ``instantiations``, ``components``, ``types``).
///
/// Each section maps record keys to a JSON object that schema-validates as the corresponding cloudmap entity. To delete a record, send the object with ``unfurl.server.deleted: true``.
///
/// ``unfurl.server.if_exists: true`` applies the write only if the record already exists; otherwise the record is skipped and left out of ``applied``. ``unfurl.server.merge: true`` merges the object into the existing record instead of replacing it: objects are merged recursively and any other value replaces the existing one. Instead of true, ``unfurl.server.merge`` can be an object of merge directives: ``delete``, a list of field names or JSON pointers, removes those fields after merging.
///
/// A write that changes a field listed in the ``applied`` of one of the record's ``metadata.discovery.sources`` removes it from there, so the analysis that wrote it leaves the new value alone. ``unfurl.server.keep_applied: true`` skips that, for a writer that maintains ``applied`` itself.
///
/// When an edit POSTed to this endpoint is contradicted by a change in the file itself, neither side overwrites the other: a GET keeps returning the edit, the file keeps its own version, and the record is not written back to the file until the conflict is settled. Send ``unfurl.server.resolve: true`` on the record to resolve any conflicting changes in favour of this write. Leaving the flag off updates the record but leaves the conflict outstanding.
///
/// The body is validated against ``docs/cloudmap-schema.json`` (a 422 is returned on schema violation). On success the file is committed locally (no push) and the new commit oid is returned.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostCloudmapRequestParams {
    pub query: PostCloudmapRequestParamsQuery,
    pub body: Option<PostCloudmapRequest>,
}
impl PostCloudmapRequestParams {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostCloudmapRequestParamsQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Write the records where a read of the project naming no branch reads them. Where that read combines the default cloudmaps and the project's overlay branch, records whose keys, and the keys their ``versions`` alias, are locations in the project's namespace on the cloud server go to the submissions cloudmap's main, in place or in ``accepted_from/<project>/``, and the rest to the project's overlay branch, under ``submitted_by/<project>/``. A body naming a ``branch`` is refused. Elsewhere it's an ordinary write to the project's cloudmap, logged, to ``cloudmap.yaml`` where it names no file and the project has no cloudmap file.
    #[default(Some(false))]
    pub submit: Option<bool>,
}
/// Response types for PostCloudmapResponse
#[derive(Debug, Clone)]
pub enum PostCloudmapResponse {
    ///200: commit and list of applied changes (mirrors the rust handler's per-record response)
    Ok(PatchResponse),
    ///409: The repository moved past latest_commit, or a record failed its optimistic-concurrency check
    Conflict(ConflictBody),
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for PostCloudmapResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok(data) => (http::StatusCode::OK, axum::Json(data)).into_response(),
            Self::Conflict(data) => (http::StatusCode::CONFLICT, axum::Json(data)).into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Create a new ensemble
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostCreateEnsembleRequest {
    pub query: PostCreateEnsembleRequestQuery,
    #[validate(nested)]
    pub body: Option<PatchEnsembleBody>,
}
impl PostCreateEnsembleRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostCreateEnsembleRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Create a cloud provider and its associated ensemble
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostCreateProviderRequest {
    pub query: PostCreateProviderRequestQuery,
    #[validate(nested)]
    pub body: Option<PatchEnsembleBody>,
}
impl PostCreateProviderRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostCreateProviderRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Delete a deployment
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostDeleteDeploymentRequest {
    pub query: PostDeleteDeploymentRequestQuery,
    #[validate(nested)]
    pub body: Option<PatchEnvironmentBody>,
}
impl PostDeleteDeploymentRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostDeleteDeploymentRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Delete a deployment and its ensemble's files
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostDeleteEnsembleRequest {
    pub query: PostDeleteEnsembleRequestQuery,
    #[validate(nested)]
    pub body: Option<PatchEnvironmentBody>,
}
impl PostDeleteEnsembleRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostDeleteEnsembleRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Delete a deployment environment
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostDeleteEnvironmentRequest {
    pub query: PostDeleteEnvironmentRequestQuery,
    #[validate(nested)]
    pub body: Option<PatchEnvironmentBody>,
}
impl PostDeleteEnvironmentRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostDeleteEnvironmentRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Clear all cache entries (admin only)
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostEmptyCacheRequest {
    #[validate(nested)]
    pub query: PostEmptyCacheRequestQuery,
}
impl PostEmptyCacheRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, validator::Validate, oas3_gen_support::Default)]
pub struct PostEmptyCacheRequestQuery {
    /// Must equal the UNFURL_SERVER_ADMIN_PROJECT environment variable
    #[validate(length(min = 1u64))]
    pub auth_project: String,
    /// Cache key prefix to clear; defaults to the server-configured prefix
    pub cache_prefix: Option<String>,
}
/// Response types for PostEmptyCacheResponse
#[derive(Debug, Clone)]
pub enum PostEmptyCacheResponse {
    ///200: Successful response
    Ok,
    ///422: Validation error
    UnprocessableEntity(ValidationError),
    ///default: Unknown response
    Unknown,
}
impl IntoResponse for PostEmptyCacheResponse {
    fn into_response(self) -> axum::response::Response {
        match self {
            Self::Ok => http::StatusCode::OK.into_response(),
            Self::UnprocessableEntity(data) => {
                (http::StatusCode::UNPROCESSABLE_ENTITY, axum::Json(data)).into_response()
            }
            Self::Unknown => http::StatusCode::OK.into_response(),
        }
    }
}
/// Send the files a push touched as a `files` batch in the body, so one push is one request. The `path` and `removed` query parameters remain accepted for a single file, which is what a caller predating the batch sends.
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostPopulateCacheRequest {
    pub query: PostPopulateCacheRequestQuery,
    #[validate(nested)]
    pub body: Option<PopulateCacheBody>,
}
impl PostPopulateCacheRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostPopulateCacheRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
    /// Commit hash used to validate the cache entry
    pub latest_commit: Option<String>,
    /// Git branch name
    pub branch: Option<String>,
    /// File path relative to the project root. Omit when sending a `files` batch in the body, which is preferred.
    pub path: Option<String>,
    /// If truthy (not '0' or 'false'), delete the cache entry instead of populating it. Applies to `path`; a `files` batch carries its own.
    pub removed: Option<String>,
    /// Repository visibility; private repositories are not cloned automatically
    pub visibility: Option<String>,
    /// If truthy (not '0' or 'false'), also record latest_commit as the head of branch for clients watching it for movement. The caller must report only a commit that is still the head of that ref: the key carries no ordering, so a late report moves it backwards and every watcher of the branch refetches until something corrects it. Opt-in because any caller can reach this endpoint.
    pub sethead: Option<String>,
}
/// Update an existing ensemble
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostUpdateEnsembleRequest {
    pub query: PostUpdateEnsembleRequestQuery,
    #[validate(nested)]
    pub body: Option<PatchEnsembleBody>,
}
impl PostUpdateEnsembleRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostUpdateEnsembleRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Update a deployment environment
#[derive(Debug, Clone, validator::Validate, oas3_gen_support::Default)]
pub struct PostUpdateEnvironmentRequest {
    pub query: PostUpdateEnvironmentRequestQuery,
    #[validate(nested)]
    pub body: Option<PatchEnvironmentBody>,
}
impl PostUpdateEnvironmentRequest {}
#[derive(Debug, Clone, PartialEq, Deserialize, Serialize, oas3_gen_support::Default)]
pub struct PostUpdateEnvironmentRequestQuery {
    /// Project ID for authorization and cache key scoping
    pub auth_project: Option<String>,
}
/// Response body for ``GET /queue_state``.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct QueueStateResult {
    pub branch: String,
    /// Every base commit with a live queue entry on this branch, keyed by commit hash. Empty when nothing is queued -- which is always so when no write queue is configured.
    pub commits: std::collections::HashMap<String, QueueStateResultQueueStateEntry>,
}
/// One base commit's position in the write queue.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct QueueStateResultQueueStateEntry {
    /// Backend HTTP status that discarded the batch.
    pub backend_status: Option<i64>,
    /// Commit a batch produced against this one, when it has committed. Absent while writes are still queued.
    pub new_commit: Option<String>,
    /// Highest queueid issued against this base commit.
    pub queueid: i64,
    /// ``"discarded"`` when the batch here was rejected.
    pub status: Option<String>,
    /// Additional properties not defined in the schema.
    #[serde(flatten)]
    pub additional_properties: std::collections::HashMap<String, serde_json::Value>,
}
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, oas3_gen_support::Default)]
pub enum Status {
    #[serde(rename = "identical")]
    #[default]
    Identical,
    #[serde(rename = "ahead")]
    Ahead,
    #[serde(rename = "behind")]
    Behind,
    #[serde(rename = "diverged")]
    Diverged,
    #[serde(rename = "unrelated")]
    Unrelated,
    #[serde(rename = "missing")]
    Missing,
    #[serde(rename = "differs")]
    Differs,
    #[serde(rename = "unknown")]
    Unknown,
}
impl core::fmt::Display for Status {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            Self::Identical => write!(f, "identical"),
            Self::Ahead => write!(f, "ahead"),
            Self::Behind => write!(f, "behind"),
            Self::Diverged => write!(f, "diverged"),
            Self::Unrelated => write!(f, "unrelated"),
            Self::Missing => write!(f, "missing"),
            Self::Differs => write!(f, "differs"),
            Self::Unknown => write!(f, "unknown"),
        }
    }
}
impl core::str::FromStr for Status {
    type Err = String;
    fn from_str(s: &str) -> core::result::Result<Self, Self::Err> {
        match s {
            "identical" => Ok(Self::Identical),
            "ahead" => Ok(Self::Ahead),
            "behind" => Ok(Self::Behind),
            "diverged" => Ok(Self::Diverged),
            "unrelated" => Ok(Self::Unrelated),
            "missing" => Ok(Self::Missing),
            "differs" => Ok(Self::Differs),
            "unknown" => Ok(Self::Unknown),
            _ => Err(format!(
                "unknown variant '{}', expected one of: {}",
                s, "identical, ahead, behind, diverged, unrelated, missing, differs, unknown"
            )),
        }
    }
}
/// Error response returned by all endpoints on failure.
#[serde_with::skip_serializing_none]
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, oas3_gen_support::Default)]
pub struct ValidationError {
    /// Error code (e.g. BAD_REQUEST, UNAUTHORIZED, INTERNAL_ERROR)
    pub code: String,
    /// Full exception traceback, included when an unexpected error occurs
    pub details: Option<String>,
    /// Per-field validation errors, keyed by request location (``json``, ``query``, ...) then by field name. Only set when the request failed validation.
    pub fields:
        Option<std::collections::HashMap<String, std::collections::HashMap<String, Vec<String>>>>,
    /// Human-readable error message
    pub message: String,
}
