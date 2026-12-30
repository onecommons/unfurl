===============
Configurators
===============

Configurators is a software plugin that implements an operation and applies changes to instances. There are built-in configurators for shell scripts, Ansible playbooks, Terraform configurations, and Kubernetes resources or you can include your own as part of your blueprint.

To use a configurator, set it in the ``implementation`` field of an :std:ref:`Operation`
and set its inputs as documented below. Configurator names are case-sensitive;
if a configurator name isn't found it is treated as an external command.

If you set an external command line directly as the ``implementation``, Unfurl will choose the appropriate one to use.
If ``operation_host`` is local it will use the `Shell` configurator, if it is remote,
it will use the ``Ansible`` configurator and generate a playbook that invokes it on the remote machine:

.. tab-set-code::

  .. code-block:: YAML

    apiVersion: unfurl/v1.0.0
    kind: Ensemble
    spec:
      service_template:
        topology_template:
          node_templates:
            test_remote:
              type: tosca:Root
              interfaces:
                Standard:
                  configure: echo "abbreviated configuration"

  .. literalinclude:: ./examples/configurators-1.py
    :language: python


Configurators are fairly low-level. You can use "Installer" nodes that. Artifacts

Available configurators include:

.. contents::
   :local:
   :depth: 1

.. _ansible:

Ansible
========

The Ansible configurator executes the given playbook. You can access the same Unfurl filters and queries available in the Ensemble manifest from inside a playbook.

Example
-------

.. tab-set-code::

  .. code-block:: YAML

    apiVersion: unfurl/v1.0.0
    kind: Ensemble
    spec:
      service_template:
        topology_template:
          node_templates:
            test_remote:
              type: tosca:Root
              interfaces:
                Standard:
                  configure:
                    implementation: Ansible
                    inputs:
                      playbook:
                        # quote this yaml so its templates are not evaluated before we pass it to Ansible
                        q:
                          - set_fact:
                              fact1: "{{ '.name' | eval }}"
                          - name: Hello
                            command: echo "{{ fact1 }}"
                    outputs:
                      fact1:

  .. literalinclude:: ./examples/configurators-2.py
    :language: python

Inputs
------

  :playbook: (*required*) If string, treat as a file path to the Ansible playbook to run, otherwise treat as an inline playbook
  :inventory: If string, treat as a file path to an Ansible inventory file or directory, otherwise treat as in inline YAML inventory.
              If omitted, the inventory will be generated (see below)
  :arguments: A dictionary of variables that will be passed to the playbook as Ansible facts. See `arguments`
  :playbookArgs: A list of strings that will be passed to ``ansible-playbook`` as command-line arguments
  :resultTemplate: Same behavior as defined for `Shell` but will also include ``outputs`` as a variable.

Outputs
-------

Keys declared as outputs are used as the names of the Ansible facts to be extracted after the playbook completes.

``implementation`` key notes
-----------------------------

  :operation_host: If set, names the Ansible host.
  :environment: If set, environment directives will processed and passed to the playbook's ``environment``


Playbook processing
-------------------

The ``playbook`` input can be set to a full playbook or a list of tasks. If inventory is auto-generated and the "hosts" keyword is empty or missing from the playbook, "hosts" will be set to the host found in the auto-generated inventory, as described below.


Inventory
---------

If an inventory file isn't specified in ``inputs``, Unfurl will generate an Ansible inventory for the target host. The target host will be selected by searching for a node in the following order:

* The ``operation_host`` if explicitly set.
* The current target if it looks like a host (i.e. has an Ansible or SSH endpoint or is a Compute resource)
* Search the current target's ``hostedOn`` relationship for a node that looks like a host.
* Fallback to "localhost" with a local ansible connection.

The inventory facts for the selected host is built from the following sources:

* If host has an ``endpoint`` of  type ``unfurl.capabilities.Endpoint.SSH`` or ``unfurl.capabilities.Endpoint.Ansible`` use that capability's ``host``, ``port``, ``connection``, ``user``, and ``hostvars`` properties.
* If there is a relationship template or connection of
  type ``unfurl.relationships.ConnectsTo.Ansible`` that targets the endpoint, uses its ``ssh_user``, ``ssh_private_key`` (the text of the key), ``credential``, and ``hostvars`` properties. If they set the same variable, the later one in that list wins. (These can be set in the environment's :std:ref:`connections` section.)
* If the host is declared as a member of group of type ``unfurl.groups.AnsibleInventoryGroup`` in the service template,
  the group's name will be added as an ansible group along with the contents of the group's ``hostvars`` property.
* If ``ansible_host`` wasn't previously set, ``ansible_host`` will be set to the host's :ref:`public_ip<tosca_types>` or ``private_ip`` in that order if present, otherwise set it to ``localhost``.
* If the host is a Google compute instance the host name will be set to ``INSTANCE_NAME.ZONE.PROJECT`` e.g. ``instance-1.us-central1-a.purple-sanctum-25912``. This is for compatibility with the ``gcloud compute config-ssh`` command to enable Unfurl to use those credentials.

Execution environment
---------------------

  Unfurl runs Ansible in an environment isolated from your machine's Ansible installation
  and will not load the ansible configuration files in the standard locations.
  If you want to load an Ansible configuration file set the ``ANSIBLE_CONFIG`` environment variable.
  If you want Ansible to search standard locations set to an empty or invalid value like ``ANSIBLE_CONFIG=``.
  (See also the `Ansible Configurations Documentation`_)

  Note: Because Ansible is initialized at the beginning of execution,
  if the ``--no-runtime`` command option is used or if no runtime is available
  ``ANSIBLE_CONFIG`` will only be applied in the environment that executes Unfurl.
  It will not be applied if set via `environment` declaration.

  .. _Ansible Configurations Documentation: https://docs.ansible.com/ansible/latest/reference_appendices/config.html#the-configuration-file.


Cmd
====

The ``Cmd`` configurator executes a shell command using either the `shell` configurator
or the `ansible` configurator for remote execution if the ``operation_host`` is set to a remote node.
As described above, ``Cmd`` is the default configurator if none is specified.

Example
-------

In this example, ``operation_host`` is set to a remote instance so the command is executed remotely using Ansible.

.. tab-set-code::

  .. code-block:: YAML

    apiVersion: unfurl/v1.0.0
    kind: Ensemble
    spec:
      service_template:
        topology_template:
          node_templates:
            test_remote:
              type: tosca:Root
              interfaces:
                Standard:
                  configure:
                    implementation:
                      primary: Cmd
                      operation_host: staging.example.com
                    inputs:
                      cmd: echo "test"

  .. literalinclude:: ./examples/configurators-3.py
    :language: python

Delegate
========

The ``delegate`` configurator will delegate the current operation to the specified one.

Inputs
------

  :operation:  (*required*) The operation to delegate to, e.g. ``Standard.configure``
  :target: The name of the instance to delegate to. If omitted the current target will be used.
  :inputs: Inputs to pass to the operation. If omitted the current inputs will be used.
  :when: If set, only perform the delegated operation if its value evaluates to true.

Kompose
========

The ``Kompose`` configurator uses `kompose <https://kompose.io>`_ to convert Docker Compose configurations into Kubernetes resources. It can generate Kubernetes manifests from either a ``docker-compose.yml`` file or an inline container definition, and then deploys the resulting resources.

Unfurl requires kompose 1.28.0 or later (tested with 1.38.0). Kompose 1.38.0 will be automatically installed if it is not found on the system.

Example
-------

.. tab-set-code::

  .. code-block:: YAML

    apiVersion: unfurl/v1.0.0
    kind: Ensemble
    spec:
      service_template:
        topology_template:
          node_templates:
            my_app:
              type: K8sContainerHost
              interfaces:
                Standard:
                  configure:
                    implementation: Kompose
                    inputs:
                      container: "{{ SELF.container }}"
                      image: "{{ SELF.container_image }}"
                      expose: foo.example.org
                      overlays:
                        Deployment:
                          spec:
                            template:
                              spec:
                                containers:
                                - +%: merge
                                  env:
                                  - name: ENVVAR
                                    value:

Inputs
------

  :files: A dictionary of files to write out to the working directory. Each key is the filename and the value is the file contents. If a ``docker-compose.yml`` key is present, it will be used as the Docker Compose configuration (overrides ``container`` and ``image``).
  :container: A container definition (of type ``unfurl.datatypes.DockerContainer``) that provides the image and other container settings. Used to generate a ``docker-compose.yml`` if one isn't provided in ``files``.
  :image: The name of the container image to use. Overrides the image in the container definition.
  :service_name: The name of the Kubernetes service. If omitted, it is derived from the container name or image name.
  :registry_url: The URL of the registry to pull the container image from.
  :registry_user: The username to use when pulling the container image.
  :registry_password: The password to use when pulling the container image. If set, a Kubernetes pull secret will be created.
  :labels: A dictionary of labels to add to the Docker service. Supports `Kompose labels <https://kompose.io/user-guide/#labels>`_ for controlling the conversion.
  :annotations: A dictionary of annotations to add to the Kubernetes resource metadata.
  :expose: If ``true``, create a Kubernetes ingress record. If a string, use that string as the host name in the ingress record.
  :env: A dictionary of environment variables to merge with the container's environment.
  :init_containers: A list of containers, in the same format as ``container``, to run to completion, in order, before the container starts. They can only mount volumes that ``container`` or one of the ``extra_containers`` also mounts.
  :extra_containers: A list of containers to run alongside the container. See `Extra containers`.
  :protect_volumes: If true, ``unfurl teardown`` keeps the app's volume claims. Default: false. See `Keeping an app's volumes`.
  :overlays: A dictionary keyed by Kubernetes resource kind with values to merge into the generated resources of that kind. Applied after Kompose conversion.

Extra containers
----------------

Use ``extra_containers`` to run other containers next to the main one, such as a background worker.
They use the same format as ``container``, and run in the same pod:

.. code-block:: yaml

  inputs:
    container:
      image: example/app:1
      ports: ["3000:3000"]
      volumes: ["/var/app/data/uploads:/uploads"]
    expose: foo.example.org
    init_containers:
      - container_name: migrate
        image: example/app:1
        command: [migrate]
    extra_containers:
      - container_name: worker
        image: example/app:1
        command: [worker]
        volumes: ["/var/app/data/uploads:/uploads"]
      - container_name: streaming
        image: example/streaming:1
        path: /api/streaming
        expose: ["4000"]

* The extra containers start after every init container finishes. If an init container's ``depends_on`` names an extra container, that one starts first instead and keeps running. This requires Kubernetes 1.29 or later: on earlier versions the app never starts.
* If a container has a ``healthcheck`` and starts first, the containers after it wait until the check succeeds.
* The containers reach each other by ``container_name``, and the main container as ``app``. They share one network address, so each needs its own ports.
* Containers that mount the same source share one volume. Set the ``kompose.volume.size`` label on the first container that mounts a volume to set its size. The default is 100Mi.
* If ``path`` is set, the Ingress sends requests for that path, and the paths below it, to the first port in the container's ``expose``.
* Unfurl reports an error for a setting it can't convert.

Changing any of the containers restarts all of them. Run a database as a separate component instead.

Unfurl also creates a ``NetworkPolicy``, so other pods can only connect to the ports the main container and ``path`` publish.
Some clusters don't enforce network policies, so protect any other port with a password.
The account that deploys needs permission to create network policies.

Changing environment variables
------------------------------

Unfurl saves the values of the containers' environment variables in a Kubernetes Secret, and restarts the app's pods when a value changes.
Without a :ref:`vault password<vault_password_var>`, Unfurl can't compare the values, so it restarts the pods each time it updates the app.

Keeping an app's volumes
------------------------

When you change an app so that no container uses one of its volumes, the next deploy keeps the volume's claim, marks it `protected <Undeploy (teardown)>`, and logs a warning.
If a container uses the volume again, it finds the same files.
The deploy deletes the other resources that the app no longer needs, such as its Ingress, unless the ensemble didn't create them.

``unfurl teardown`` deletes the claims that the app's containers use, and on many clusters that deletes the files in them.
Set ``protect_volumes`` to true and deploy to keep those claims too.

While a claim is protected, ``unfurl teardown`` also keeps what the claim needs: its namespace and, if Unfurl created it, the cluster.
To delete them, delete the claim with ``kubectl``, then run ``unfurl check`` and ``unfurl teardown``.

.. warning::

  ``unfurl teardown --force`` deletes the namespace, and with it every claim in the namespace.


.. _prompt_artifact:

Prompt
======

The ``unfurl.artifacts.PromptArtifact`` artifact type implements an operation with a prompt.
Unfurl runs the prompt with an agent CLI: Claude Code (``claude``), Codex (``codex``) or Antigravity (``agy``).
It can also call a model's API directly, without tools. See `Calling a model's API`.
The operation's declared ``outputs`` become a JSON Schema that the agent's answer must match.
Unfurl uses the answer as the operation's outputs, and an output's ``mapping`` can copy it to an attribute.
Instead of running an agent, Unfurl can hand the prompt to whoever ran the command. See `Caller mode`.

To use it:

1. Import ``configurators/templates/prompt.py`` from the ``unfurl`` repository.
2. Set the operation's ``implementation`` to a ``primary`` artifact of type ``unfurl.artifacts.PromptArtifact``.
3. Set the artifact's ``prompt`` property.
4. Declare the operation's ``outputs`` with a type for each, and a ``mapping`` if you want an attribute set.

Example
-------

This operation asks the agent for the product of two properties and stores the answer in the ``product`` attribute.
In YAML, the output's ``mapping`` sets the attribute.
In Python, the node class inherits a ``ToscaOutputs`` class, and an output sets the attribute of the same name.

.. tab-set-code::

  .. literalinclude:: ./examples/configurators-9.yaml
    :language: yaml

  .. literalinclude:: ./examples/configurators-9.py
    :language: python

When you run ``unfurl deploy``, Unfurl logs the command it runs.
The ``--tools ""`` flag turns off all of the agent's tools, because ``access`` defaults to ``none``.

.. code-block:: text

  claude --print --output-format json --json-schema {"type": "object", "properties": {"product": {"type": "integer", "description": "The product of a and b"}}, "required": ["product"], "additionalProperties": false} --tools  --strict-mcp-config

When the job finishes, the ensemble records the answer:

.. code-block:: YAML

  status:
    instances:
      calculator:
        attributes:
          product: 391

Properties
----------

  :prompt: The text to send to the agent. It can contain Jinja2 templates, like ``{{ SELF.a }}``.
  :effort: How hard the model thinks: ``low``, ``medium``, ``high``, ``xhigh`` or ``max``.
           If omitted, the provider chooses.
           Unfurl passes it to ``claude`` and ``agy`` with ``--effort``, and to ``codex`` with ``-c model_reasoning_effort=...``.
           For a provider you add, Unfurl logs a warning and ignores it.
  :max_tokens: (*Default:* ``16000``) The most tokens a reply from an ``api:`` provider may use.
               Agent CLIs ignore it.
  :access: (*Default:* ``none``) What the agent may do: ``none``, ``read``, ``write`` or ``full``.
           A prompt with ``access`` above ``none`` needs an agent CLI. See `Choosing who runs a prompt` and `Prompt access`.
  :allowed_tools: A list of tools or commands to allow in addition to ``access``, like ``Bash(glab api *)``.
                  Only ``claude`` enforces it.
  :preamble: Text that Unfurl puts before the prompt. If you don't set it, Unfurl writes a standard one.
             Set it to ``""`` to leave it out.

The agent receives a preamble, then the rendered ``prompt``.
The standard preamble tells the agent that it runs as a step of an Unfurl job, that no one will answer its questions, and what ``access`` lets it do.
With ``full`` access, it also tells the agent not to run ``unfurl`` commands that start a job, because the running job holds the deployment's lock.
If the operation declares outputs, Unfurl adds a line that asks for only a JSON object and includes the schema.
The ``claude`` and ``codex`` providers get the prompt on standard input.
The ``agy`` provider gets it as the value of ``--print``.
All three also get the schema as a flag.

Outputs
-------

Unfurl builds the JSON Schema from the operation's ``outputs``:

* The schema requires each output unless it sets ``required: false`` or has a ``default``.
* The schema asks for no other output.
* ``string``, ``integer``, ``float``, ``number`` and ``boolean`` outputs get the matching JSON type.
  ``PortDef`` outputs get ``integer``.
* ``version``, ``timestamp`` and ``scalar-unit`` outputs get ``string``.
  Their constraints compare versions, times and sizes, not text, so Unfurl leaves them out of the schema.
* A data type based on one of these types, like ``unfurl.datatypes.EnvVar``, gets that type's JSON type.
* ``list`` and ``map`` outputs also use their ``entry_schema``.
* An output of another type has no JSON type in the schema. Unfurl checks it after the run.
* An output's ``description`` and constraints, like ``valid_values`` and ``in_range``, go into the schema.

The agent answers with ``{"outputs": {...}, "error": null}``.
If it can't do what the prompt asks, it answers ``{"outputs": null, "error": "the reason"}`` instead of guessing.
The task then fails with "the agent couldn't do it: the reason", and the task's entry in a job's ``--output json`` shows the message in its ``error`` field.
Unfurl also accepts the outputs object on its own.

These replies fail the task and leave the mapped attributes unset:

* a missing required output, or an output of the wrong type
* prose, even prose that contains a JSON object
* an empty reply
* an error reported by the agent

Unfurl accepts a JSON object wrapped in a Markdown code fence.
For ``claude`` and ``agy``, Unfurl reads the answer from ``structured_output``, or else from the ``result`` (``claude``) or ``response`` (``agy``) text.
For ``codex``, Unfurl reads the answer from the file that ``--output-last-message`` writes.

If the CLI fails without a reply, the task's error shows its exit code and the last line it wrote to stderr.
For example, ``codex`` exits with "Not inside a trusted directory" if the project isn't in a git repository.

During a dry run (``--dryrun``), Unfurl skips the operation and doesn't call the agent.

Choosing who runs a prompt
--------------------------

Whoever runs the job chooses the provider, not the blueprint.
The global ``--prompt-executor`` option sets how Unfurl runs every prompt operation in a command.
The ``UNFURL_PROMPT_EXECUTOR`` environment variable sets the same thing.
Put the option before the command name: ``unfurl --prompt-executor caller deploy``.

  :agent: (*Default*) Run each prompt with the first available provider in the environment's ``ai.executor`` list,
          or else ``claude codex agy``.
  :caller: Hand each prompt to whoever ran the command. See `Caller mode`.
  :provider: One of ``claude``, ``codex`` or ``agy``, optionally followed by arguments,
             like ``codex`` or ``claude --model opus``.
             Unfurl runs that agent CLI for every prompt, and adds the arguments to its command.
  :api provider: An ``api:`` provider, optionally followed by ``model=`` and ``api_base=`` settings,
                 like ``api:anthropic model=claude-opus-5-5``.
                 See `Calling a model's API`.

Any other value fails the command with exit code 2.

Without the option or the variable, Unfurl uses the ``executor`` in the environment's ``ai`` section, or else ``agent``.
That setting can also list several providers to try in order.
The environment's ``ai`` section also holds each provider's settings, such as its model or command.
See `ai<prompt_ai_settings>`.

Unfurl uses the first provider in the order that is available:
an agent CLI whose command is on the ``PATH``, or an ``api:`` provider whose Python packages are installed and whose key is set.
Unfurl looks for an agent CLI on the ``PATH`` the task runs it with.
Inside a project, that ``PATH`` starts with the project's tool directories:
the Unfurl install directory and the asdf tool directories from ``.tool-versions``.
So Unfurl finds a CLI the project installs, and runs it in preference to one elsewhere on ``PATH``.

A prompt's ``access`` decides which kind of provider it can use:

* A prompt with ``access: none`` runs on the first available provider, an agent CLI or an ``api:`` provider.
* A prompt with ``access`` above ``none`` needs tools, and an API runs none.
  Unfurl skips the ``api:`` providers and runs the first available agent CLI.
  If none is available, the task fails and says why each CLI isn't.
  If the only providers to try are ``api:`` providers, the task fails and says so.

Unfurl decides this by the prompt's ``access`` after a cap lowers it.
Under ``UNFURL_PROMPT_MAX_ACCESS=none`` or ``max_access: none``, no prompt gets tools, so any prompt can run on an ``api:`` provider.
When a cap takes away the tools a prompt asked for, Unfurl logs a warning, whichever provider runs it.

If no provider is available, the task fails, and its error lists why each one isn't.
Run ``unfurl ai providers`` to see which providers are available before you run a job.

Unfurl refuses to send a prompt that contains a sensitive value to an agent.
The task fails with "this prompt contains a sensitive value, so it won't be sent to an agent".
Caller mode refuses the same prompts.

.. _prompt_api_provider:

Calling a model's API
---------------------

An ``api:`` provider sends the prompt to a model's API instead of running an agent CLI.
The model runs no tools, and no agent CLI needs to be installed.
Use it for a prompt that the model can answer from the prompt alone.
A prompt that needs tools, such as a prompt that acts in GitLab, still needs an agent CLI or caller mode.

An ``api:`` provider's name is ``api:`` followed by the name of a provider in the `any-llm <https://github.com/mozilla-ai/any-llm>`_ Python library.
Unfurl has built-in settings for ``api:anthropic`` (Anthropic's API) and ``api:openai`` (OpenAI's API).

To try Anthropic's API first, list it in the ``executor`` of the environment's ``ai`` section in `unfurl.yaml`:

.. code-block:: YAML

  environments:
    defaults:
      ai:
        executor: [api:anthropic, claude]

Here Unfurl calls Anthropic's API for a prompt with ``access: none`` if it can, and otherwise runs ``claude``.

An ``api:`` provider is available when its Python packages are installed and its key is set.

* **Python.** ``api:`` providers need Python 3.11 or later.
  On Python 3.10, Unfurl never uses them, and tries the next provider.
* **The packages.** Every ``api:`` provider needs ``any-llm-sdk``.
  Some providers need more, listed in their ``packages`` setting. ``api:anthropic`` and ``api:openai`` need nothing more.
  A job doesn't install them. ``unfurl ai providers set`` does, when you set the provider up.
  See `Set up a provider`.
  You can also install ``any-llm-sdk`` with Unfurl, using its ``ai`` extra:

  .. code-block:: shell

    pipx install 'unfurl[ai]'

  If a package is missing, Unfurl tries the next provider.
  If no provider is available, the task fails, and its error names the ``pip install`` command to run.
* **The key.** Unfurl reads the key from the task's environment, so the ensemble's environment rules and secrets apply.
  ``api:anthropic`` reads ``ANTHROPIC_API_KEY``, and ``api:openai`` reads ``OPENAI_API_KEY``.
  If the key isn't set, Unfurl tries the next provider.
  If no provider is available, the task fails and lists why each one isn't.
* **The endpoint.** Unfurl sends the request to the provider's standard endpoint.
  ``ANTHROPIC_BASE_URL`` in the task's environment changes it, like the ``api_base`` setting.

Settings
~~~~~~~~

An ``api:`` provider's settings, such as its model and the URL to send requests to, go in the environment's ``ai.providers``.
See `ai<prompt_ai_settings>`.
``api:anthropic`` uses the model ``claude-opus-5-5``, and ``api:openai`` uses ``gpt-5.5``, unless a setting names another.

On the command line, put the settings after the provider:

.. code-block:: shell

  unfurl --prompt-executor "api:anthropic model=claude-opus-5-5" deploy

The command accepts only ``model=`` and ``api_base=``, and fails with exit code 2 for anything else.

How Unfurl calls the API
~~~~~~~~~~~~~~~~~~~~~~~~

Unfurl sends the preamble as the system message and the prompt as the user message.
The operation's outputs schema becomes the API's response format, so the model answers ``{"outputs": {...}, "error": null}``.
Unfurl then checks the outputs against the full schema, as it does for an agent CLI.
If the operation declares no outputs, the reply's text becomes the task's result.

The API's structured outputs allow no keys that the schema doesn't name, and need a type for every value.
So Unfurl changes two kinds of output in the response format, and changes the answer back:

* A ``map`` output becomes a list of ``{"key": ..., "value": ...}`` pairs.
  If the answer repeats a key, the task fails.
* An output with no JSON type, like a ``range``, becomes a string that holds the value as JSON.
  If the string isn't JSON, Unfurl keeps the string.

The prompt itself doesn't include the schema, because the response format carries it.

These fail the task:

* an ``error`` in the reply, or outputs that don't match the schema
* a refusal from the model
* a reply cut off at ``max_tokens``
* an error from the API, such as a wrong key
* a request that takes longer than the operation's ``timeout``

The operation's ``timeout``, in seconds, limits each request.
The provider's library retries a request that times out, twice for Anthropic and OpenAI, so a call can take up to three times as long.
If a provider can't limit how long a request takes, Unfurl logs a warning and sends the request without a limit.

Unfurl doesn't call the API during a dry run, even if the artifact sets ``dryrun``.
The task's result says which API and model it would call.
Unfurl also doesn't call the API for a prompt that contains a sensitive value.
An API call writes no files to the task's folder.

Access
~~~~~~

The model runs no tools, so Unfurl calls an API only for a prompt with ``access: none``.
See `Choosing who runs a prompt`.
The preamble tells the model to answer from the prompt alone.
Unfurl ignores ``allowed_tools``, and logs a warning.

.. _prompt_usage:

Prompt usage
------------

A prompt operation reports the tokens it used, and the cost when the provider gives one.
The job adds them to its `usage<Usage and budgets>`.
A budget on these meters can pause prompt operations:

  :input_tokens: The input tokens the model read that didn't come from its prompt cache.
                  They include the tokens written to the cache.
  :cached_input_tokens: The input tokens read from the model's prompt cache.
                        They cost much less than other input tokens.
  :output_tokens: The tokens the model generated.
  :cost_usd: What the call cost, in US dollars.

Unfurl leaves out a meter whose amount is zero.
Unfurl has no price list, so it reports ``cost_usd`` only when the provider gives one.

* An ``api:`` provider reports ``input_tokens``, ``cached_input_tokens`` and ``output_tokens`` from the reply. It reports no ``cost_usd``.
* ``claude`` reports all four meters, from the ``usage`` and ``total_cost_usd`` of its JSON reply.
* ``agy`` and ``codex`` report no usage.
  Their documented output doesn't include it.

With ``claude``, an agent often reads many times more cached tokens than new ones.
To limit what prompts cost, set a budget on ``cost_usd``, not on ``input_tokens``.

A task reports usage even if the reply can't be used, as long as the provider returned it.

.. _prompt_caller_mode:

Caller mode
-----------

With ``--prompt-executor caller``, a prompt operation doesn't run an agent.
The operation `waits<Waiting for a result>` and hands out its rendered prompt as a `pending step<Pending step>`.
The caller can be an agent or a person: whoever ran the command runs the prompt and reports the answer.
The operation's declared ``outputs`` become the step's ``outputs_schema``.

Caller mode ignores the artifact's ``access`` and ``allowed_tools``, and the provider settings.
A dry run hands out no step.
An operation on a relationship fails.

The loop has three steps.
This one uses the example above:

1. Run the command in caller mode.
   The job ends with the status ``pending``, and the command exits with 65 if you set ``--jobexitcode``.
   The step's ``kind`` is ``prompt``.

   .. code-block:: text

     $ unfurl --prompt-executor caller deploy ensemble.yaml --approve --jobexitcode error
     Job A6BU7v320000 completed in 0.158s: pending. 1 tasks (0 changed, 0 ok, 0 failed, 0 blocked, 1 waiting, 0 unknown, 0 skipped):
              Task   Resource    Operation   Reason   Status    State       Changed  
       1 (waiting)   calculat…   configure   add      PENDING   configur…   No    
      Output: What is 17 multiplied by 23?                                             
     1 step is waiting for a result:
       configure on calculator, prompt step yvmdcqil:
         What is 17 multiplied by 23?
         Result: --step-result yvmdcqil='{"outputs": {"product": 0}}'
     To report a result, rerun the command that handed out the step, with the same ensemble and options, and add its --step-result.
     Keep --prompt-executor caller (or UNFURL_PROMPT_EXECUTOR=caller), or the rerun runs a prompt step with an agent CLI instead.

2. Run the prompt yourself.
   The step's ``instructions`` are the prompt, and its ``outputs_schema`` describes the answer.
   ``unfurl steps --output json`` prints both.

3. Run the same command again with ``--step-result``.
   Keep ``--prompt-executor caller``, or set ``UNFURL_PROMPT_EXECUTOR=caller``.

   .. code-block:: text

     $ unfurl --prompt-executor caller deploy ensemble.yaml --approve --step-result 'yvmdcqil={"outputs": {"product": 391}}'
     Job A6BU7v890000 completed in 0.103s: ok. 1 tasks (1 changed, 1 ok, 0 failed, 0 blocked, 0 unknown, 0 skipped):
              Task   Resource     Operation   Reason   Status   State       Changed  
       1 (success)   calculator   configure   add      OK       configur…   Yes   

   The ``product`` output sets the ``product`` attribute through its ``mapping``, as in agent mode.

A result can also carry ``usage``, a map of meter to amount, beside ``outputs`` or ``error``.
Unfurl adds it to the job's usage as if the operation reported it:
``--step-result 'yvmdcqil={"outputs": {"product": 391}, "usage": {"input_tokens": 1200}}'``.
An ``error`` result can carry ``usage`` too.
A budget never pauses a prompt operation in caller mode, because the caller does the work.

Without ``--prompt-executor caller``, the rerun in step 3 runs the agent instead of applying your result.
Unfurl logs a warning that says the operation ran without the result.
See `Reporting a result` for how ``--step-result`` works.

.. _prompt_access:

Prompt access
-------------

A prompt runs an agent with your credentials, and a blueprint can write any prompt.
``access`` limits what the agent may do.
Each level passes these flags:

.. list-table::
   :header-rows: 1

   * - ``access``
     - ``claude``
     - ``codex``
     - ``agy``
   * - ``none``
     - ``--tools "" --strict-mcp-config``
     - ``--sandbox read-only``
     - ``--mode plan``
   * - ``read``
     - ``--tools Read,Grep,Glob --strict-mcp-config``
     - ``--sandbox read-only``
     - ``--mode plan``
   * - ``write``
     - ``--permission-mode acceptEdits``
     - ``--sandbox workspace-write``
     - ``--mode accept-edits --sandbox``
   * - ``full``
     - ``--dangerously-skip-permissions``
     - ``--dangerously-bypass-approvals-and-sandbox``
     - ``--dangerously-skip-permissions``

Some limits are weaker than they look:

* ``codex`` and ``agy`` can't turn off their tools. At ``none`` they run read-only (``codex``) or in plan mode (``agy``), and Unfurl logs a warning.
* ``read`` doesn't confine ``codex`` or ``agy`` to the project. Don't grant ``read`` to an untrusted blueprint on these providers.
* Only ``claude`` enforces ``allowed_tools``. On the other providers Unfurl logs a warning, ignores the list and applies ``access``.
* With ``claude``, ``allowed_tools`` adds each tool's name to the tools that ``none`` and ``read`` allow, and passes the list to ``--allowedTools``.

To cap the access that blueprints can request, set the ``UNFURL_PROMPT_MAX_ACCESS`` environment variable to ``none``, ``read``, ``write`` or ``full`` in the environment you run Unfurl in, such as your shell or a CI job.
Unfurl reads it when a job starts.
The ``max_access`` setting in the environment's `ai<prompt_ai_settings>` section also caps access.
If both are set, the lower one applies.
Nothing in a blueprint or an ensemble can change it: not an operation's ``environment``, the ensemble's ``environment: variables``, or a property's ``env_vars``.
If a prompt asks for more, Unfurl lowers its access to the cap and logs a warning.
An unknown level in ``access`` or in the cap fails the task.

Under a cap below ``full``:

* Unfurl ignores ``allowed_tools``, and logs a warning.
* Unfurl checks the command an agent CLI runs.
  The command comes from Unfurl's built-in template, or from the environment's `ai<prompt_ai_settings>` section,
  with the ``--prompt-executor`` arguments and ``extra_flags`` added.
  If the command lacks the access flags, or has a flag that turns off the agent's permission checks, the task fails.
* The task fails for a provider you add, because Unfurl can't limit it.

The cap limits what an agent may do with your credentials.
It isn't a sandbox for a project you don't trust.
A blueprint's shell operations, and the project's `unfurl.yaml`, run with the same credentials,
and a blueprint can send them anywhere.

.. code-block:: shell

  UNFURL_PROMPT_MAX_ACCESS=read unfurl deploy

.. _shell_configurator:

Shell
=====

The ``Shell`` configurator executes a shell command.

Inline shell script example
---------------------------

This example executes an inline shell script and uses the ``cwd`` and ``shell`` input options.

.. tab-set-code::

  .. code-block:: YAML

      apiVersion: unfurl/v1.0.0
      kind: Ensemble
      spec:
        service_template:
          topology_template:
            node_templates:
              shellscript-example:
                type: tosca:Root
                interfaces:
                  Standard:
                    configure:
                      implementation: |
                        if ! [ -x "$(command -v testvars)" ]; then
                          source testvars.sh
                        fi
                      inputs:
                          cwd: '{{ "project" | get_dir }}'
                          keeplines: true
                          # our script requires bash
                          shell: '{{ "bash" | which }}'

  .. literalinclude:: ./examples/configurators-4.py
    :language: python


Example with artifact
---------------------

Declaring an artifact of a type that is associated with the shell configurator
ensures Unfurl will install the artifact if necessary, before it runs the command.

.. tab-set-code::

  .. literalinclude:: ./examples/configurators-5.yaml
    :language: yaml

  .. literalinclude:: ./examples/configurators-5.py
    :language: python

An ``unfurl.artifacts.ShellExecutable`` artifact declares most of the inputs below as properties,
including ``background``, ``initial_sleep`` and ``poll``, so you can set them on the artifact
instead of on each operation that uses it. An operation's inputs override the artifact's properties.
Changing ``background``, ``initial_sleep`` or ``poll`` doesn't make Unfurl treat the operation as changed.

Inputs
------

  :command: (*required*) The command to execute It can be either a string or a list of command arguments.
  :arguments: A map of arguments to pass to the command.
  :cwd:  Set the current working directory to execute the command in.
  :dryrun: During a during a dryrun job this will be either appended to the command line
           or replace the string ``%dryrun%`` if it appears in the command. (``%dryrun%`` is stripped out when running regular jobs.)
           If not set, the task will not be executed at all during a dry run job.
  :shell: If a string, the executable of the shell to execute the command in (e.g. ``/usr/bin/bash``).
          A boolean indicates whether the command if invoked through the default shell or not.
          If omitted, it will be set to true if ``command`` is a string or false if it is a list.
  :echo: A boolean that indicates whether or not should be standard output (and stderr)
         should be echoed to Unfurl's stdout while the command is being run.
         If omitted, true unless running with ``--quiet``.
         (Doesn't affect the capture of stdout and stderr.)
         While the command runs, its stdout and stderr are in two files next to the job's log,
         so you can follow them. Unfurl logs their paths when it starts the command.
         It keeps them if the command fails or the output is long, and removes them otherwise.
  :input: Optional string to pass as stdin.
  :keeplines: (*Default: false*) If true, preserve line breaks in the given command.
  :background: (*Default: false*) If true, run the command in the background using a non-blocking subprocess.
               The task will yield control back to the job loop so other tasks can run concurrently,
               and periodically resume to check if the process has completed.
  :initial_sleep: (*Default: 0*) Seconds to wait for the background process to complete before
                  yielding control. If the process finishes within this time, it completes synchronously
                  without entering the resume loop. Capped by the task timeout if set.
                  Only used when ``background`` is true.
  :poll: (*Default: 0*) Minimum seconds between polling cycles when running in background mode.
         If 0, the task resumes on the next job loop cycle. Set this to reduce overhead for
         commands that are expected to take a while. Only used when ``background`` is true.
  :stop_grace_period: (*Default: 5, or 60 if the command is helm, terraform or tofu*) Seconds (may be fractional, e.g. 0.5) to wait for the command to exit
                      after SIGTERM. When the command times out, or the job is cancelled or interrupted,
                      Unfurl sends it SIGTERM, then SIGKILL if it's still running after this period.
                      This lets commands like ``tofu`` stop their own child processes. Set to 0 to send SIGKILL immediately.
                      A command can therefore run for up to ``timeout`` plus this period.
                      With ``shell: true`` (the default if ``command`` is a string), SIGTERM is sent to the shell:
                      a single command is usually run in place of the shell so it receives the signal,
                      but the child processes of a multi-command script don't, unless the script traps TERM and forwards it.
  :done: As as `done` defined by the `Template` configurator.
  :outputsTemplate: A `Jinja2 template<Ansible Jinja2 Templates>` or runtime expression that is processed after shell command completes, with same variables as ``resultTemplate``. The template should evaluate to a map to be used as the operation's outputs or null to skip.
  :resultTemplate: A `Jinja2 template<Ansible Jinja2 Templates>` or runtime expression that is processed after shell command completes, it will have the following template variables:

.. _resulttemplate:

Result template variables
-------------------------
All values will be either string or null unless otherwise noted.

  :success: *true* unless an error occurred or the returncode wasn't 0
  :cmd: (string) The command line that was executed
  :stdout:
  :stderr:
  :returncode: Integer (Null if the process didn't complete)
  :error: Set if an exception was raised
  :timeout: (Null unless a timeout occurred)

The processing of the ``resultTemplate`` is equivalent to passing its resulting YAML to `update_instances`.

Outputs
-------

No outputs are set unless ``outputsTemplate`` is present.

Template
=========

The template configurator lets you implement an operation entirely within the template.

Inputs
------

  :run:  Sets the ``result`` of this task.
  :dryrun: During a ``--dryrun`` job used instead of ``run``.
  :done:  If set, a map whose values are passed as arguments to :py:meth:`unfurl.configurator.TaskView.done`.
          Embedded runtime expressions can access the previous value of those arguments as variables.
  :resultTemplate: A Jinja2 template or runtime expression that is processed with results of ``run`` as its variables.

Outputs
-------

Operation outputs are set from the `outputs<operation_outputs>` key on the ``done`` input if present.

.. _terraform:

Terraform
==========

The Terraform configurator will be invoked on any `node template` with the type :ref:`unfurl.nodes.Installer.Terraform<unfurl_types>`.
It can also be used to implement any operation regardless of the node type by setting the ``implementation`` to ``Terraform``.
It runs `OpenTofu <https://opentofu.org>`_ (``tofu``), invoking the appropriate command (e.g "apply" or "destroy") based on the job's workflow.
If OpenTofu 1.13.1 isn't on the ``PATH``, Unfurl installs it with asdf; this applies to every tool Unfurl installs with asdf (Helm, kubectl, kompose...), so an image that already has the pinned versions needs no asdf.
Deployments created by HashiCorp Terraform keep running ``terraform`` if it's installed (see `Migrating from Terraform`_).
Unfurl requires OpenTofu 1.6 or later (1.12 or later is recommended).

Unless you set the ``stateLocation`` input parameter to "remote", the Terraform configurator manages the Terraform state file itself
and commits it to the ensemble's repository so you don't use Terraform's remote state -- it will be self-contained and sharable like the rest of the Ensemble.
Any sensitive state will be encrypted using Ansible Vault.

During a ``--dryrun`` job the configurator will validate and generate the Terraform plan but not execute it. You can override this behavior with the ``dryrun_mode`` input parameter and you can specify dummy outputs to use with the ``dryrun_outputs`` input parameter.

You can use the ``unfurl.nodes.Installer.Terraform`` node type with your node template to the avoid boilerplate and set the needed inputs.

Example
-------

.. tab-set-code::

  .. literalinclude:: ./examples/configurators-6.yaml
    :language: yaml

  .. literalinclude:: ./examples/configurators-6.py
    :language: python

Inputs
------

  :main: The contents of the root Terraform module or a path to a directory containing the Terraform configuration. If it is a directory path, the configurator will treat it as a local Terraform module. Otherwise, if ``main`` is a string it will be treated as HCL and if it is a map, it will be written out as JSON. (See the note below about HCL in YAML.) If omitted, the configurator will look in ``get_dir("spec.home")`` for the Terraform configuration.
  :tfvars: A map of Terraform variables to passed to the main Terraform module or a string equivalent to ".tfvars" file.
  :stateLocation: If set to "secrets" (the default) the Terraform state file will be encrypted and saved into the instance's "secrets" folder.
                  If set to "artifacts", it will be saved in the instance's "artifacts" folder with only sensitive values encrypted inline.
                  If set to "remote", Unfurl will not manage the Terraform state at all.
  :command: The executable to run, overriding Unfurl's choice of ``tofu`` or ``terraform`` (see `Migrating from Terraform`_).
            Set it to ``tofu`` to migrate a Terraform deployment while Terraform is installed.
            Unfurl won't install anything else you name here, and you're responsible for keeping the deployment's Terraform state compatible with it:
            Unfurl doesn't stop a deployment that OpenTofu has already migrated from being run by Terraform.
  :dryrun_mode: How to run during a dry run job. If set to "plan" just generate the Terraform plan. If set to "real", run the task without any dry run logic. Default: "plan"
  :dryrun_outputs: During a dry run job, this map of outputs will be used simulate the task's outputs (otherwise outputs will be empty).
  :resultTemplate: A Jinja2 template or runtime expression that is processed with the Terraform state JSON file as its variables as well as the `resultTemplate` variables documented above for `Shell`.
     See the Terraform providers' schema documentation for details but top-level keys will include "resources" and "outputs".

Outputs
-------

Specifies which outputs defined by the Terraform module that will be set as the operation's outputs. If omitted and the Terraform configuration is specified inline, all of the Terraform outputs will be included. But if a Terraform configuration directory was specified instead, its outputs need to be declared here to be exposed.

``tfvar`` and ``tfoutput`` Metadata
-----------------------------------

You can automatically map properties and attributes to a Terraform variables and outputs by setting ``tfvar`` and ``tfoutput`` keys in the property and attribute metadata, respectively. For example:

.. tab-set-code::

  .. literalinclude:: ./examples/configurators-6b.yaml
    :language: yaml

  .. literalinclude:: ./examples/configurators-6b.py
    :language: python

Environment Variables
---------------------

If the ``TF_DATA_DIR`` environment variable is not defined it will be set to ``.terraform`` relative to the current working directory.

If ``TF_PLUGIN_CACHE_DIR`` is not defined it will be set to the ``plugin_cache_dir`` in OpenTofu's `CLI configuration <https://opentofu.org/docs/cli/config/config-file/>`_,
found the way OpenTofu finds it, or else to ``~/.terraform.d/plugin-cache``. Setting ``plugin_cache_dir = ""`` there leaves it unset.

Migrating from Terraform
------------------------

Earlier Unfurl releases ran HashiCorp Terraform 1.1.4. For each deployment, Unfurl chooses what to run:

- If the ``command`` input is set, Unfurl runs it.
- If the deployment's Terraform state (or, if that has no resources or is remote, its committed ``.terraform.lock.hcl``) still references ``registry.terraform.io`` providers,
  and ``terraform`` is on the ``PATH``, Unfurl keeps running Terraform.
  The Unfurl Docker image ships Terraform 1.5.7, the last release under the MPL license.
- Otherwise, Unfurl runs OpenTofu. For a deployment created by Terraform, that migrates it.

To migrate a deployment while Terraform is installed, set ``command: tofu``.

When a deployment migrates:

- OpenTofu rewrites the provider addresses in the deployment's Terraform state and lock file from ``registry.terraform.io`` to ``registry.opentofu.org`` the first time it applies or destroys.
  For a deployment whose state Unfurl manages (``stateLocation`` "secrets" or "artifacts"), the updated ``terraform.tfstate.yaml`` and ``.terraform.lock.hcl`` are committed to the ensemble's repository.
- Until then, every plan, dry run and deployment that runs OpenTofu logs a warning that the run migrates the deployment.
- OpenTofu 1.10 and later keep the provider versions locked for ``hashicorp/*`` providers. Other providers, and every provider with OpenTofu before 1.10, resolve again to the newest version their constraints allow, so check the first plan for changes.
- The first ``tofu init`` on a Terraform lock file contacts registry.opentofu.org for the providers' checksums, even if they're in the plugin cache,
  so an air-gapped installation needs a `provider mirror <https://opentofu.org/docs/cli/config/config-file/#provider-installation>`_ to migrate.

**Upgrade every Unfurl installation that works on a migrated deployment** (CI runners, teammates, Unfurl Cloud) before deploying it with this release.
Older releases run Terraform 1.1.4, which can't run a migrated deployment reliably: Terraform tries to download the ``registry.opentofu.org`` providers the migrated state references and may fail, or rewrite the addresses back.
Deployments that haven't migrated aren't affected.

To revert a migration:

- If no infrastructure has changed since, ``git revert`` the commit that updated ``terraform.tfstate.yaml`` and ``.terraform.lock.hcl``.
- Otherwise, run ``terraform state replace-provider registry.opentofu.org/<namespace>/<type> registry.terraform.io/<namespace>/<type>`` for each provider.
- With ``stateLocation: remote``, Unfurl doesn't hold the state, so it can't be reverted with git. Back it up first (e.g. ``terraform state pull > backup.tfstate``) if you may need to go back.

OpenTofu versions:

- OpenTofu before 1.6 is rejected.
- Before 1.12, OpenTofu checks ``required_version`` in ``.tf`` files against its own version, so modules written for Terraform may be rejected. From 1.12 it checks ``required_version`` only in ``.tofu`` files.
  To constrain the OpenTofu version, put ``language { compatible_with { opentofu = ">= 1.12" } }`` in a file such as ``versions.tofu``, which Terraform ignores.
- Before 1.10, OpenTofu doesn't carry locked ``hashicorp/*`` provider versions over from a Terraform lock file.
- 1.6 to 1.11 no longer receive upstream security fixes.

Earlier releases installed Terraform with asdf and added a ``terraform 1.1.4`` line to the project's ``.tool-versions``.
That line keeps Terraform on the ``PATH``, so the project's Terraform deployments keep running Terraform 1.1.4; delete it to let them migrate.

Note on HCL in YAML
-------------------

The json representation of the Terraform's HashiCorp Configuration Language (HCL) is quite readable when serialized as YAML:

Example 1: variable declaration

.. code-block::

  variable "example" {
    default = "hello"
  }

Becomes:

.. code-block:: YAML

  variable:
    example:
      default: hello

Example 2: Resource declaration

.. code-block::

  resource "aws_instance" "example" {
    instance_type = "t2.micro"
    ami           = "ami-abc123"
  }

becomes:

.. code-block:: YAML

  resource:
    aws_instance:
     example:
      instance_type: t2.micro
      ami:           ami-abc123

Example 3: Resource with multiple provisioners

.. code-block::

  resource "aws_instance" "example" {
    provisioner "local-exec" {
      command = "echo 'Hello World' >example.txt"
    }
    provisioner "file" {
      source      = "example.txt"
      destination = "/tmp/example.txt"
    }
    provisioner "remote-exec" {
      inline = [
        "sudo install-something -f /tmp/example.txt",
      ]
    }
  }

Multiple provisioners become a list:

.. code-block:: YAML

  resource:
    aws_instance:
      example:
        provisioner:
          - local-exec
              command: "echo 'Hello World' >example.txt"
          - file:
              source: example.txt
              destination: /tmp/example.txt
          - remote-exec:
              inline: ["sudo install-something -f /tmp/example.txt"]

You can convert HCL to JSON and YAML using tools like `hcl2json <https://github.com/tmccombs/hcl2json>`_ and `yq <https://github.com/mikefarah/yq/>`_, for example:

.. code-block:: shell

  hcl2json main.tf | yq -P -oyaml

Expressing terraform modules as YAML or JSON instead of HCL exposes the terraform in a structured way, making it easier to provide extensibility.
For example, a derived node template or artifact could add or update terraform resources defined on the base type: In the example below, a derived type customizes its base type's ``main`` property without have to replace its entire definition.

.. code-block:: shell

  main: "{{ '.super::main' | eval | combine(SELF.custom_changes, recursive=True, list_merge='append_rp') }}"

Here we merge the base class's property using ``.super`` with a property called ``custom_changes`` using Ansible Jinja2's ``combine`` filter which lets you recursively merge maps and lists.

==================
Installers
==================

Installer node types already have operations defined.
You just need to import the service template containing the TOSCA type definitions and
declare node templates with the needed properties and operation inputs.

.. contents::
   :local:
   :depth: 1

.. _docker_configurator:

Docker
======

Required TOSCA import: ``configurators/templates/docker.yaml`` (in the ``unfurl`` repository)

unfurl.nodes.Container.Application.Docker
-----------------------------------------

TOSCA node type that represents a Docker container.

artifacts
~~~~~~~~~

  :image: (*required*) An artifact of type ``tosca.artifacts.Deployment.Image.Container.Docker``

By default, the configurator will assume the image is in `<https://registry.hub.docker.com>`_.
If the image is in a different registry you can declare it as a repository and have the ``image`` artifact reference that repository.

Inputs
-------

 :configuration:  A map that will included as parameters to Ansible's Docker container module
    They are enumerated `here <https://docs.ansible.com/ansible/latest/collections/community/docker/docker_container_module.html#ansible-collections-community-docker-docker-container-module#parameters>`_

Example
-------

.. tab-set-code::

  .. literalinclude:: ./examples/configurators-7.yaml
    :language: yaml

  .. literalinclude:: ./examples/configurators-7.py
    :language: python

DNS
====

The DNS installer support nearly all major DNS providers using `OctoDNS <https://github.com/octodns/octodns>`_.

Required TOSCA import: ``configurators/templates/dns.yaml`` (in the ``unfurl`` repository)

unfurl.nodes.DNSZone
---------------------

TOSCA node type that represents a DNS zone.

Properties
~~~~~~~~~~

  :name: (*required*) DNS hostname of the zone (should end with ".").
  :provider: (*required*) A map containing the `OctoDNS provider <https://github.com/octodns/octodns#supported-providers>`_ configuration
  :records: A map of DNS records to add to the zone (default: an empty map)
  :exclusive: Set to true if the zone is exclusively managed by this instance (removes unrecognized records) (default: false)

Attributes
~~~~~~~~~~

  :zone: A map containing the records found in the live zone
  :managed_records: A map containing the current records that are managed by this instance


unfurl.relationships.DNSRecords
-------------------------------

TOSCA relationship type to connect a DNS record to a DNS zone.
The DNS records specified here will be added, updated or removed from the zone when the relationship is established, changed or removed.

Properties
~~~~~~~~~~

  :records: (*required*) A map containing the DNS records to add to the zone.

Example
-------

.. tab-set-code::

  .. literalinclude:: ./examples/configurators-8.yaml
    :language: yaml

  .. literalinclude:: ./examples/configurators-8.py
    :language: python

.. _helm:

Helm
====

Requires Helm 3.14 or later, which will be installed automatically if missing.

Required TOSCA import: ``configurators/templates/helm.yaml`` (in the ``unfurl`` repository)

unfurl.nodes.HelmRelease
------------------------

TOSCA type that represents a Helm release.
Deploying or discovering a Helm release will add to the ensemble any Kubernetes resources managed by that release.

Requirements
~~~~~~~~~~~~

  :host: A node template of type ``unfurl.nodes.K8sNamespace``
  :repository: A node template of type ``unfurl.nodes.HelmRepository``

Properties
~~~~~~~~~~

  :release_name: (*required*) The name of the helm release
  :chart: The name of the chart (default: the instance name)
  :chart_values: A map of chart values

Inputs
~~~~~~
  All operations can be passed the following input parameters:

  :flags: A map of flags to pass to the ``helm`` command. Use ``null`` for a flag without a value, for example ``wait: null``.

An upgrade uses the new chart's defaults, the release's current values and ``chart_values``, in increasing precedence.
So a key removed from ``chart_values`` stays in the release, as do values set outside of Unfurl.
If you want the blueprint to be the whole truth, set ``flags: {reset-values: null}`` on the ``configure`` operation:
an upgrade then uses only the new chart's defaults and ``chart_values``.

To remove a key from a deployed release, set it to ``null`` in ``chart_values`` instead of deleting it.
Helm then drops the key, and the chart's default applies.
For example, after renaming a chart value from ``compressor`` to ``compression``:

.. code-block:: yaml

  chart_values:
    compression: gzip
    compressor: null

Keep the ``null`` until every ensemble that uses the blueprint has deployed the change.

An upgrade doesn't restore a field that someone deleted by hand from a live Kubernetes object,
if the chart renders that field the same way before and after the upgrade.
Helm only applies the difference between the old and new manifests.

unfurl.nodes.HelmRepository
---------------------------

TOSCA node type that represents a Helm repository.

Properties
~~~~~~~~~~

  :name: The name of the repository (default: the instance name)
  :url: (*required*) The URL of the repository


.. _kubernetes:

Kubernetes
==========

Use these types to manage Kubernetes resources.

unfurl.nodes.K8sCluster
-----------------------

TOSCA type that represents a Kubernetes cluster. Its attributes are set by introspecting the current Kubernetes connection (``unfurl.relationships.ConnectsTo.K8sCluster``).
There are no default implementations defined for creating or destroying a cluster.

Attributes
~~~~~~~~~~

 :apiServer: The url used to connect to the cluster's api server.

unfurl.nodes.K8sNamespace
-------------------------

Represents a Kubernetes namespace. Destroying a namespace deletes any resources in it.
Derived from ``unfurl.nodes.K8sRawResource``.

Requirements
~~~~~~~~~~~~

  :host: A node template of type ``unfurl.nodes.K8sCluster``

Properties
~~~~~~~~~~

  :name: The name of the namespace.


unfurl.nodes.K8sResource
------------------------

Requirements
~~~~~~~~~~~~

  :host: A node template of type ``unfurl.nodes.K8sNamespace``

Properties
~~~~~~~~~~

  :definition: (map or string) The YAML definition for the Kubernetes resource.

Attributes
~~~~~~~~~~

  :apiResource: (map) The YAML representation for the resource as retrieved from the Kubernetes cluster.
  :name: (string) The Kubernetes name of the resource.

Removing a field
~~~~~~~~~~~~~~~~

Unfurl patches a resource that already exists.
So a field you delete from ``definition`` stays on the live resource.
To remove it, set it to ``null`` in the definition and deploy:

.. code-block:: yaml

  definition:
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: settings
    data:
      new_name: "1"
      old_name: null

Keep the ``null`` until every ensemble that uses the blueprint has deployed the change.

Jobs
~~~~

If the definition is a Kubernetes Job, its status is "ok" when the Job completes, "error" when it fails and "pending" until then.
Unfurl only does this if the Job is the definition's only resource.

By default, deploying a Job doesn't wait for it to finish. Resources that depend on the Job are blocked until it is "ok": if it's still running, their tasks don't run and the deploy's status is "error". Deploy again after the Job completes, or wait for it. To wait, set ``wait`` without a ``wait_condition``:

.. code-block:: yaml

  interfaces:
    Standard:
      operations:
        configure:
          inputs:
            configuration:
              wait: true
              wait_timeout: 7200  # in seconds, default: 120

If the Job doesn't finish in time, the task fails, the Job keeps running and its status is "unknown". The next deploy checks it again.

Unfurl doesn't rerun a failed Job. To run it again, delete it or change its name.

If a completed Job is deleted, ``unfurl check`` reports it as "absent" and the next deploy creates it again, so it runs again.
For a Job that isn't safe to run twice, such as a database restore:

* Use the type ``unfurl.nodes.K8sJobResource`` and set its ``run_once`` property to true. Once Unfurl has recorded that the Job completed, its status stays "ok" if it's deleted and a deploy doesn't create it again, even if its namespace was deleted and rebuilt. To run it again, deploy it with ``--force``. Changing its definition or tearing it down also lets a deploy create it again.
* Don't set ``ttlSecondsAfterFinished``. If the Job is deleted before Unfurl records that it completed, a deploy creates it again.
* Set ``backoffLimit: 0`` and ``restartPolicy: Never``, so that Kubernetes doesn't retry it.
* Have its script check whether it already ran, because Kubernetes can occasionally start a pod twice.

Tearing down an ensemble skips resources that are "pending", so run ``unfurl check`` first if a Job was still running.

unfurl.nodes.K8sJobResource
---------------------------

Represents a Kubernetes Job. Derived from ``unfurl.nodes.K8sResource``. Its definition must be one Job.

Properties
~~~~~~~~~~

  :run_once: (boolean) Don't create the Job again if it's deleted after it completed. Default: false

unfurl.nodes.K8sSecretResource
------------------------------

Represents a Kubernetes secret. Derived from ``unfurl.nodes.K8sResource``.

Requirements
~~~~~~~~~~~~

  :host: A node template of type ``unfurl.nodes.K8sNamespace``

Properties
~~~~~~~~~~

  :data: (map) Name/value pairs that define the secret. Values will be marked as sensitive.

Attributes
~~~~~~~~~~

  :apiResource: (map) The YAML representation for the resource as retrieved from the Kubernetes cluster.  Data values will be marked as sensitive.
  :name: (string) The Kubernetes name of the resource.

unfurl.nodes.K8sRawResource
---------------------------

A Kubernetes resource that isn't part of a namespace.

Requirements
~~~~~~~~~~~~

  :host: A node template of type ``unfurl.nodes.K8sCluster``

Properties
~~~~~~~~~~

  :definition: (map or string) The YAML definition for the Kubernetes resource.

Attributes
~~~~~~~~~~

  :apiResource: (map) The YAML representation for the resource as retrieved from the Kubernetes cluster.
  :name: (string) The Kubernetes name of the resource.

.. _discover_k8s_resource:

Discovering a resource
----------------------

To use a Kubernetes resource that your ensemble doesn't create, add the ``discover`` directive to its template.
Unfurl then looks the resource up instead of creating it.
If the definition has labels, Unfurl looks for a resource with those labels.
Unfurl saves what it finds in the ``apiResource`` attribute.

The resource might not exist yet when Unfurl looks, for example if a DaemonSet adds the label later.
To keep looking, set ``wait`` in the ``configuration`` input:

.. code-block:: yaml

  labeled_node:
    type: unfurl.nodes.K8sRawResource
    directives: [discover]
    requirements:
      - host: cluster
    properties:
      definition:
        apiVersion: v1
        kind: Node
        metadata:
          labels:
            example.com/ready: "true"
    interfaces:
      Install:
        operations:
          discover:
            inputs:
              configuration:
                wait: true
                wait_timeout: 600  # in seconds, default: 120
                wait_sleep: 10     # seconds between attempts, default: 5

Unfurl continues as soon as it finds the resource.
If it doesn't find one in time, the instance's status is "absent" and the tasks that depend on it are blocked.

In a dry run
~~~~~~~~~~~~

A dry run (``unfurl deploy --dryrun``) also looks up the resource, because that only reads from the cluster.
It only contacts a cluster that the connection sets, with a host, a context or its own ``KUBECONFIG`` property.
It never uses kubectl's current context.

If the dry run can't look up the resource, or doesn't find it, it logs a warning.
It then continues as if it had discovered the resource, but ``apiResource`` is empty.
To give the tasks that depend on it something to read, set the ``dryrun_resource`` input:

.. code-block:: yaml

  discover:
    inputs:
      dryrun_resource:
        metadata:
          name: a-node

The dry run merges that map with the definition and doesn't contact the cluster.

.. _sup:

Supervisor
==========

`Supervisor <http://supervisord.org>`_ is a light-weight process manager that is useful when you want to run local development instances of server applications.

Required TOSCA import: ``configurators/templates/supervisor.yaml`` (in the ``unfurl`` repository)

unfurl.nodes.Supervisor
-----------------------

TOSCA type that represents an instance of Supervisor process manager. Derived from ``tosca.nodes.SoftwareComponent``.

properties
~~~~~~~~~~

 :homeDir: (string) The location the Supervisor configuration directory (default: ``{get_dir: local}``)
 :confFile: (string) Name of the confiration file to create (default: ``supervisord.conf``)
 :conf: (string) The `supervisord configuration <http://supervisord.org/configuration.html>`_. A default one will be generated if omitted.

unfurl.nodes.ProcessController.Supervisor
-----------------------------------------

TOSCA type that represents a process ("program" in supervisord terminology) that is managed by a Supervisor instance. Derived from ``unfurl.nodes.ProcessController``.

.. _sup_requirements:

requirements
~~~~~~~~~~~~

  :host: A node template of type ``unfurl.nodes.Supervisor``.

properties
~~~~~~~~~~

  :name: (string) The name of this program.
  :program: (map) A map of `settings <http://supervisord.org/configuration.html#program-x-section-values>`_ for this program.


.. _configurators-artifacts:

=============
Artifacts
=============

Instead of setting an operation's `implementation` to a configurator, you can set it to an `artifact <tosca_artifacts>`.
Using an artifact allows you to reuse an implementation with more than one operation. For example, you can create artifacts for specific Terraform modules, Ansible playbooks, or executables.

You define an ``execute`` operation on an artifact's type or template definition to specify the inputs and outputs that can be passed to the artifact's configurator. How the inputs and outputs are used depends on the artifact's type. For example, with a Terraform module artifact, its inputs will be used as the Terraform module's variables and its outputs the Terraform module's outputs. Or with a shell executable artifact, the inputs specify the command line arguments passed to the executable.

The example below declares an artifact that represents a shell script and shows how an operation can invoke the artifact and pass values to it.

.. tab-set-code::

  .. literalinclude:: ./examples/artifact2.py
    :language: python

  .. literalinclude:: ./examples/artifact2.yaml
    :language: yaml

Like other TOSCA operations, when generating TOSCA YAML, Unfurl looks at the execute method's signature to determine its TOSCA inputs and outputs. So in simple cases the method can be a no-op. In more complex cases, you can use the method to validate or transform the inputs before they are passed to the configurator. In that case, you can a call `set_inputs` in the method body, which will force the method to be invoked at runtime when the operation's task is created in a job's `planning stage <Job Lifecycle>`.
Or you could implement completely custom behavior by having the execute method return a run method using the pattern shown in this `example <Orchestrator Integration>`.

Arguments
=========

When a node operation invokes its implementation artifact's ``execute`` operation, Unfurl looks for an operation input named ``arguments`` to pass as the ``execute`` operation's inputs.
This should be dictionary whose keys and values corresponds to the ``execute`` operation's input specification.

If an ``arguments`` input isn't explicitly declared, it will be synthesized from the following sources (listed here from lowest to highest merge order):

* Default input values defined for the execution operation.
* Properties on the node template and on the implementation artifact if they have matching ``input_match`` metadata keys in their definitions (see `Shared Properties`).
* The operation's inputs whose names are listed in the operation's ``arguments`` metadata key, if set. The Python DSL generates this based on the operation method's call to the ``execute`` method, as shown in the example above.
* If the ``arguments`` metadata key is missing, operation inputs whose name matches execute a operation's input name or one of the above matching property names.

Shared Properties
=================

In the Python DSL, TOSCA types can inherit from :py:class:`tosca.ToscaInputs` and  :py:class:`tosca.ToscaOutputs` classes using multiple inheritance and their inherited fields will be will be treated as TOSCA properties and attributes respectively. If an execute operation declares ToscaInputs subclass as a parameter in its method signature, any node or artifact that inherited that ToscaInputs class will have those properties automatically passed as arguments. This way implementation definitions stay in sync with the nodes that use them.

In YAML, you can do the equivalent by adding a ``input_match`` metadata key to those properties to indicate they should be treated as arguments to operations. When invoking an operation, any property on the node or on the implementation artifact has that set will be added arguments. Its value can be a boolean or the name of an artifact to indicate that it should only be passed as arguments to operations that use that artifact. You can also control with properties are passed as arguments by adding an ``input_match`` metadata key to the artifact ``execute`` interface's metadata -- if set, only properties with matching ``input_match`` values will be set. Similarly, you can set the ``output_match`` metadata key to map operation outputs to node attributes, as an alternative to declaring an :tosca_spec:`attribute mapping<_Toc50125291>` on an operation. The YAML generated by the Python DSL uses that mechanism as the example below shows:

.. tab-set-code::

  .. literalinclude:: ./examples/shared-properties.py
    :language: python

  .. literalinclude:: ./examples/shared-properties.yaml
    :language: yaml

Abstract Artifacts
==================

An artifact type that has ``execute`` operation without defining its implementation is an abstract artifact.  This way you can define abstract artifact types that only define the inputs and outputs they expect when set as an operation implementation.

Artifacts can provide a concrete implement of an abstract artifact type providing a "execute" operation or by using multiple inheritance to inherit both the abstract artifact type and a concrete artifact type like ``unfurl.artifacts.TerraformModule``.

This way a node type can declare operations with abstract artifacts and node templates or a node subclass can set a concrete artifact without having to reimplement the operations that use it -- with the assurance that a Python static type checker will verify that the operation signatures are compatible.

The example below defines a node type specifies the abstract artifact type its configuration operation will use and a node template that uses a concrete artifact that implements the abstract artifact type.

.. tab-set-code::

  .. literalinclude:: ./examples/artifact3.py
    :language: python

  .. literalinclude:: ./examples/artifact3.yaml
    :language: yaml

Abstract Operations
===================

Instead of setting the name of artifact to an operation's implementation, you can just declare an artifact type and the orchestrator will select an artifact that implements that type.
If multiple artifacts match it is an error but you can interface requirements to filter out artifacts that are incompatible with the current environment.

This way you can provide multiple implementations for a single operation and have the correct one selected based on the current environment.

In the example below, if an aws :std:ref:`connection <connections>` is defined in the ensemble's `environment` then the ``aws_implementation`` artifact will be selected as ``configure`` operation's implementation. Otherwise the ``default_implementation`` artifact will be used.

.. tab-set-code::

  .. literalinclude:: ./examples/artifact4.py
    :language: python

  .. literalinclude:: ./examples/artifact4.yaml
    :language: yaml