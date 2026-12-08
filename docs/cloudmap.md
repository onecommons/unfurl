# Cloud Maps

A cloud map is a YAML document that contains a catalog of git repositories and the software, services, and applications that can be built or deployed from them. A cloud map contains project metadata and other repository metadata such as mirrors and forks that are not stored in git repositories themselves.
What makes a cloud map more than just a simple catalog of repositories is that it uses TOSCA schemas to express the dependencies between artifacts and applications produced by the repositories.

Some of the ways Unfurl and Unfurl Cloud uses cloud maps:

* Unfurl can search a cloud map for blueprints to add to a project.
* Unfurl's UI server (and Unfurl Cloud) uses the cloud map to find compatible types and applications when building blueprints and deployments.
* Unfurl uses a cloud map to synchronize project metadata and mirrors of git repositories with git hosting services including Gitlab, Unfurl Cloud or just local file directories.
* Unfurl Cloud syncs its public [catalog](https://unfurl.cloud/blueprints) of popular open-source applications to our public [cloud map](https://github.com/onecommons/cloudmap.git) and hosts a [visualization](https://unfurl.cloud/cloud) of it.

## Key Concepts

A "repository host" is a service that hosts git repositories. These types of git hosting services are currently supported: "local", "github", "gitlab", and "unfurl.cloud". Local is just a local directory containing git repositories.

Cloud maps are stored in a separate git repository that Unfurl clones and manages. If one is not configured it defaults to <https://github.com/onecommons/cloudmap.git>.

Unfurl maintains branches in the cloud map repository that reflect the current state of each repository host. When synchronizing a repositories host with the cloud map merges  its branch with the main branch.

## How To...

### Clone from a cloud map

When using the {cli}`unfurl clone<unfurl-clone>` command, you can clone from the project's default cloud map by using an URL of the form ``cloudmap:<package_id>`` as the ``SOURCE`` argument.
Unfurl will then search the cloud map for a repository whose key matches ``<package_id>``.

### Update a cloud map

``unfurl cloudmap import HOST`` will update the cloudmap with latest from the given repository host.  ``HOST`` can be an url, the name of the host (as declared in the {ref}`cloudmaps/hosts<configuration>` section of the project's default environment), or "local" to update from the local files system.

For example, this command will update the cloudmap with metadata from local clones of git repositories:

`unfurl cloudmap import local --clone-root ../my-repos`

where `../my-repos` is the path to a directory containing one or more git repositories.

`import local` pulls each clone from its remote, then analyzes it. If a clone has uncommitted changes, import doesn't pull or analyze it, and logs a warning. The records that earlier analyses of the repository wrote stay as they were. The repository's `contains` still lists the files they found, so `gc` keeps their records. Untracked files don't count as changes.

If the repository host is GitLab or GitHub and you give ``--clone-root``, import also updates the local git clones in that directory. It clones a repository that has no local clone. It fetches the host's branches into each clone, then does one of the following:

- If the clone has uncommitted changes, import leaves its branches and files alone and doesn't analyze it. It logs a warning. Import still updates the repository's record with what the host reports. The records that earlier analyses of the repository wrote stay as they were, and the repository's `contains` still lists the files they found. Untracked files don't count as changes.
- If the clone's default branch is behind the host's or missing, import fast-forwards it to the host's branch and checks it out.
- If the clone's default branch has commits the host doesn't have, import keeps the branch and checks out the host's commit as a detached HEAD. Unfurl analyzes only what is on the host. Run `git checkout main` in the clone (or the name of its default branch) to go back to your commits.

Import updates the cloudmap in a local branch, so you have manually merge those changed upstream if desired or use `unfurl cloudmap sync` described below.

``unfurl cloudmap analyze URL`` adds the records analyzing ``URL`` produces: a git repository, a ``pkg:`` package URL, a container image or a service URL. It skips a URL already in the cloud map, unless you give ``--analyze yes``: then Unfurl analyzes the URL again. Each analyzer records the keys it applied to each record it writes. When it analyzes the record again, Unfurl undoes what it no longer applies. See {ref}`cloudmap-analyses` below.

### Update a repository host with a cloud map

You can update a gitlab or unfurl cloud instance with latest in the cloud map using the {cli}`unfurl cloudmap export<unfurl-cloudmap-export>` command.

For each matching repository in the cloudmap, a new project will be created if missing or existing project metadata will be updated. Then Unfurl pushes the local git clones of the projects to the host. It compares each clone's default branch with the host's:

| Clone | Without `--force` | With `--force` |
|---|---|---|
| same commit as the host | doesn't push | doesn't push |
| ahead of the host | pushes (a fast-forward) | pushes (a fast-forward) |
| behind the host | doesn't push, logs "behind ...; pull first" | merges, then pushes |
| diverged from the host | doesn't push, logs "diverged from ...; merge first" | merges, then pushes |

With `--force`, Unfurl merges the host's branch into the clone with git's `ours` strategy. The merge commit keeps the clone's files and has the host's commit as a parent. So the push replaces the host's files without rewriting its history, and it works on a protected branch. `--force` never force pushes. If the host has no such branch yet, for example a project export just created, Unfurl pushes the clone as it is.

Unfurl pushes only the clone's default branch, to the host's default branch. It does this even when you have another branch checked out. If the clone has a detached HEAD, Unfurl checks out the default branch first. The merge needs the default branch checked out. So if you have another branch checked out, Unfurl doesn't merge or push. It logs a warning instead.

Unfurl doesn't push a mirror, a repository whose record has `mirror_of` set. The host updates a mirror itself.

Unfurl doesn't save the host's credentials in a clone. The remote it adds to a clone has the host's url without them. Unfurl gives them to git when it fetches and pushes.

These rules apply to GitLab and GitHub hosts. A local host (`local`, or a host whose `type` is `local`) pushes each clone to its remote with `git push`, and `--force` changes nothing. If the remote rejects the push, Unfurl merges the remote's branch into the clone and pushes again. A local host can have a `clone_root` that differs from the cloud map's. Then Unfurl first fast-forwards the default branch of the host's clone to the cloud map's clone of the repository. It runs `git pull --ff-only` if that branch is checked out, and `git fetch` into the branch otherwise. Then it pushes that branch. If the fast-forward fails, Unfurl logs a warning and doesn't push that repository. If a push fails, Unfurl logs an error and goes on with the next repository.

For example: `unfurl cloudmap export my_gitlab --namespace my_group`

### Syncing

The {cli}`unfurl cloudmap sync<unfurl-cloudmap-sync>` command synchronizes the cloud map with the given the repository host.  It imports the latest changes from the host, merges those changes into the main branch of the cloud map, and then exports the cloud map back to the host. The specific steps taken are as follows:

1. Update the host branch with the latest from the repository host. A host with `canonical_url` set uses a branch named "hosts/{host_name}". Other hosts use "main" itself, unless you set the host's `host_branch`.

2. Merge the host branch into "main".  If a conflict is detected, the command abort with a merge error in the cloud map repository. Then, if the host branch isn't "main", Unfurl fast-forwards each local clone's default branch to the host's. If a clone has diverged from the host, Unfurl logs a warning and leaves the clone's branch as it is. Step 3 then pushes that clone only with `--force`. If a clone has uncommitted changes, Unfurl logs a warning and leaves the clone alone. Untracked files don't count as changes.

For example, if a repository branch or tags was changed in both branches there will be a merge conflict. If so, manually merge the changes in the local git clones (they will be recorded on the remote branch), sync them with the cloud map, then re-run this command.

3. Update the repository host with any changes it needs to match the cloud map.

If the host branch isn't "main", `unfurl cloudmap sync` needs `--commit`: the import is committed to the host branch before "main" is checked out.

The user is responsible for pushing any changes to the upstream cloud map repository, for example:

`cd cloudmap; git --push origin main`

### Preview an export or sync

Add `--dryrun` to `unfurl cloudmap export` or `unfurl cloudmap sync` to see what the command changes without changing it. The command logs each change it skips, for example "dry run: would have pushed commit ...". A dry run:

- creates, updates and pushes nothing on the repository host.
- doesn't save, commit or merge the cloud map, and doesn't check out a branch in its clone.
- doesn't pull, merge or check out anything in your local clones, and doesn't save the local clones file (see "Track local clones" below).

A dry run still clones repositories missing from the clone root. It fetches from the host into your local clones, and adds a remote named after the host where a clone has none.

A dry sync doesn't need `--commit`, and you can't use `--dryrun` with `--commit`. `unfurl cloudmap import` has no `--dryrun`.

A dry run reads the cloud map from the branch its clone is on. If a real run checks out another branch, the dry run's log doesn't match the real run's changes.

A job that runs the cloud map's export operation with `--dryrun` previews the export the same way.

### Sync instances of the same host

If you are self-hosting a repository host you may have multiple physical instances of the same logical repository host, for example, staging and production instances.

You can use the cloudmap to synchronize their contents by setting the ``canonical_url`` key in the repository host's configuration. In the following example, given the ``hosts`` configuration in the section below, the following commands will push all the projects in "onecommons/blueprints" namespace from the staging instance to the production instance:

```bash
# first sync latest on staging with the cloud map
unfurl cloudmap sync staging --commit --namespace onecommons/blueprints

# now sync the cloud map with production
unfurl cloudmap sync production --commit --namespace onecommons/blueprints
```

In addition to updating those instances, the repository will have branches for each repository host recording their last known state and the main branch will have the latest from both staging and production. This way the main branch serves as the "source of truth".

### Track local clones

To see which of your local clones have work to push or pull, set `local_cloudmap` in the cloud map's configuration (see Configuration below) to a cloud map file. Each time Unfurl imports repositories (`import`, `sync` or `analyze`), it records in that file each local clone with uncommitted changes, or with branches or tags out of step with its remotes, ahead or behind. Give those commands `--local-cloudmap PATH` to write the file at `PATH` instead of the configured `local_cloudmap` for that run; `export` saves it before it exports. The clones are the repositories in `clone_root` and those the project references, and the file's own clones are checked again each time, wherever they are. A clone that's committed and in step with its remotes is removed from the file, as is one whose directory is gone. Nothing is fetched.

Each clone gets a repository record (see the {ref}`schema <CloudMap Schema>`):

- Its key is `git://` followed by the clone's absolute path, and its `protocols` are `[file]`.
- The checked-out branch's commit has `-dirty` appended when the worktree has uncommitted changes.
- Its `upstream_refs` has an entry for each repository its remotes name, keyed by that repository's URL; remotes naming the same repository are compared as one. Every remote repository that has been fetched or is in the main cloud map gets an entry, so an empty one is a repository every branch, and every tag if it's in the cloud map, matches.
- A branch is compared with the branch it tracks, otherwise with the same-named branch, as last fetched or as the remote repository's record in the main cloud map names it, whichever is later. Commits the clone doesn't have are looked for in other local clones of the same repository.
- Its tags are compared with those of the remote repository's record in the main cloud map, as of its last import, if it has one.

To see a clone's upstreams, run {cli}`unfurl cloudmap graph<unfurl-cloudmap-graph>` with the clone's key, and name the file with `--cloudmap`. Each upstream in its `upstream_refs` gets one line. The line gives the default branch's status in full, then counts the other branches and tags that differ, by status. `up to date` means every ref matched. `[missing]` means the upstream has no record in the cloud map you named:

```
$ unfurl cloudmap graph --cloudmap ../local-cloudmap.yaml git:///home/me/repos/discourse
Repository git:///home/me/repos/discourse
└── upstream_refs
    ├── git://unfurl.cloud/onecommons/blueprints/discourse.git [missing]   main: ahead 1
    └── git://gitlab.com/onecommons/blueprints/discourse.git [missing]   main: diverged (ahead 1, behind 3); 1 branch behind; 2 tags missing
```

With `--output json`, each upstream's reference also holds its whole `upstream_refs` entry, under `refs`.

### Remove orphaned dependencies

A dependent record has a `dependent` mark in its `metadata.discovery`. The mark says what keeps the record. Apart from the types described in {ref}`cloudmap-analyses`, re-analyzing doesn't remove a record. To remove the dependent records nothing keeps any more:

`unfurl cloudmap gc --commit`

A record marked `dependent: owners` stays while a chain of owners leads to it from a record without a mark. One record owns another when:

- it names the other, a file artifact, in `contains`;
- it names the other in `instantiates`;
- it's an instantiation that names the other in `instantiated`;
- the other names it in `instantiated_by`, or in the `source` of an instantiation or a type.

A record marked `dependent: namespace` stays while the repository its key derives from stays. That repository is:

- for a file artifact (`git://host/repo.git#:path`), the repository the file is in;
- for a type or a component named in a package (`Name@host/repo`), the repository of that package, or a mirror of it.

`gc` removes every other dependent record, including dependent records that only own each other. Other values, such as `references` and `metadata.discovery.sources`, don't keep a record. With `--dryrun`, `gc` lists the records instead of removing them.

The analyzer that creates a record decides its mark. If an analyzer marks a record `namespace` but the record's key derives from no repository, Unfurl doesn't mark it and logs a warning. Without a mark from the analyzer, Unfurl marks a record `namespace` if its key derives from a repository in the cloud map. Analysis never marks a record that's already in the cloud map without a mark, such as one you added. When you write a record, Unfurl removes its mark. Unfurl's own analyzers mark these records:

- `owners`: the files a repository's `contains` lists, the types an artifact defines (each type's `source` names the artifact), and an ensemble's service.
- `namespace`: an ensemble's instantiation, keyed by the ensemble's file, and a type from another package that no analysis of that package recorded.

They don't mark repositories, container images, pipeline runs, types without a package, or the record of the URL you asked to analyze. A cloud map written with `dependent: true` reads as `dependent: owners`.

It works on the local clone of the cloud map's repository, which it first fast-forwards from its remote, and refuses to run if the clone has uncommitted changes, can't be fast-forwarded, or has records git-sync rejected. The commit isn't pushed: push it yourself, and a cloud map server picks it up when it next pulls. Records written to a server without `--commit` aren't in the repository yet, so a record they refer to can be removed: commit them first with `unfurl cloudmap commit`.

To keep a record from `gc`, delete its `dependent` mark. Any change you write to the record through Unfurl or a cloud map server also clears the mark. When you add or change a field that way, an analyzer also no longer deletes the record; see {ref}`cloudmap-analyses`.

### Search a cloud map

The {cli}`unfurl cloudmap search<unfurl-cloudmap-search>` command prints the records that match every option given. `--kind` limits it to one section, and `--type` to records of a type or of any type that extends it. `--filter` tests a value at a JSON Pointer path, and each `--any` takes a comma-separated list of filters, at least one of which has to match. By default each record is printed with what it references; `--output json` or `--output yaml` prints the records themselves. The search reads the cloud map you name with `--cloudmap` (default `cloudmap`), on its server if it has one.

The searches below are the ones Unfurl Cloud's interface makes.

Two filter operators compare type names through the types' `extends`: `PATH<:TYPE` matches a value that is `TYPE` or one of its subtypes, and `PATH:>TYPE` one that is `TYPE` or one of its supertypes. `TYPE` can be a JSON array of names, meaning any of them. `--type` doesn't apply to the `types` section, whose records have no `type`: there, `/name<:TYPE` selects a type and the types that extend it.

A filter on the path `$key` tests the record's key instead of a value in it. `$key=KEY`, `$key!=KEY` and `$key^=PREFIX` compare the value as text. They match a record whose own key matches, or the key of one of its versions, as `--key` does. `$key!=KEY` and `!$key^=PREFIX` match a record none of whose keys matches. `$key` takes no other operator. To test a field named `$key`, write the path `/$key`.

A path segment `*` matches every member of an object and every element of an array. A segment `PREFIX*` matches every member of an object whose key starts with `PREFIX`. Write a `/` in the prefix as `~1` and a `~` as `~0`, as everywhere in a JSON Pointer. A filter with a wildcard matches if it matches at any value the path reaches; with `!` or `!=`, it matches if it matches at none. A `*` anywhere else in a segment is an error. A wildcard can't take an array value, `<:` or `:>`. To match a key that holds a `*`, quote the path: `--filter '"/tags/a*"=x'`.

This search finds the repositories under `git://example.com/` that are ahead of, or have diverged from, an upstream on `git://unfurl.cloud/`:

```
$ unfurl cloudmap search --filter '$key^=git://example.com/' \
    --any '/upstream_refs/git:~1~1unfurl.cloud~1*/branches/*/status=ahead,/upstream_refs/git:~1~1unfurl.cloud~1*/branches/*/status=diverged'
Repository git://example.com/r1.git
└── upstream_refs
    └── git://unfurl.cloud/a.git [missing]   main: ahead 2
Repository git://example.com/r3.git
└── upstream_refs
    └── git://unfurl.cloud/c.git [missing]   main: diverged (ahead 1, behind 4)
```

**Types that can fill a requirement.** Types that extend the requirement's type, are deployable, and either need no provider or need one the environment's connections provide. List the environment's connection types, by their full names, after `:>`. For an environment with no connections, use `unfurl.relationships.ConnectsTo.ComputeMachines`. In an environment with an AWS account:

```
$ unfurl cloudmap search --kind types --filter '/name<:PostgresDB@unfurl.cloud/onecommons/std:generic_types' \
    --filter /unfurl.tosca.metadata/deployable=true \
    --any '!/dependencies/implementation_requirements,/dependencies/implementation_requirements:>["unfurl.relationships.ConnectsTo.AWSAccount"]'
Type AwsRdsPostgres@unfurl.cloud/onecommons/std:aws/db
└── extends
    └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
Type PostgresDBInstance@unfurl.cloud/onecommons/std:generic_types
└── extends
    └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
```

Google Cloud SQL's PostgreSQL type isn't listed: it needs a Google Cloud project.

**Services to connect a requirement to.** The services of the requirement's type or a subtype, each printed with the deployment that created it (its `instantiated_by`):

```
$ unfurl cloudmap search --kind services --type 'unfurl.nodes.WebApp@unfurl.cloud/onecommons/std:generic_types'
Service https://discourse.example.com
│       (DiscourseApp@unfurl.cloud/onecommons/blueprints/discourse)
└── instantiated_by
    ├── Instantiation git://unfurl.cloud/cy-connect/dashboard.git#:environments/
    │   │             (cloudmap.artifacts.unfurl.Ensemble)
...
```

**A blueprint's deployments.** First the `source` of the blueprint's root type, the service template it's defined in:

```
unfurl cloudmap search --kind types --key 'DiscourseApp@unfurl.cloud/onecommons/blueprints/discourse' --output yaml
```

Then the ensembles deployed from that service template:

```
$ unfurl cloudmap search --kind instantiations --type cloudmap.artifacts.unfurl.Ensemble \
    --filter '/source="git://unfurl.cloud/onecommons/blueprints/discourse.git#:ensemble-template.yaml%23spec/service_template"'
Instantiation git://unfurl.cloud/cy-connect/dashboard.git#:environments/aws/onec
│             (cloudmap.artifacts.unfurl.Ensemble)
├── source
│   └── Artifact git://unfurl.cloud/onecommons/blueprints/discourse.git#:ensembl
│       │        Discourse (cloudmap.artifacts.tosca.ServiceTemplate v0.1)
...
```

To chain the two, take the `source` from the first search's JSON with `jq`; without `-r`, it prints the value as a JSON string, which `--filter` reads as quoted:

```
SOURCE=$(unfurl cloudmap search --kind types --key 'DiscourseApp@unfurl.cloud/onecommons/blueprints/discourse' \
           --output json | jq '.types[].source')
unfurl cloudmap search --kind instantiations --type cloudmap.artifacts.unfurl.Ensemble --filter "/source=$SOURCE"
```

Each one's key is the URL of its `ensemble.yaml`, which names the project and the path it was deployed to. Its `instantiated` lists the services it runs, at their public URLs, and its `inputs` name the cloud it runs in under `implementation_requirements`. A deployment without a URL output has no service.

## Configuration

You can configure the cloud map location and repository hosts used for synchronize in the environments section of `unfurl.yaml`.  This configuration sample illustrates the available options. A relative path in a cloud map's repository configuration (a `url` that is a file path or a `file:` url, also when the `url` comes from the environment's `repositories`, `clone_root`, `local_cloudmap` and `db_dir`), or in a `local` host's `clone_root`, is relative to the project's root, the directory holding `unfurl.yaml`, and `~` is expanded:

```yaml
environments:
  defaults:
    cloudmaps:
      repositories:  # location of the cloud map files
        # the default cloudmap to use if cloudmap name is omitted
        cloudmap:
          url: file:../my_cloudmap  # cloudmap git repository
          clone_root: ../repos  # optional, --clone-root option overrides this
          # optional: a cloudmap file recording local clones out of step with
          # their remotes (see "Track local clones" above)
          local_cloudmap: ../local-cloudmap.yaml
          # optional: the directory for the git-sync databases of the cloud map
          # and its local_cloudmap, instead of the project's local/ directory
          db_dir: ~/.cache/unfurl-cloudmap
          # optional: "python" keeps the cloud map and its local_cloudmap
          # without git-sync; the default is git-sync
          backend: git-sync
      hosts:  # repository hosts to synchronize with
        staging:
            type: unfurl.cloud
            url: https://staging.unfurl.cloud/onecommons/
            canonical_url: https://unfurl.cloud  # optional
        production:
            type: unfurl.cloud
            url: https://unfurl.cloud/onecommons/
            # limit to projects with this visibility:
            visibility: public  # optional, --visibility option overrides this
        mine:
            type: local
            clone_root: ../repos  # the directory holding the local repositories
```

When `unfurl serve` analyzes repositories for a request, outside GUI mode, it ignores each host's `user` and `password` and any credentials in the analyzed URLs. It uses only the request's own credentials, and only for its own cloud server.

## Anatomy of a cloud map

If you take a look at a {ref}`cloudmap.yaml` file, you'll find YAML that looks like:

```{literalinclude} examples/cloudmap.yaml
:language: yaml
```

The full {ref}`json schema <CloudMap Schema>` can be found {ref}`here <CloudMap Schema>` but key sections include:

### Git Repositories

The bulk of a cloud map file is in the `repositories` section, which consists of map of git repositories where the key is a {ref}`package id <package identifiers>` and includes project metadata and other repository metadata such as mirrors and forks that are not stored in git repositories themselves.

### Repository Contents

The `contains` section of a repository non-exhaustively lists that files and directories in the repository that are useful for characterizing the repository and integrating it with the other resources in the cloud map. Each entry maps a path within the repository (optionally followed by a `#<fragment>` to identify a sub-element of the file) to one or more type identifiers. Unfurl looks for files of interest when synchronizing repositories with the cloud map but entries can also be added manually. If an analyzer fails on a file, Unfurl logs the error and keeps the file's entries from the last analysis, so `gc` keeps the file's artifact. The next analysis that succeeds replaces them. Typical examples are a `Dockerfile` used to build a container image or an `ensemble-template.yaml` that contains a cloud blueprint for deployment. Each entry in `contains` may reference an `artifact` (see below) whose URL is derived from the repository URL and the path (e.g.`ensemble-template.yaml#spec/service_template` becomes `git://.../mediawiki.git#:ensemble-template.yaml%23spec/service_template`).

### Artifacts

Most code isn't used directly, instead there is a build or packaging process to create the artifact (for example, an executable binary, a software package, or a container image) that is actually used when an application is deployed; the `artifacts` section of a cloud map lists artifacts. Artifact keys are package URLs (PURLs) for published artifacts (e.g. `pkg:oci/...`, `pkg:npm/...`) or `git://` URLs for files within a repository.

Each artifact can describe what it `instantiates` (the types or components it embodies), its build- or run-time `dependencies`, its `references` to other artifacts/repositories/services, its build- or instantiation history via `instantiated_by`, and human-readable `metadata`. Using fully qualified identifiers with package ids, artifacts can reference other repositories and artifacts in the cloud map, enabling it to be used like a package manager to resolve the dependencies and components needed to deploy an application.

### Types

The `types` section is a catalog of TOSCA type definitions referenced by artifacts and services. Each entry has a `kind` (`component`, `artifact`, `capability`, or `facet`), an optional list of `extends` parent types, and metadata. Types are referenced by artifacts (via `instantiates`) and by other types (via `extends`) using fully-qualified names of the form `<TypeName>@<package_id>`.

### Services and Instantiations

The `services` section lists deployed service instances reachable at a URL (with endpoints, connections, and policies), and the `instantiations` section records build, deploy, or attestation events that produced specific artifacts or services. Both sections cross-reference artifacts via `instantiated_by` / `instantiated` so the graph of "what built/deployed what" can be traversed.

(cloudmap-analyses)=

### Analyses

A record's `metadata.discovery.sources` says where its fields came from. Each {ref}`analyzer <Analyzer>` that wrote the record has an entry, keyed by the analyzer's URL. The entry's `applied` lists the keys the analysis applied, as paths into the record, such as `metadata/title`:

- A bare key is one the record didn't have.
- A key with a value is one the analysis replaced or deleted. The value is what the record had, which can be `null`.

A list, or a field such as a repository's `branches`, is one key. In a key, `~1` stands for `/` and `~0` for `~`.

This artifact for an ensemble file is from an analysis of its repository. Unfurl's built-in `UnfurlAnalyzer` added each of its keys:

```{literalinclude} examples/cloudmap-analysis.yaml
:language: yaml
```

The entry's `type` names the analyzer's type, `cloudmap.artifacts.CloudMapAnalyzer` unless the analyzer declares another. Its `version` is the analyzer's version: for an analyzer built into Unfurl, the Unfurl release. Unfurl sets `last_changed` and `type` only when the analysis changes the record, so analyzing an unchanged record with a newer analyzer leaves them as they were.

An entry without `applied` is a plain source: a URL that explains the record, such as the pull request behind a manual edit. Its value can be `null`, or have a `description`. Unfurl doesn't change plain sources.

When an analyzer analyzes a record again, its new analysis replaces its earlier one. Unfurl undoes what the earlier analysis applied and the new one doesn't:

- It removes a bare key.
- It gives a key with a value that value back.

An analysis also replaces the analyses of any analyzer that shares one of its `scopes`. Unfurl leaves the keys of other analyzers alone. So if your project lacks an analyzer, the keys that analyzer applied stay.

An analyzer adds the keys a record doesn't have. It changes only the keys that its own analyses or the analyses it replaces applied. It also changes keys nobody applied that still have their default value. A key another analysis applied, or a person set, keeps its value. An analyzer that writes the same value as another analysis lists the key too. Unfurl undoes a key only when no remaining analysis lists it.

When you change a record through Unfurl or a cloud map server, Unfurl removes the keys you change from every `applied` list, so analysis leaves them alone. When you edit the cloud map file by hand, remove the keys you change from the `applied` lists yourself.

An analyzer can delete a record that its analysis created. It can also delete a record whose only entry with `applied` is its own, if that entry lists every field the record has. So when you add or change a field of a record, an analyzer no longer deletes the record. An analyzer can't delete a record that another analyzer's entry has keys in, or a record without any analysis, such as one you added. When `UnfurlAnalyzer` analyzes a TOSCA file again, it deletes the types whose `source` is that file and that it doesn't record this time. For a type library, those are the types the file no longer defines. For a blueprint, they are the types it defines that are no longer its root type or one of its dependencies. A type that another analyzer also applied keys to stays.

## Future directions

Could cloud maps evolve into a package manager for the cloud? See <https://github.com/onecommons/cloudmap/blob/main/README.md> for more on our vision.
