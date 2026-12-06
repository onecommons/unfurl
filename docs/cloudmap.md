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

If repository host is remote, the import option will also pull the latest upstream changes into local git clones if the ``clone_root`` option is specified.

Import updates the cloudmap in a local branch, so you have manually merge those changed upstream if desired or use `unfurl cloudmap sync` described below.

``unfurl cloudmap analyze URL`` adds the records analyzing ``URL`` produces: a git repository, a ``pkg:`` package URL, a container image or a service URL. It skips a URL already in the cloud map, unless you give ``--analyze yes``: then Unfurl analyzes the URL again. Each URL in a record's ``metadata.discovery.sources`` lists, under ``instantiated_by``, the analyzers that produced the record from it. If an analyzer that ran no longer produces the record, Unfurl removes that analyzer from the URL's list. Unfurl removes the URL once the list is empty and the analysis neither read nor wrote the record. Unfurl keeps the record either way. An analyzer that failed, or that the project doesn't have, stays on the list.

### Update a repository host with a cloud map

You can update a gitlab or unfurl cloud instance with latest in the cloud map using the {cli}`unfurl cloudmap export<unfurl-cloudmap-export>` command.

For each matching repository in the cloudmap, a new project will be created if missing or existing project metadata will be updated. Then local git clones of the projects will be use to merge and push git changes to the host. The ``--force`` flag can be used to force push changes instead of merging.

For example: `unfurl cloudmap export my_gitlab --namespace my_group`

### Syncing

The {cli}`unfurl cloudmap sync<unfurl-cloudmap-sync>` command synchronizes the cloud map with the given the repository host.  It imports the latest changes from the host, merges those changes into the main branch of the cloud map, and then exports the cloud map back to the host. The specific steps taken are as follows:

1. Update the host branch with the latest from the repository host. A host with `canonical_url` set uses a branch named "hosts/{host_name}". Other hosts use "main" itself, unless you set the host's `host_branch`.

2. Merge the host branch into "main".  If a conflict is detected, the command abort with a merge error in the cloud map repository.

For example, if a repository branch or tags was changed in both branches there will be a merge conflict. If so, manually merge the changes in the local git clones (they will be recorded on the remote branch), sync them with the cloud map, then re-run this command.

3. Update the repository host with any changes it needs to match the cloud map.

Unless the host is configured to use the main branch itself, `unfurl cloudmap sync` needs `--commit`: the import is committed to the host branch before "main" is checked out.

The user is responsible for pushing any changes to the upstream cloud map repository, for example:

`cd cloudmap; git --push origin main`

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

### Remove orphaned dependencies

Unfurl marks each record an analysis creates with `dependent: true` in its `metadata.discovery`. It doesn't mark the record of the URL you asked to analyze, or records that exist on their own, such as container images. Re-analyzing never removes a record. To remove the marked records nothing leads to any more:

`unfurl cloudmap gc --commit`

`gc` keeps a marked record while an unmarked record leads to it, directly or through other records. One record leads to another when one of its values names that record, or names a URL whose analysis produced that record. With `--dryrun`, `gc` lists the records instead of removing them.

It works on the local clone of the cloud map's repository, which it first fast-forwards from its remote, and refuses to run if the clone has uncommitted changes, can't be fast-forwarded, or has records git-sync rejected. The commit isn't pushed: push it yourself, and a cloud map server picks it up when it next pulls. Records written to a server without `--commit` aren't in the repository yet, so a record they refer to can be removed: commit them first with `unfurl cloudmap commit`.

To keep a record, delete its `dependent` mark. Any change Unfurl writes to the record outside analysis also clears the mark.

### Search a cloud map

The {cli}`unfurl cloudmap search<unfurl-cloudmap-search>` command prints the records that match every option given. `--kind` limits it to one section, and `--type` to records of a type or of any type that extends it. `--filter` tests a value at a JSON Pointer path, and each `--any` takes a comma-separated list of filters, at least one of which has to match. By default each record is printed with what it references; `--output json` or `--output yaml` prints the records themselves. The search reads the cloud map you name with `--cloudmap` (default `cloudmap`), on its server if it has one.

The searches below are the ones Unfurl Cloud's interface makes.

Two filter operators compare type names through the types' `extends`: `PATH<:TYPE` matches a value that is `TYPE` or one of its subtypes, and `PATH:>TYPE` one that is `TYPE` or one of its supertypes. `TYPE` can be a JSON array of names, meaning any of them. `--type` doesn't apply to the `types` section, whose records have no `type`: there, `/name<:TYPE` selects a type and the types that extend it.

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

The `contains` section of a repository non-exhaustively lists that files and directories in the repository that are useful for characterizing the repository and integrating it with the other resources in the cloud map. Each entry maps a path within the repository (optionally followed by a `#<fragment>` to identify a sub-element of the file) to one or more type identifiers. Unfurl looks for files of interest when synchronizing repositories with the cloud map but entries can also be added manually. Typical examples are a `Dockerfile` used to build a container image or an `ensemble-template.yaml` that contains a cloud blueprint for deployment. Each entry in `contains` may reference an `artifact` (see below) whose URL is derived from the repository URL and the path (e.g.`ensemble-template.yaml#spec/service_template` becomes `git://.../mediawiki.git#:ensemble-template.yaml%23spec/service_template`).

### Artifacts

Most code isn't used directly, instead there is a build or packaging process to create the artifact (for example, an executable binary, a software package, or a container image) that is actually used when an application is deployed; the `artifacts` section of a cloud map lists artifacts. Artifact keys are package URLs (PURLs) for published artifacts (e.g. `pkg:oci/...`, `pkg:npm/...`) or `git://` URLs for files within a repository.

Each artifact can describe what it `instantiates` (the types or components it embodies), its build- or run-time `dependencies`, its `references` to other artifacts/repositories/services, its build- or instantiation history via `instantiated_by`, and human-readable `metadata`. Using fully qualified identifiers with package ids, artifacts can reference other repositories and artifacts in the cloud map, enabling it to be used like a package manager to resolve the dependencies and components needed to deploy an application.

### Types

The `types` section is a catalog of TOSCA type definitions referenced by artifacts and services. Each entry has a `kind` (`component`, `artifact`, `capability`, or `facet`), an optional list of `extends` parent types, and metadata. Types are referenced by artifacts (via `instantiates`) and by other types (via `extends`) using fully-qualified names of the form `<TypeName>@<package_id>`.

### Services and Instantiations

The `services` section lists deployed service instances reachable at a URL (with endpoints, connections, and policies), and the `instantiations` section records build, deploy, or attestation events that produced specific artifacts or services. Both sections cross-reference artifacts via `instantiated_by` / `instantiated` so the graph of "what built/deployed what" can be traversed.

## Future directions

Could cloud maps evolve into a package manager for the cloud? See <https://github.com/onecommons/cloudmap/blob/main/README.md> for more on our vision.
