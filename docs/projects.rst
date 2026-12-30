===============
Unfurl Projects
===============

.. contents::
   :local:
   :depth: 1

Introduction
============

Unfurl uses project to manage your deployments and blueprints -- for a high-level view, see the this `oveview<Step 1: Create an Unfurl Project>`.

An Unfurl project is a directory containing an `unfurl.yaml` file.
Project can contain the following:

- blueprints: ensemble-template.yaml and

- ensembles: representation of a deployment

- `environments` (defined in `unfurl.yaml`)

- `git repositories`

- an `execution runtime`

Project files
=============

Unfurl relies on a few file naming conventions to define a project:

* `unfurl.yaml` is a project's main configuration file and is used as a marker to indicate that a directory contains an Unfurl project.
* Each ensemble lives its own directory. The default name for its manifest file is `ensemble.yaml`.
* ``ensemble-template.yaml`` defines the blueprint that is shared across ensembles in this project. It contains or includes the TOSCA service template.

The :cli:`unfurl init<unfurl-init>` command uses a `project skeletons` to generate the project's initial files. Other files may be included via `YAML merge directives` declared in those core files. For example, after running ``unfurl init --mono`` the new project's directory structure will look like this:

| ├── .git
| │   └── info/exclude
| │   └── ... (other git stuff)
| ├── .gitignore
| ├── .gitattributes
| ├── unfurl.yaml
| ├── secrets
| │   └── secrets.yaml
| ├── local
| │   └── unfurl.yaml
| ├── .unfurl-local-template.yaml
| ├── ensemble-template.yaml
| ├── service_template.py
| ├── ensemble
| │   └── ensemble.yaml

In the folder structure above:

- ``unfurl.yaml`` is the Unfurl project configuration file.
- ``local/unfurl.yaml`` is included by the parent ``unfurl.yaml``
- Any files in``local`` is excluded from the git repository
  and is where you'll put local or private settings you don't want to commit.
- Any files in ``secrets`` is automatically encrypted before committed.
- ``secrets/secrets.yaml`` is included by ``unfurl.yaml``.
- ``.unfurl-local-template.yaml`` is the template used generate a new ``local/unfurl.yaml`` when the project is cloned.
- ``ensemble-template.yaml`` is a template that is shared across ensembles in this project.
- ``service_template.py`` is included by ``ensemble-template.yaml`` and allows you to also declare your TOSCA as Python code
- ``ensemble`` is the folder that contains the default ensemble
  (use the ``--empty`` flag to skip creating this).
- ``ensemble/ensemble.yaml`` is the manifest file for this ensemble where the directory name is the name of the ensemble (defaults to "ensemble").
- Nested repository folders (like ``ensemble`` unless ``--mono`` flag was used) are listed in ``.git/info/exclude``

In addition, when a job runs it will add files to the ``ensemble`` folder -- see `Generated Files`.

Git Repositories
================

Unfurl can create one or more git repositories when creating a project. Unfurl provides flexibility on how to map this layout to git repositories, supporting both "monorepo" and "polyrepo" arrangements. A project can also manage git repositories declared in a blueprint or
environment -- see `Repositories` for more information.

We can refer to git repositories by their contents:

Blueprint Repository
----------------------

A repository that contains specification files (e.g. ensemble-template.yaml) but no ensembles. Created using ``unfurl init --empty``.

Ensemble Repository
---------------------

A repository containing an ensemble and its deployment state but not its blueprint -- the blueprint is imported from a separate blueprint repository.

By default, :cli:`unfurl init<unfurl-init>` creates a blueprint repository and an ensemble repository nested inside it (but the ``--empty``, ``--mono``, ``--existing``, ``--submodule``, ``--ensemble-branch``, and ``--shared-repository`` options all modify this behavior).  This allows a project's blueprints and deployments to have separate histories and access control.

Ensemble branches
-----------------

Use ``unfurl init --ensemble-branch`` or ``unfurl clone --ensemble-branch`` to create the ensemble on its own branch of the project's repository instead of in a separate repository. The branch shares no history with the project's other branches, so deploying doesn't add commits to them.

The branch is named after the ensemble's folder and recorded in ``unfurl.yaml``:

.. code-block:: yaml

  ensembles:
    - file: environments/aws/one/ensemble.yaml
      branch: environments/aws/one

The ensemble's folder is a git worktree. Push the ensemble's branch as well as the project's main branch: ``unfurl git push origin HEAD``, run in the project's folder, pushes both, and the branch of every other ensemble that's checked out. A job's ``--push`` option pushes only the ensemble's branch, and warns if the project has commits to push. Cloning the project then checks out its default ensemble. Unfurl checks out the others the first time you name one in a command, for example ``unfurl plan environments/aws/one``.

To clone one ensemble into another project, name its branch and a folder:

.. code-block:: shell

  unfurl clone https://example.com/project.git#environments/aws/one: one

If you leave out the folder, Unfurl uses the last part of the branch's name. Unfurl clones the blueprint too when it loads the ensemble. To read the ensemble's secrets, the new project needs the original project's vault password.

These ensembles use the project's vault password. If the project doesn't have one, Unfurl generates one for the ensemble and saves it in ``local/unfurl.yaml`` in the ensemble's folder. Git ignores that file, so copy it to any other clone that needs to read the ensemble's secrets.

.. important::

  Git hosts control read access by repository, not by branch. Once you push an ensemble's branch, anyone who can read the project's repository can read the ensemble's settings, status and job history, and anyone with the project's vault password can read its secrets. If the blueprint is public or shared more widely than its deployments, keep the ensemble in a separate repository.

If you move the project's folder, run ``git worktree repair`` in it with the path of each ensemble's folder.

Existing repository
-------------------

Use ``unfurl clone --existing`` to create an ensemble in the repository that the project is already in. The ensemble uses the project's vault password. If the project doesn't have one, Unfurl generates one for the ensemble and saves it in ``local/unfurl.yaml`` in the ensemble's folder. With ``--mono``, Unfurl saves it in the project's ``local/unfurl.yaml`` instead. Git ignores both files. When you clone the project, set the password with ``--var VAULT_PASSWORD``, or set the ``UNFURL_VAULT_<VAULTID>_PASSWORD`` environment variable whenever you run Unfurl.

Delete an ensemble
------------------

``unfurl delete environments/aws/one`` deletes an ensemble from its project. It doesn't delete the resources that the ensemble deployed: run :cli:`unfurl teardown<unfurl-teardown>` first. If the ensemble's status lists resources that weren't deleted, the command stops, unless you use ``--force``.

It removes the ensemble from the ``ensembles`` section of ``unfurl.yaml`` and ``local/unfurl.yaml``, and its repository from ``localRepositories`` if nothing else in the project uses it. What else it deletes depends on where the ensemble is:

.. list-table::
   :header-rows: 1

   * - Where the ensemble is
     - What is deleted
   * - The project's repository (``--existing`` or ``--mono``)
     - The files in its folder that git tracks, in the same commit.
   * - Its own branch (``--ensemble-branch``)
     - The local branch and its worktree. A ``deleted/<branch>`` tag keeps the history, unless you use ``--no-tag``. The command prints how to restore the ensemble from it.
   * - Its own repository
     - Nothing. Delete the repository's folder yourself.

The command stops if the ensemble or ``unfurl.yaml`` has uncommitted changes. It leaves files that git ignores, such as the ensemble's ``local/unfurl.yaml``, because that can be the only copy of its vault password.

Add ``--push`` to push the commit and the tag, and delete the ensemble's branch from the remote.

Mono Repository
---------------

Project blueprints and one or more ensembles all in one git repository.  Use ``unfurl init --mono`` to create one.

Environment repositories
-------------------------

You can create a repository that contains all the ensembles deployed into a particular environment, even if the ensembles are created in different projects. This let's you keep all the changes to a particular cloud provider account or workspace in one repository. See `Shared Environments` below.

Embedded projects
-----------------

Unfurl projects don't need to be live in a stand-alone git repository, they can be in any directory in a git repository. Unfurl commands will search for the nearest `unfurl.yaml` file or ``.unfurl`` or ``_unfurl`` directories (set the ``UNFURL_SEARCH_ROOT`` environment variable to set the ancestor directory where the search stops.)

This allows you to place an application's blueprint in an application's code repository. For example, if you already have a git repository containing your application's code, this command:

.. code-block:: shell

    unfurl init --existing --empty

will commit an Unfurl project at ``_unfurl`` (the default project name if not specified) in the git repository that the current directory is located in.

Managing Git Repositories
-------------------------

Unfurl can automatically commit any changes to the project to one or more git repositories.

:cli:`unfurl git-status<unfurl-git-status>` will show the location and git status of each repository the project manages.

:cli:`unfurl git<unfurl-git>` ``<git command line>`` will run the given git command on each repository the project manages, including each ensemble on its own branch that's checked out, so you can run ``unfurl git push`` after you set up the remotes. Or you can use the ``--push`` option with Unfurl's :cli:`deploy<unfurl-deploy-commands>` commands to have Unfurl automatically push any committed after the job finishes.

When a git repository is cloned inside of a project, that repository's directory will be added to ``.git/info/exclude`` of the project's repository (instead of ``.gitignore`` because we don't want this exclusion committed).

Environments
============

**Environments** are used to create isolated contexts that deployment process runs in. For example, you might create different context for different projects or different deployment environments such as **production** or **staging**.

Ensembles are meant to be self-contained and independent of their environment with any environment-dependent values and settings placed in the Ensemble's environment.
The goal is for ensembles to be reproducible and location-independent while Unfurl projects manage the local environment and dependencies.

Projects can also associate ensembles with a named environment (using the ``environment`` field in the ``ensembles`` section of `unfurl.yaml`).

Default environments
--------------------

When creating a new project, the ``--use-environment`` option will set the ``default_environment`` field in the project's `unfurl.yaml`. This environment is used when deploying if the ensemble doesn't have an environment specified in its configuration or on the command line.

When creating a new ensemble, ``--use-environment`` will set the ensemble's environment (in the project's unfurl.yaml's ``ensembles`` section).

.. tip::

  You can add an new environment to an existing project with the ``init`` command using ``--use-environment`` to set the environment's name and ``--existing`` and ``--empty`` flags to suppress creating a new ensemble. For example:

  .. code-block:: shell

      unfurl init --use-environment aws-staging --existing --empty --skeleton aws

  This adds a new environment named ``aws-staging`` to an existing project using the AWS skeleton (which adds common AWS environment variables to the environment).


Shared Environments
-------------------

You can create a shared environment that is used by multiple projects. Ensembles associated with a shared environment can be inside one project but managed by another project. This enables scenarios where one project (and git repository) contains a history of all the resources created in a particular cloud account but separate projects can manage each application deployed into that account.

To create shared environment create an project using the ``--shared-environment`` option, for example:

.. code-block:: shell

    unfurl init --as-shared-environment aws-staging --skeleton aws

Then any ensemble that uses that environment across projects will be added to this ```aws-staging`` project.

For example:

.. code-block:: shell

    unfurl init --use-environment aws-staging --mono my_app_project staging

This creates a new ensemble named "staging" in a project named "my_app_project" and sets to deploy into the environment you specified with ``--use-environment`` option.

Because ``aws-staging`` was created as a shared environment, the ensemble will be added to the "aws-staging" project's repository even though it is managed by "my_app_project". We used the ``--mono`` option so the ensemble add in the same git repository as the ``aws-staging`` project.

The `unfurl home` project coordinates between projects so both projects need to use the same unfurl home.

Inheritance and precedence
--------------------------

A Unfurl project can set environment defaults in the ``defaults`` section of ``environments``.

An ensemble can also declare what properties and values it is expecting in its environment along with defaults values in the ``environment`` section of its `manifest<ensemble_yaml>`.

The following search order is applied when searching for settings and objects in the ensemble's environment:

1. The named environment in the current project.
2. The named environment in the environment's `default project<Shared Environments>` if set, or in the `ensemble repository`'s project if present.
3. The named environment in the home project.
4. defaults in the current project
5. defaults in the environment's `default project<Shared Environments>` if set, or in the `ensemble repository`'s project if present.
6. defaults in home projects
7. ``environment`` section in the ensemble's manifest

Environment Sections
--------------------

Environments can contain the following `sections<environment_schema>` and keys:

variables
+++++++++

Specifies the runtime's environment variables to set or copy from the current environment. See `Environment Variables` for syntax.

.. _environment_inputs:

inputs
++++++

Overrides the :std:ref:`inputs` declared in an ensemble's ``spec``. See `Topology Inputs` for more information.

locals
++++++

Locals are properties specific to the local environment (e.g. proxy settings) and are accessed through the `local` expression function.

secrets
+++++++

Secrets are like locals except they are marked :std:ref:`sensitive` and redacted or encrypted when necessary. They are accessed through the `secret` expression function. See :std:ref:`Secrets` for more info.

Locals and secrets:

A map of names and values of locals or secrets with one reserved name:

:``schema``: a JSON schema ``properties`` object describing the schema for the map. If missing, validation of the attributes will be skipped.

repositories
++++++++++++

You can specify repositories using TOSCA's `tosca_repositories` syntax in the environment so ensemble can reference a repository by name to specify its location.  Repositories can be aliased in the same manner as described in :std:ref:`connections`.

imports
+++++++

You can include TOSCA's `tosca_imports` statements in the environment and those TOSCA templates will be imported into the ensemble's service template.

connections
+++++++++++

A map of `connection templates<Connections>`. Connection templates are TOSCA relationship templates that represent connections to cloud providers and other online services.
The properties for each connection type match the environments variables commonly associated with each cloud provider. You can directly set the properties here or set the corresponding environments variables. If directly set here, their corresponding environments variable will be set when executing a job.

`Connection templates<Connections>` can be aliased by setting its value to the name of another connection template. If the name uses the form "<env_name>:<connection_name>" then it will be set to "connection_name" in the environment "env_name".

When environments are merged, you can delete the inherited connection by setting its key to null in the overriding environment.

instances
+++++++++

A map of node templates that customize the defaults an ensemble imports. If an ensemble imports a template with the ``default`` directive, an instance here with the same name replaces it, unless the ensemble declares a template with that name itself. Unfurl ignores the other instances when it runs a job.

For example, this sets annotations on the Ingress of every app in the environment that uses the default Ingress controller in the ``std`` repository:

.. code-block:: YAML

  environments:
    production:
      repositories:
        std:
          url: https://unfurl.cloud/onecommons/std.git
      imports:
        - file: k8s.py
          repository: std
          namespace_prefix: k8s
      instances:
        k8sDefaultIngressController:
          type: k8s.KubernetesIngressController
          properties:
            annotations:
              cert-manager.io/cluster-issuer: letsencrypt

The instance's type must be the default template's type or derived from it. Otherwise the ensemble doesn't load.

external
++++++++

This specifies instances and connections that will be imported from external ensembles. See `External ensembles`.

deployment_blueprint
++++++++++++++++++++

Name of the deployment blueprint the ensemble should use. For example, see this `example<deployment_blueprint_example>`.

cloudmaps
+++++++++

You can configure the cloud map location and repository hosts used for synchronize in the environments section of `unfurl.yaml`. See `Configuration`.

.. _prompt_ai_settings:

ai
++

The ``ai`` section sets how Unfurl runs `prompt operations<prompt_artifact>` in this environment.
Put it in an environment in `unfurl.yaml`, or in your home project's `unfurl.yaml`:

.. code-block:: YAML

  environments:
    defaults:
      ai:
        executor: [api:anthropic, claude]
        max_access: read
        providers:
          api:anthropic: {model: claude-opus-5-5}
          api:ollama: {model: llama3.3, api_base: "http://gpu-box:11434"}
          claude: {extra_flags: ["--model", "opus"]}

It has four keys:

:executor: How to run prompts. It takes the same values as ``--prompt-executor``: ``agent``, ``caller``, or a provider followed by its arguments, like ``claude --model opus``.
  It also takes a list of providers, like ``[api:anthropic, claude]``.
  Unfurl tries them in that order. See `Choosing who runs a prompt`.
:max_access: The most a prompt's agent may do: ``none``, ``read``, ``write`` or ``full``.
  See `Prompt access`.
:approve_jobs: Where you approve the jobs that a chat plans with ``unfurl ai mcp``:

  * ``terminal`` (default): In a terminal, with ``unfurl job approve``. The chat can plan a job but can't start it. See `Approve jobs in a terminal`.
  * ``chat``: In the chat. Unfurl can't check that you did, so set your chat app to ask before every ``run_job`` call. It only has an effect in some files: see `Approve jobs in the chat`.

  It doesn't affect jobs that you, a script or an agent with a shell start with commands such as ``unfurl deploy``.
:providers: Settings for each provider, by name. See `Provider settings`.

Unfurl reports a value of the wrong type when it loads `unfurl.yaml`, and ignores keys it doesn't know.
It also reports an unknown setting for an ``api:`` provider.
It reports an unknown provider in ``executor`` when a job starts, and the job doesn't run.
The `schema<environment_schema>` lists every key.

Unfurl reads ``ai`` from the environment in `unfurl.yaml`, merged over ``defaults`` and over your home project's settings.
It ignores an ``ai`` section in the ensemble's own ``environment``.
A more specific environment overrides individual settings of a provider.
For example, a named environment can set ``api:anthropic``'s ``model`` and keep the ``api_base`` from ``defaults``.
``executor``, ``extra_flags``, ``packages`` and a ``command`` list replace the ones they override instead of adding to them.
So a named environment's ``executor: [codex]`` replaces an ``executor`` list in ``defaults``.
``approve_jobs`` is an exception: if any file sets it to ``terminal`` for the environment, ``chat`` in another file has no effect.

The command line wins over these settings:

* ``--prompt-executor`` or ``UNFURL_PROMPT_EXECUTOR`` replaces ``executor``.
* If ``UNFURL_PROMPT_MAX_ACCESS`` is set too, the lower of it and ``max_access`` applies.
* A provider's settings from ``--prompt-executor``, like ``model=``, win over its entry in ``providers``.

Provider settings
~~~~~~~~~~~~~~~~~

An ``api:`` provider's entry takes these settings:

  :model: The model to call.
          ``api:anthropic`` uses ``claude-opus-5-5`` and ``api:openai`` uses ``gpt-5.5`` unless you name another.
          Other providers have no built-in model, so the task fails if nothing names one.
  :api_base: The URL to send requests to.
  :client_args: A map of options for the provider's client library.
  :packages: The Python packages the provider needs besides ``any-llm-sdk``, as ``pip install`` arguments,
             like ``["any-llm-sdk[ollama]"]``.
             Unfurl doesn't install them; it names them in the ``pip install`` command it reports.
             Unfurl ignores this setting for ``api:anthropic`` and ``api:openai``.
             Without it, the command for a provider's missing packages is any-llm's suggestion,
             like ``pip install 'any-llm-sdk[ollama]'``.

Unfurl looks for the model in this order:
the ``model=`` setting in ``--prompt-executor``, the ``model`` in the provider's entry, then the built-in model.
An ``api_base=`` setting in ``--prompt-executor`` wins over the entry's ``api_base`` in the same way.
See `Calling a model's API` for how Unfurl calls an API.

An agent CLI's entry, like ``claude``'s, takes these settings:

  :command: The command to run, as a command template. See `Adding a provider`.
            Without it, Unfurl uses its built-in command for ``claude``, ``codex`` and ``agy``.
  :extra_flags: A list of arguments to add to the provider's command, after the ``--prompt-executor`` arguments.
                To choose a CLI's model, add its model flag here, like ``["--model", "opus"]``.
  :response_format: How Unfurl reads the provider's response: ``envelope``, ``last_message`` or ``json``.
                    See `Adding a provider`.

Adding a provider
~~~~~~~~~~~~~~~~~

To run another agent CLI, give it a ``command`` in ``providers`` and list it in ``executor``.
The ``command`` is a command template: a Jinja2 string or list that evaluates to a command line.
In the template, ``implementation`` is the prompt's artifact, and these properties are useful:

  :implementation.input: The preamble and the prompt, with the schema instruction added.
  :implementation.response_schema_json: The schema for the agent's answer, ``outputs`` or ``error``, as a JSON string, or null if the operation declares no outputs.
  :implementation.response_schema_file: A file in the task's folder that holds that schema, or null.
  :implementation.outputs_schema_json: The schema for the outputs alone, as a JSON string, or null.
  :implementation.last_message_file: A file in the task's folder for the agent to write its answer to.
  :implementation.access_flags: A map from provider name to the flags for the prompt's ``access``. It's empty for a provider you add.
  :implementation.effort_flags: A map from provider name to the flags for ``effort``. It's empty for a provider you add.
  :implementation.extra_args: A map from provider name to a list: the arguments from ``--prompt-executor`` for that provider,
                              then its ``extra_flags``.

Add ``| list`` to a list-valued property, like ``implementation.extra_args['my-agent'] | list``, before you join it to another list.
Unfurl sends the prompt to the command on standard input.
``response_format`` tells Unfurl where to find the answer:

  :json: (*Default* for a provider you add) The command's standard output is the outputs object.
  :envelope: The command's standard output is a JSON object with the answer in ``structured_output``, ``result`` or ``response``.
  :last_message: The command writes the answer to ``implementation.last_message_file``.

This provider runs a program that prints the outputs object:

.. code-block:: YAML

  environments:
    defaults:
      ai:
        executor: [my-agent]
        providers:
          my-agent:
            command: "{{ ['my-agent', '--schema', implementation.response_schema_file] + (implementation.extra_args['my-agent'] | list) }}"
            response_format: json

Unfurl has no ``access`` flags for a provider it doesn't know, so your command must limit the agent itself.
Under a cap below ``full``, a prompt can't run on a provider you add. See `Prompt access`.

With ``executor: caller``, ``unfurl deploy`` hands each prompt out as a step:

.. code-block:: text

  $ unfurl deploy --approve
  Job A6C19rq50000 completed in 0.420s: pending. 1 tasks (0 changed, 0 ok, 0 failed, 0 blocked, 1 waiting, 0 unknown, 0 skipped):
  ...
  1 step is waiting for a result:
    configure on calculator, prompt step yvmdcqil:
      What is 17 multiplied by 23?
      Result: --step-result yvmdcqil='{"outputs": {"product": 0}}'
  To report a result, rerun the command that handed out the step, with the same ensemble and options, and add its --step-result.

The rerun needs no ``--prompt-executor caller``, because the setting still applies:

.. code-block:: text

  $ unfurl deploy --approve --step-result 'yvmdcqil={"outputs": {"product": 391}}'
  Job A6C19rxL0000 completed in 1.048s: ok. 1 tasks (1 changed, 1 ok, 0 failed, 0 blocked, 0 unknown, 0 skipped):

Set up a provider
~~~~~~~~~~~~~~~~~

Run ``unfurl ai providers set`` to set a provider up for a project.
Give it the provider and its settings as ``KEY=VALUE``:

.. code-block:: text

  $ unfurl ai providers set api:anthropic model=claude-opus-5-5 --executor first
  Wrote api:anthropic's settings to local/unfurl.yaml, in the defaults environment:
    model: claude-opus-5-5
    executor: api:anthropic, claude, codex, agy
  Its Python packages are already installed.
  Run `unfurl ai providers` to check the setup.

The command does these things:

* It writes the settings into the provider's entry in ``providers``, keeping the entry's other settings and the rest of the file.
* It writes to ``local/unfurl.yaml``, which isn't committed, because which providers work depends on the machine.
  ``--shared`` writes to the project's `unfurl.yaml` instead.
  If the project doesn't include a ``local/unfurl.yaml``, the command fails and suggests ``--shared``.
* It changes the project you run it in. Outside a project, name one with ``--ensemble``.
* It writes to the ``defaults`` environment. ``--use-environment NAME`` writes to another one.
* ``--executor first``, ``only`` or ``last`` also puts the provider in ``executor``: at the front, as the only provider, or at the end.
  If the file has no ``executor`` list yet, the command starts from the order that applies now.
* For an ``api:`` provider, it installs ``any-llm-sdk`` and the provider's ``packages``, unless they're already installed.
  It uses ``pipenv`` if the Python environment Unfurl runs in has a ``Pipfile`` beside it, and ``pip`` otherwise.
  ``--no-install`` skips this.
  On Python 3.10 the command refuses an ``api:`` provider, because ``api:`` providers need Python 3.11 or later.
* For an agent CLI, it installs nothing. If the CLI's command isn't on the ``PATH``, it warns you.

A value can be YAML, like ``extra_flags='[--model, opus]'``.
The command checks the settings before it writes anything, and writes nothing if one is wrong.
It refuses a setting that looks like a key or a password, and an ``api_base`` with a user name or password in it.
Keep keys in the environment or the project's secrets.
``--dryrun`` shows what the command would write and install, and changes nothing.
If installing fails, the command says that it saved the settings and exits with 1.

Check your setup
~~~~~~~~~~~~~~~~

Run ``unfurl ai providers`` in a project to see which providers its prompts can use.
Outside a project, it shows what your home project sets up.
It shows the ``executor`` and ``max_access`` that apply and where each comes from.
It names the provider a prompt with ``access: none`` runs with, and the agent CLI a prompt that needs tools runs with.
For each provider it says whether the provider is available, and why not.
It shows an agent CLI's location, or an API provider's model and key variable.
It never shows a key's value.

.. code-block:: text

  $ unfurl ai providers
  Environment: defaults
  Executor: api:anthropic, codex (from ai.executor)
  Max access: read (from ai.max_access)
  A prompt with access none runs with: codex
  A prompt that needs tools runs with: codex

  codex          agent CLI  available    /opt/homebrew/bin/codex
  api:anthropic  API        unavailable  api:anthropic needs ANTHROPIC_API_KEY set in the environment
  api:openai     API        unavailable  api:openai needs OPENAI_API_KEY set in the environment

Unfurl looks for an agent CLI on the ``PATH`` a task runs it with, so it finds the tools the project installs.
It reads keys from the environment a task gets: your environment, with this environment's ``variables`` rules and its connections applied.
It doesn't see a key that only an operation's ``environment`` sets, or a connection that only an operation's node uses.

Run ``unfurl ai check`` to send a small prompt through the provider a prompt with ``access: none`` runs with.
Name a provider to check that one instead: ``unfurl ai check api:anthropic``.
The prompt runs as a job's prompt operation does, and Unfurl saves nothing.
It makes a real call, which an API provider may bill.
If the prompt fails, the command exits with 1 and shows why:

.. code-block:: text

  $ unfurl ai check api:anthropic
  Provider: none available
  Time: 1.1s
  Failed: api:anthropic needs ANTHROPIC_API_KEY set in the environment

With ``executor: caller`` there's nothing to call, so ``unfurl ai check`` needs a provider name.

Help an AI agent work in this project
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``unfurl init`` writes an ``AGENTS.md`` file in a new project.
AI agents that work in the project read it: Claude Code, Codex and others.
It tells an agent where things are, the commands that check its work, and the rules to follow before it deploys.
It points to commands instead of listing ensembles, so it doesn't go stale.
After ``unfurl init`` writes it, the file is yours: add your project's notes at the end.
``unfurl init --no-agents-md`` skips it.
A skeleton can ship its own ``AGENTS.md.j2``; otherwise Unfurl uses its default.

This is the file for a project created with ``unfurl init --mono``:

.. literalinclude:: ./examples/agents-md.txt
   :language: markdown

``unfurl init`` doesn't write the file in your home project, or when it adds an ensemble to an existing project.
``unfurl clone`` doesn't write one either: a cloned project's files are its authors'.

For a project you already have, run ``unfurl ai agents.md``.
It writes ``AGENTS.md`` if the project has none.
If the project has one, the command leaves it alone and prints the new text, so you can merge what you want.
``--force`` replaces the file.

Claude Code reads ``AGENTS.md`` only when the project has no ``CLAUDE.md``.
If your project has a ``CLAUDE.md``, add a line with ``@AGENTS.md`` to it, so Claude Code reads both.
Older versions of Claude Code read only ``CLAUDE.md``.
``unfurl ai agents.md`` warns you when the project's ``CLAUDE.md`` doesn't import ``AGENTS.md``.

``unfurl ai agents.md --permissions CLIENT`` also adds the permission rules for running Unfurl to an agent's settings.
The rules come from the unfurl skill's ``references/permissions.md``.
The command adds the rules that are missing and removes none.

:claude: Adds the rules to the project's ``.claude/settings.json``, and creates it if needed.
  If ``env`` doesn't set ``UNFURL_PROMPT_EXECUTOR`` yet, the command sets it to ``caller``.
  Then prompt operations hand their prompts back to Claude Code as steps.
:codex: Adds the rules to the project's ``.codex/config.toml`` and ``.codex/rules/unfurl.rules``.
  Codex reads them only in a project you trust.
:agy: Prints the rules. Antigravity reads its settings from your home directory, so add them there yourself.

The unfurl skill teaches an AI agent to run Unfurl's commands, and ``AGENTS.md`` tells the agent to use it.
Run ``unfurl ai skill install`` to install it for Claude Code in ``~/.claude/skills/unfurl``.
``--project`` installs it in the project's ``.claude/skills/unfurl`` instead, and ``--target DIR`` in the folder you name.
The command creates a symlink to the skill in the installed Unfurl, so the skill changes when you upgrade Unfurl.
``--copy`` copies the skill instead, and the copy stays as it is until you install again.
If the command can't create a symlink, as on Windows without the privilege to, it copies the skill and says so.
Each install replaces the link or copy that an earlier install made.

To find the user docs for the Unfurl you have installed, run ``unfurl ai docs``.
It prints the path of a folder that holds this documentation's pages as reStructuredText and Markdown files, with their examples.
``unfurl ai docs jobs`` prints the path of ``jobs.rst``.
The skill tells agents to read these files.
The folder leaves out the command reference: run ``unfurl COMMAND --help`` instead.

A chat app that can't run commands can't use the skill: see `Use a project from a chat app`.

budgets
+++++++

A map of `meter` to amount: the most of each meter a job in this environment may use.
When a job reaches a budget, Unfurl pauses the tasks that report that meter, and a rerun continues.
``--budget METER=AMOUNT`` replaces the amount for the meter it names.
See `Usage and budgets`.

.. code-block:: YAML

  environments:
    defaults:
      budgets:
        input_tokens: 200000
        cost_usd: 5

lfs_lock
++++++++

See `locking`.

defaultProject
++++++++++++++

A key whose value is either a project name or "SELF". Sets this environment as a `shared environment <Shared Environments>`.

External ensembles
==================

Ensembles from external Unfurl projects can be imported into an Unfurl environment, allowing ensembles in that environment to access external resources.

The ``external`` section of an environment lets you declare instances that are imported from external manifests. Instances listed here can be accessed in two ways:
either through the `external <external_func>` expression function or by declaring a node template with a `"select" node template directive<tosca.NodeTemplateDirective.select>`. If that node template declares a ``node_filter`` on the body of the template the filter is used to select a matching external instance. Otherwise the name of the template will be used to match the external instance.

A external ensemble declaration can have the following fields:

:connections: List of names of :std:ref:`connections` in the external ensemble to import.
:instance: (default: "*") The name of the instance within the ensemble to make available.
  If ``*`` all instances in the ensemble will be available.

:manifest: A map specifying the location of the manifest. It must contain a ``file`` key with the path to the ensemble and optionally either a ``repository`` key indicating the name of the repository where the file is located or a ``project`` key to indicate the project the ensemble is in.

:``schema``: If present, a JSON schema ``properties`` object that describes the schema for the instance's attributes. Schema validation only occurs when accessing the instance through the `external <external_func>` expression function

:uri: The `uri <URIs>` of the ensemble. If present and it doesn't match the retrieved ensemble's URI a validation error will occur.

:version: If present, a `version requirement <Version requirements>` to validate that the imported ensemble declared a compatible :tosca_spec:`template_version<_Toc50125480>` in its service templates's metadata section.

The Localhost Ensemble
----------------------

An external instance with the name ``localhost`` is treated specially. It is assumed to represent the machine Unfurl is currently executing on. This instance is accessed through the ``ORCHESTRATOR`` keyword in TOSCA.
The project skeleton for `unfurl home` includes a ``localhost`` ensemble in its environment defaults with this definition:

.. code-block:: yaml

    external:
      localhost:
        manifest:
          file: ensemble/ensemble.yaml
        instance: localhost

By adding it to environment defaults, any project using that `unfurl home` will automatically import the ``localhost`` ensemble.

Creating projects
==================

To create your first Unfurl project run :cli:`unfurl init<unfurl-init>`.

This will create a new project and commits it to new git repository unless the
``--render`` oe ``--existing`` flags are set. ``--render`` skips committing the project's files while ``--existing`` searches the current directory and its parents looking for the nearest existing git repository to commit the files to. (You can set the ``UNFURL_SEARCH_ROOT`` environment variable to set the directory where the search stops.)

:cli:`unfurl init<unfurl-init>` will also create an ensemble in the project (unless the ``--empty`` flag used).
Keeping the ensemble repository separate from the project repository is useful
if the resources the ensemble creates are transitory or if you want to restrict access to them. This polyrepo arrangement is the default for :cli:`unfurl init<unfurl-init>`. Use the ``--mono`` flag to add the ensemble to the project's git repository or use the ``--submodule`` flag to add the ensemble's git repository as a submodule of the project's git repository.
Using the ``--submodule`` option allows those repositories to be easily packaged and shared with the project repository but still maintain separate access control and git history for each ensemble.

Creating an ensemble in a new repository will add a ``vault_secrets`` secret with a generated password to ``local/unfurl.yaml`` and add a ``secrets/secrets.yaml`` file to the repository.  Or in any new project by setting the `VAULT_PASSWORD <Project Skeletons>` skeleton variable or the `vaultid <Project Skeletons>` skeleton variable. (If either are omitted, the missing vault password or id will be autogenerated.) Setting an emtpy vault id (``--var vaultid ""``) always disables creation of a vault password.

.. important::

  Store the vault password found in ``ensemble/local/unfurl.yaml`` in a safe place! This password is used to encrypt any sensitive data committed to repository, even if the project that contains the ensemble has a vault password too. See :doc:`secrets` for more information.

Project Skeletons
=================

New Unfurl projects and ensembles are created from a "project skeleton", which is a directory containing Jinja2 templates that are used to render the project files.

The :cli:`--skeleton<cmdoption-unfurl-init-skeleton>` option lets you specify an alternative to the default project skeleton. Unfurl includes several skeletons for the major cloud providers like AWS. You can see all the built-in project skeletons :unfurl_github_tree:`here <unfurl/skeletons>` or use an absolute path to specify your own.

You can pass skeleton variables to the skeleton Jinj2a templates using the :cli:`--var<cmdoption-unfurl-init-var>` option, like the example `below<vault_password_var>`.

The built-in project skeletons recognize the following skeleton variables:

.. list-table::

  * - ``api_version``
    - The version for the schema for Unfurl's `configuration files` (defaults to latest stable version).
  * - ``input_<input_name>``
    - Skeleton variables that start with ``input_`` will be including the ensemble as `Topology Inputs`.
  * - ``std``
    - Set to "true" to include the `Unfurl Cloud standard library <https://unfurl.cloud/onecommons/std>`_  repository.
  * - ``vaultid``
    - Set up the project to use Ansible Vault encryption and use the given vault id.
  * - ``VAULT_PASSWORD``
    - Set up the project to use Ansible Vault encryption and use the given password.
  * - ``serviceTemplate``
    - The rendered ``ensemble.yaml`` will include the given TOSCA service template.
  * - ``merge_directive``
    - Sets a merge directive value for local and secrets includes (e.g. "overlay")
  * - ``UNFURL_CLOUD_VARS_URL``
    - | When cloning a project hosted on `Unfurl Cloud`_. this will instruct Unfurl to download the project's CI variables as environment variables when loading the project.
      | The clone command generated by Unfurl Cloud project's clone instructions will include this skeleton variable.

Cloning projects and ensembles
==============================

Use the :cli:`unfurl clone<unfurl-clone>` command to clone projects and ensembles. Its syntax is:

.. code-block:: shell

    unfurl clone [options] <source> [<dest>]

where:

``<source>`` can be a git URL or local file path.
Git URLs can specify a particular file in the repository using an URL fragment like ``#:<path/to/file>`` or ``#<branch_or_tag>:<path/to/file>``.
You can also use a cloudmap url like ``cloudmap:<package_id>``, which will resolve to a git URL.

``<dest>`` is a file path. If ``<dest>`` already exists and is not inside an Unfurl project, clone will exit in error. If omitted, the destination name is derived from the source and created in the current directory.

Depending on the ``<source>``, use the clone command to accomplish one of the following:

Clone a project
---------------

If ``<source>`` points to a project, the project will be cloned.

If the source project is a blueprint project (i.e. it doesn't contain any ensembles) a new ensemble will also be created (`see below<Create a new ensemble from source>`) in the cloned project -- use the ``--empty`` option to skip creating the new ensemble.

The exception to this is when source is also a local file path and ``<dest>`` is an existing project, in that case the source project will just be registered with the destination project instead of cloned, and a new ensemble will be created (see below). Use an URL like ``file:path/to/project`` as the source to force cloning.

Clone an ensemble
-----------------

To clone a ensemble, set the ``<source>`` to the repository that the ensemble appears in.

If ``<dest>`` is an existing project, the ensemble's project will be cloned inside the existing project and the effective environment of an ensemble will be the merger of the environment of the ensemble's project and the outer project's, as described in :ref:`Inheritance and precedence` above.

If ``<dest>`` is empty the ensemble will be registered with the `unfurl home project<unfurl home>` (if present) and you can use the ``--use-environment`` option to specify which environment in the home project to to use.

Either scenario allows you to put local specific settings in a local or home project without having to modify the shared ensemble.

.. tip::

  Shared ensembles should configure a `remote lock<Locking>` to prevent simultaneous deployments.

Create a new project from a CSAR archive
----------------------------------------

* If ``<source>`` is a TOSCA Cloud Service Archive (CSAR) (a file path with a .csar or .zip extension) and ``<dest>`` isn't inside an existing project, a new Unfurl project will be created with the contents of the CSAR copied to the root of the project. A new ensemble will also created unless the ``--empty`` flag is used.

Create a new ensemble from source
----------------------------------

Clone can create a new ensemble when:

* ``<source>`` explicitly points to an ensemble template or a TOSCA service template, a new ensemble is created from the template.
* ``<source>`` explicitly points to an ensemble. A new ensemble is created from that source (just the "spec" section is copied, not the status and it will have new `uri<uris>`).
* ``<source>`` is a blueprint project (ie. a project that contains no ensembles but does have an ``ensemble-template.yaml`` file) and the ``--empty`` flag wasn't used.
* ``<source>`` is a TOSCA Cloud Service Archive (CSAR) (a file path with a .csar or .zip extension) and the ``--empty`` flag wasn't used.

If ``dest`` is omitted or doesn't exist, the project that ``<source>`` is in will be cloned and the new ensemble created in the cloned project. If ``dest`` points to an existing project and ``<source>`` is a git url and not a local file path, the source repository will be cloned into the existing project.  If ``dest`` points to an existing project and ``<source>`` is a TOSCA Cloud Service Archive (CSAR) (a file path with a .csar or .zip extension), the contents of the CSAR will be copied to the ensemble's directory.

Notes
-----

* Clone shares many of the same command options as :cli:`unfurl init<unfurl-init>` as documented `above<Creating projects>`, such as ``--existing`` and ``--mono``.

* ``--design`` is like ``--empty`` except it also prepares the cloned project for developing the cloned blueprint, in particular, it prepares it for IDE editing (:cli:`unfurl validate<unfurl-validate>` will do this too).

* Unfurl uses git to clone the repositories, so if your git client has permission to access a git repository, Unfurl will have permission to clone it.

.. _vault_password_var:

* If a project has a file named ``.unfurl-local-template.yaml`` it will be used to create a new ``local/unfurl.yaml`` when it is cloned.  Projects that have vault-encrypted content store the vault password in that local file (if the default project skeleton was used), and the password can be set by including the `VAULT_PASSWORD <Project Skeletons>` skeleton variable in the clone command, like:

    .. code-block:: shell

        unfurl clone --var VAULT_PASSWORD <password> ...

  The password needs to communicated out of band. Alternatively, you can set an environment variable of the form ``UNFURL_VAULT_<VAULTID>_PASSWORD`` at runtime.

* This step can be skipped if your project is hosted on `Unfurl Cloud`_, clone will retrieve the value password from `Unfurl Cloud`_.

.. _publish_project:

Publishing your project
=======================

You can publish and share your projects like any git repository.
If you want to publish local git repositories (e.g. ones created by ``unfurl init`` or ``unfurl clone``) on a git hosting service like `Unfurl Cloud`_ or GitHub.
follow these steps:

1. Create the corresponding empty remote git projects or repositories. If you using `unfurl cloud`_, this step can be skipped and the project will be created automatically with the first git push.

2. Set the new repositories as the remote origins for your local repositories
   with this command:

   ``git remote set-url origin <remote-url>``

   Or, if the repository is a git submodule (see :cli:`--submodule<unfurl-init>`) use:

   ``git submodule set-url <submodule-path> <remote-url>``

3. Commit any needed changes in the repositories with ``unfurl commit``.  (Use ``unfurl git-status`` to see the uncommitted files across the project's repositories.)
   ``unfurl commit`` will update repository definitions in the ensemble to the new url remote. So if your project uses a `"polyrepo" <Creating projects>` arrangement, add the remote url to the `blueprint repository` before running ``unfurl commit`` on the `ensemble repository`.

4. Running ``unfurl git push`` will push all the repositories in the project.

5. If hosting on `Unfurl Cloud`_ and your project uses vault encryption, set the vault password as a CI/CD variable. To add it, go to Settings / CI/CD and add a new variable called ``UNFURL_VAULT_<VAULTID>_PASSWORD`` where ``<VAULTID>`` is the name of the vault id (the default project skeleton names this in a comment in ``local/unfurl.yaml``).
When cloning this project, use the command line displayed in `<https://unfurl.cloud/home#clone-instructions>`_ to clone the project. This will set `UNFURL_CLOUD_VARS_URL <Project Skeletons>` so ``UNFURL_VAULT_<VAULTID>_PASSWORD`` is retrieved.



Use a project from a chat app
=============================

``unfurl ai mcp`` lets you work on a project from a chat app, such as Claude Desktop.
It is an MCP (Model Context Protocol) server: a program that gives a chat app tools.
The chat app starts it, and its tools run ``unfurl`` commands on one project.

Use it when your chat app can't run commands.
For an agent that has a shell, install the unfurl skill instead: see `Help an AI agent work in this project`.

Set up Claude Desktop
---------------------

You need an Unfurl that runs on Python 3.11 or later.

1. Run ``which unfurl`` to get the command's full path.
2. In Claude Desktop, open Settings, then Developer, and click "Edit Config".
3. Add the server to ``claude_desktop_config.json``, with your own paths:

   .. code-block:: json

     {
       "mcpServers": {
         "unfurl": {
           "command": "/Users/you/.local/bin/unfurl",
           "args": ["ai", "mcp", "--project", "/Users/you/my-project"],
           "env": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
         }
       }
     }

4. Quit Claude Desktop completely and start it again.

One server works on one project. For another project, add a server with another name.

A desktop app starts programs with a short ``PATH`` and without the variables your shell sets.
Jobs still find a tool that asdf installed, if a ``.tool-versions`` file names it.
That file can be in the project or your home folder.
If your jobs need tools installed another way, such as ``kubectl`` or ``docker``, set ``PATH`` in ``env``.
Run ``echo $PATH`` in your terminal to get the value.
Add other variables your jobs need to ``env``, such as ``KUBECONFIG``, or ``ASDF_DATA_DIR`` if asdf isn't in ``~/.asdf``.

Set up the Antigravity CLI
--------------------------

``agy`` can run commands, so you can install the unfurl skill for it instead.
Use the MCP server if you don't want ``agy`` to run ``unfurl`` commands itself.

1. Add the server to ``.agents/mcp_config.json`` in your project, with your own paths:

   .. code-block:: json

     {
       "mcpServers": {
         "unfurl": {
           "command": "/Users/you/.local/bin/unfurl",
           "args": ["ai", "mcp", "--project", "/Users/you/my-project"]
         }
       }
     }

2. Add these permissions to ``~/.gemini/antigravity-cli/settings.json``:

   .. code-block:: json

     {
       "permissions": {
         "allow": ["mcp(unfurl/*)"],
         "ask": ["mcp(unfurl/run_job)", "mcp(unfurl/cancel_job)"]
       }
     }

3. Start ``agy`` in the project and enter ``/mcp``. Wait until it lists the server's tools.

You `approve jobs in a terminal <Approve jobs in a terminal>` by default. If you `approve them in the chat <Approve jobs in the chat>`, you need the ``ask`` rules:

* With them, ``agy`` asks you before each job, also in its auto mode.
* Without them, ``agy`` runs a job without asking.
* With ``--print``, ``agy`` can't ask you, so it refuses to run the job.

What you can ask
----------------

Ask the chat in your own words. Its tools can:

* list the project's ensembles
* show the recorded status of their instances, without checking live resources
* list jobs, show how a job is going, and list `pending steps<Pending step>`
* search the project's cloud map; the first search can clone it into the project
* plan, run and cancel jobs

Deploy from the chat
--------------------

For example, this ensemble has a prompt operation:

.. literalinclude:: ./examples/configurators-9.yaml
  :language: yaml

1. Ask the chat to deploy. It plans the job, and shows you the tasks and an ``unfurl job approve`` command. Planning runs no tasks, but it can install tools.
2. Run that command in a terminal, check the tasks and press ``y``. The job runs in that terminal. See `Approve jobs in a terminal`.
3. The job stops at the prompt operation with a `pending step<Pending steps>`. Tell the chat that the job is done. It reads the result and answers the prompt, "What is 17 multiplied by 23?".
4. The chat plans again with its answer, ``{"product": 391}``.
5. Approve the new plan in the same way. The second job applies the answer and completes.

A step of kind ``prompt`` is for the chat, and a step of kind ``manual`` is for you.
For a ``manual`` step, the chat shows you the instructions and asks you for the outputs.

The chat carries out a prompt step with its own tools.
Approving a plan doesn't cover what it does there.

The chat can run the ``deploy``, ``teardown``, ``stop``, ``check`` and ``discover`` workflows.
Ask it to check the project if you want to know what live resources exist: ``check`` updates the recorded status.

The chat only sees the types of a plan's errors, because their messages can include sensitive values.
It tells you which log file has the messages.

To look without running jobs, add ``--read-only`` to ``args``.
It leaves out the tools that plan, run and cancel jobs.
A cloud map search can still clone the cloud map into the project.

Approve jobs in a terminal
--------------------------

You approve each job in a terminal, unless you choose to `approve jobs in the chat <Approve jobs in the chat>`.
The chat can't start a job itself.

1. Ask the chat to plan a job. It shows you the tasks and a command, such as ``unfurl job approve /Users/you/my-project/ensemble/ensemble.yaml``.
2. Run that command in a terminal. In the project's folder, ``unfurl job approve`` is enough for its default ensemble.
3. Check the tasks and step results that it shows, and press ``y``. The job runs in that terminal.
4. Tell the chat that the job is done. The chat reads the result.

``unfurl job approve`` makes its own plan, in your shell, and runs the plan that it shows.
If that plan isn't the one that the chat made, it says what's different before it asks.
Your shell's environment variables can cause a difference, because a desktop app doesn't have them.

It always asks, also for ``check``. ``UNFURL_APPROVE`` has no effect on it.
The chat's request is gone once the job starts or you say no. To run the job again, ask the chat for a new plan.
A new plan also replaces the request.

Every job needs a new approval, including one that continues after a step.
The chat can still cancel a job.

An agent that can run commands or write files can change the setting or run ``unfurl deploy --approve``.
Use the agent's own permission rules to prevent that.

Approve jobs in the chat
------------------------

To approve jobs in the chat, set ``approve_jobs`` to ``chat`` in the environment's `ai<prompt_ai_settings>` section:

.. code-block:: YAML

  environments:
    production:
      ai:
        approve_jobs: chat

It only has an effect in one of these files:

* A file in your home project, such as ``~/.unfurl_home/unfurl.yaml``. It applies to all your projects.
* The project's ``local/unfurl.yaml``, if git doesn't track that file. The project's `unfurl.yaml` has to include it, as it does in a project that ``unfurl init`` created: ``+?include-local: local/unfurl.yaml``.

``chat`` has no effect in any other file, such as the project's `unfurl.yaml` or a file that ``local/unfurl.yaml`` includes, because someone else can write those.
``terminal`` in any file wins over ``chat``.
If ``chat`` has no effect, the chat tells you why when it plans a job.
Unfurl ignores a key it doesn't know, so a misspelled ``approve_jobs`` means ``terminal``.

The setting applies at once. You don't need to restart the server.

The chat then calls ``run_job`` after you approve a plan, and your chat app asks you to allow the call.
``run_job`` waits up to 10 seconds for the job, so a short job's result comes at once.
The chat waits for a longer one with ``wait_job``.
The job runs in the background, so it continues if you close the chat.

Every new plan needs your approval, including a plan that only continues a job.
Unfurl can't tell whether you approved a plan in the chat.
Only your chat app can make sure that you're asked before ``run_job``.
Set your app to ask before every ``run_job`` call, and **never choose "always allow" for it**.

.. warning::

  In a mode that runs tools without asking, such as auto mode in Claude Desktop, your app may not ask before ``run_job``.
  Unfurl tells the model to wait for your approval in the chat, but nothing enforces that.
  Don't use that mode together with ``approve_jobs: chat``.

Your app's question shows the arguments of ``run_job``, so check them each time.
In the example above, the second ``run_job`` call has these arguments:

.. code-block:: json

  {
    "workflow": "deploy",
    "ensemble": "ensemble",
    "digest": "14a5d0c4e31b23ca-7be0119c52d8f3a6",
    "will_run": ["configure calculator"],
    "step_results": {"yvmdcqil": {"outputs": {"product": 391}}}
  }

``will_run`` lists the plan's tasks, and ``step_results`` the results that the job applies.
If there are more than 30 tasks, ``will_run`` starts with every task that undeploys an instance, and its last line counts the ones it leaves out.
An instance in a nested topology has the topology's name first, such as ``prod:db``.
``digest`` identifies the plan, with both of those.
The job makes its own plan when it starts, and runs nothing if ``digest`` or ``will_run`` isn't what that plan has.
It misses some changes: see `Running only the plan you reviewed`.
``ensemble`` is the path of the ensemble that the job changes, in the project.
If the question shows ``dryrun``, the job is only simulated. ``run_job`` refuses arguments it doesn't have, such as ``dry_run``.

Limits
------

* The tools can't pass ``--force``, ``--prune``, ``--var``, ``--commit`` or ``--use-environment`` to a job.
* The chat can't plan or run jobs with a ``docker:`` `runtime <Execution Runtime>`, only with a local or ``venv:`` one. ``unfurl job approve`` can't apply step results with it either.

Browser-based Admin User Interface
==================================

.. automodule:: unfurl.server.gui

See `Browser-based UI (experimental)` for more information.

Unfurl Home
===========

Unfurl Home is an Unfurl project that contains local settings and resources that are shared with other projects on that machine.

When Unfurl starts, it looks for the home project (by default in ``~/.unfurl_home``) and, if it exists, will merge its settings with the current project. You can control its location by using the ``--home`` global option or setting the environment variable ``UNFURL_HOME``. Setting either to an empty string disables loading the Unfurl home project.

When executing an Unfurl command, the loaded Unfurl Home will:

* Merge its `environments` with the current project's environments (See :ref:`Inheritance and precedence`)
* Register the project and its local repositories with Unfurl Home project so local projects and repositories can reference each other without having to clone the repository.
* If it contains an `execution runtime` (created by default), execute the Unfurl command line in it.
* If the command runs a job that requires local artifacts to be installed, they will deployed in the home project's ensemble.

Creating Unfurl Home
--------------------

The Unfurl home project is created automatically if it is missing when you run :cli:`unfurl init<unfurl-init>`.
It will be created using the :unfurl_github_tree:`home <unfurl/skeletons/home>` project skeleton and `execution runtime` is added to it.

Alternatively, you can create the home project manually:

.. code-block:: shell

    unfurl home --init

This will create an Unfurl project located at ``~/.unfurl_home``, unless you specify another path using the ``--home`` global option. It will contain local configuration settings that will be shared with your other projects, including `execution runtimes <execution runtime>`.

By default it will create one git repository for the project and the ensemble -- you can override this using the ``--poly`` option.

Or, if you have an existing home project, you can just clone it like any other project.

To create a new `execution runtime` for the home project, use the ``runtime`` command, for example: ``unfurl runtime --init ~/.unfurl_home``.

As Unfurl Home is a standard Unfurl project, you can customize it and deploy ensembles in it like any other project. The home project typically have a `localhost ensemble <The Localhost Ensemble>` that you can use to manage locally installed artifacts.

.. tip::

    The "connections" and "repositories" environment sections can reference templates in different environments defined in the home project.  For example, if you defined connection called "k8s" in the "home" environment defined in your home project, another project's environment can set its "primary_provider" connection to it like this:

    .. code-block:: yaml

      connections:
        primary_provider: home:k8s

Registering projects
--------------------

The `unfurl home --register` command let's you register a project with the home project. Projects created with the `--as-shared-environment <shared environments>` option are automatically registered. Registered projects and their repositories are added to the ``projects`` and ``localRepositories`` sections of `unfurl.yaml`. If registered project's git repository doesn't have a remote url (ie. missing a git remote with an remote url), ``local/unfurl.yaml`` will be updated instead. Once a project registered, if another project references its repository, it will use the first project's local repository instead of cloning it. For example, you can maintain only one local copy of a blueprint project even if multiple project use it.  This is particularly useful during development when you have local modifications to a blueprint.

Execution Runtime
=================

A Unfurl execution runtime is an isolated execution environment that Unfurl can run in. This can be a Python virtual environment or a Docker container. When you run an Unfurl cli command that executes a job (such as :cli:`unfurl deploy<unfurl-deploy>` or :cli:`unfurl plan<unfurl-plan>`) with a runtime defined then Unfurl will proxy that command to the runtime and execute it there.

The runtime is specified by the :option:`unfurl --runtime` CLI argument. If this is missing, it will look for a Python virtual environment directory (``.venv``) in the current project's directory and then in your `unfurl home`. By default, Unfurl will create a Python virtual environment in :ref:`~/unfurl_home<unfurl home>` when the home project is created. You can disable use of a runtime entirely using the :option:`unfurl --no-runtime` CLI argument.

The following runtime types can be specified as the argument to the ``--runtime`` option.

venv
------

The format for the ``venv:`` runtime specifier is one of:

``venv:[folder with a Pipfile]:[unfurl version]``

or

``venv:`` (use the default folder and default unfurl version)

If the Pipfile folder isn't specified the default one that ships with the Unfurl package will be used. In either case it will be copied to the root of the project the runtime is being installed in.
When the Python virtual environment is created it install the packages specified in the Pipfile (and Pipfile.lock if present).

Now you can use ``pipenv`` to install additional packages and commit the changes to ``Pipfile`` and ``Pipfile.lock`` to the project repository.

You can also specify the version of unfurl to use when the runtime is invoked.

The format for the unfurl version specifier is: ``[URL or path to an Unfurl git repository] ['@' [tag]]``

If ``@tag`` is omitted the tag for the current release will be used.
If ``@`` included without a tag the latest revision will be used
If no path or url is specified ``git+https://github.com/onecommons/unfurl.git`` will be used.

Some examples:

``@tag``

``./path/to/local/repo``

``./path/to/local/repo@tag``

``./path/to/local/repo@``

``git+https://example.com/forked/unfurl.git``

``@``

If omitted, the same version of Unfurl that is currently running will be used.
If specified, the package will be installed in "developer mode" (``-e``) by Pip.

.. tip::

  You can now upgrade Unfurl using pip normally from with in the virtual environment:

  ``source .venv/bin/activate; pip3 install -e --upgrade unfurl``


docker
------

The format for the ``docker:`` runtime specifier is:

``docker:[image]?:[tag]? [docker_args]?``

If ``image`` is omitted, "ghcr.io/onecommons/unfurl" is used.
If ``tag`` is omitted, the image tag is set to the version of the Unfurl instance that is executing this command.

For example, if both are omitted (e.g. ``docker:``) and you are running version 0.3.1 of Unfurl, the container image "ghcr.io/onecommons/unfurl:0.3.1" will be used. The ghcr.io images are multi-arch (linux/amd64 + linux/arm64) so they run natively on Apple Silicon and other arm64 hosts.

Anything after the tag will be treated as arguments to be passed to the ``docker run`` command. The special flags ``--ci`` and ``--no-ci`` are consumed by Unfurl itself (not forwarded to docker) and switch the container layout — see `CI mode` below.

.. tip::

  Since specifying ``docker_args`` will require a space separator, the whole runtime argument will have to be quoted.

By default the container is configured for a developer's interactive workstation:

* The current working directory is mounted at ``/data`` inside the container (``-w /data``).
* The user's home directory is mounted at ``/home/<user>`` so credentials like ``~/.aws/``, ``~/.kube/``, ``~/.ssh/``, ``~/.gitconfig`` are visible inside.
* ``HOME`` and ``USER`` reflect the host user's identity.
* ``-it`` is added when both stdin and stdout are TTYs, so interactive prompts (e.g. ``proceed with job? [yN]``) work as expected.
* The Docker socket (``/var/run/docker.sock``) is forwarded so nested container workloads (Terraform, Ansible, etc.) launch on the host's daemon.

CI mode
+++++++

CI mode is for environments where ``--user $(id -u):$(id -g)`` maps to a uid with no ``/etc/passwd`` entry and there is no readable ``~/.gitconfig`` — typical CI runners, ephemeral build agents, etc.

It is **auto-detected** when any of the following are set in the environment: ``CI`` (the de-facto standard set by GitHub Actions, GitLab CI, CircleCI, Travis, Buildkite, Bitbucket Pipelines, Drone) or one of the vendor-specific markers (``GITHUB_ACTIONS``, ``GITLAB_CI``, ``BUILDKITE``, ``JENKINS_HOME``, ``CIRCLECI``, ``TRAVIS``, ``BITBUCKET_BUILD_NUMBER``, ``DRONE``).

To override auto-detection, pass one of:

* ``--ci`` — force CI mode on, even if the env doesn't look like CI (useful for containerized dev shells where the image's ``/etc/passwd`` is also minimal).
* ``--no-ci`` — force the default developer layout, even if the env *does* look like CI (useful to keep the user's credentials mounted).

In CI mode:

* The current working directory is mounted at **the same absolute path inside** the container (rather than under ``/data``), so any path the caller resolved on the host (``UNFURL_HOME``, project arguments, etc.) remains valid inside.
* ``HOME=/tmp`` and ``USER=unfurl`` are injected as env vars, sidestepping crashes from tools that look up the runtime uid in ``/etc/passwd`` (Ansible's tmp dir, Python's ``getpass.getuser()``, etc.).
* Git identity is provided via env vars (``GIT_AUTHOR_NAME``, ``GIT_AUTHOR_EMAIL``, ``GIT_COMMITTER_NAME``, ``GIT_COMMITTER_EMAIL``) so ``git commit`` works without a host gitconfig mount.
* ``init.defaultBranch=main`` is forced (via ``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_0`` / ``GIT_CONFIG_VALUE_0``) so ``git init`` produces ``main`` rather than ``master``.
* The user's home directory is **not** mounted (it would mask container state and re-introduce the uid mismatch).
* ``--entrypoint unfurl`` is set explicitly so the image's default entrypoint doesn't affect dispatch.

shell default
-------------

If neither ``venv:`` or ``docker:`` is specified the ``--runtime`` option's argument is treated as a shell command with the unfurl command appended to it.
