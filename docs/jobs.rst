==================
Jobs and Workflows
==================

.. contents::
   :local:

The core behavior of Unfurl is to run a :std:ref:`Job` that executes a `workflow` on a given topology instance.

There are two fundamental workflows ("normative workflows" in TOSCA terminology):
`deploy`, which installs the topology, and `undeploy<teardown>`, which uninstalls it.

There are also :ref:`check` and  :std:ref:`discover` workflows which update the status of instances the based on their current live state.

Each of these workflows can be triggered with the equivalently named  :cli:`commands<unfurl-deploy-commands>`. You can run `custom workflows <Ad-hoc Jobs>` using :cli:`unfurl run<unfurl-run>`. You can preview a workflow plan with :cli:`unfurl plan<unfurl-plan>`.

Job Lifecycle
==============

When a command that invokes a workflow is executed (`deploy`, `undeploy<teardown>`, :ref:`check`,  :std:ref:`discover` and :ref:`run`)
a job is created and run. Running a job entails these steps:

1. YAML parsed and :ref:`merge directives<yaml_merge_directives>` are processed, including converting `Python DSL<A TOSCA Python-based DSL>` code to TOSCA YAML.
2. Schema is validated and model instantiated. The command will exit if there are errors.
3. A plan is constructed based on the selected workflow and job options (use :cli:`unfurl plan<unfurl-plan>` command to preview) and the job begins.
4. If planned tasks require local dependencies to be installed, such as tool artifacts, install them by running an external job (in `the localhost ensemble`, if defined).
5. For each operation a task is generated and `rendered<render>`. during which the operation's :std:ref:`inputs` are lazily evaluated
   and dependencies are tracked if referenced, including Unfurl expressions, TOSCA functions, and template strings.
   Errors are expected while a task renders, because a value it needs may not exist yet.
   So while a task renders, Unfurl logs its warnings and errors at the verbose level, prefixed
   ``Rendering task <operation> for <instance> (errors expected):``. Run the command with ``-v`` to see them.
6. The plan is updated to reflect any new dependencies detected and a plan summary is printed. Any operations whose rendering depended on live attributes will be deferred until those attributes are set when the task is executed. The job will exit now if there are unrecoverable errors or if you are running the :cli:`unfurl plan<unfurl-plan>` command.
7. Execute the plan. You will be prompted to approve the plan summary unless the ``--approve`` flag was used. As it runs, it tracks dependencies and changes to resource attributes and status.
8. Re-execute steps 5 and 6 to render and run any deferred operations if needed. Repeat until all operations complete.
9. If an operation waits for a result from outside the job, the job doesn't run it to completion and ends with the status ``pending``. See `Waiting for a result`.
10. After the job completes, `ensemble.yaml` is updated with any changes to its instances status. It's ``jobs`` folder with have new `job.yaml` file and associated log files.
11. If the ``--commit`` flag was set, the ensemble's git repository will see a new commit containing changes to any files touched by the job, along with commits to any other project repositories that had changes to it. And if the ``--push`` flag was set, the commits will be automatically pushed.

After the job finishes, a summary is printed showing the results of each operation along with any `outputs` defined in the model.

.. figure:: images/job-summary.png
   :align: center

   Example deploy job output

The job summary table has the following columns:

  :Task: Whether the task succeeded, failed, skipped (because it wasn't needed), blocked (because a dependent task didn't run or succeed), or waiting (because it needs a result from outside the job, see `Waiting for a result`).
  :Resource: The resource that was the target of the task.
  :Operation: The TOSCA :ref:`operations<operation>` the task was executing.
  :Reason: `Reason` the plan include this task.
  :Status: The `status <Operational status and state>` of the resource after the task ran (which is orthogonal to the task's status -- a task can run successfully even if the resource remains in a error state).
           If the local status of the resource is different from its effective status, (ie. its status with its dependencies' statuses considered) both will be displayed (local first).
  :State: The resource `state <Node state>` after the task ran.
  :Changed: Whether the task modified or recorded a change to a resource.

You can also output this table as json using the :cli:`--output<cmdoption-unfurl-deploy-output>` option.
If tasks are waiting, the summary line and the JSON ``job`` object include a ``waiting`` count, and the job's status is ``pending``.
In the JSON, a waiting task has ``"waiting": true``.
If the task handed out a step, the task also has a ``step`` object.
The top-level ``pending_steps`` list holds the `pending steps<Pending step>` that this job's waiting tasks handed out.

Waiting for a result
====================

Some operations can't finish inside the job. A person has to approve a change, or an agent has to do some work.
Such an operation *waits*: it ends without finishing and without failing.
The operation hands a `pending step<Pending step>` to someone outside the job.
A later job takes the result and completes the operation.

What waiting does
~~~~~~~~~~~~~~~~~

When an operation waits:

* Its instance's status doesn't change.
  An instance that was ``ok`` stays ``ok``, and a new instance stays ``pending``.
  Its node state stays at the operation's in-progress state, such as ``configuring``.
* The instance's remaining operations in the workflow wait too.
  For example, when ``create`` waits, ``configure`` waits.
  The job summary says "an earlier operation is waiting for a result".
* A task waits too when its instance requires the waiting instance.
  The job summary says "it requires an instance that is waiting for a result".
  Check and discover jobs don't hold these tasks back.
* A task waits when it reads an attribute of the waiting instance.
* The job ends with the status ``pending``.
  The summary counts the tasks that wait.

A task that fails is different: the tasks that depend on it are blocked.

The next job runs the waiting operation again.
This works for ``create``, ``configure``, a reconfigure (update), ``delete`` and ``check``.
A waiting operation records no change, so change detection selects it again.

If a ``teardown`` job deletes an instance, the instance's other pending steps go with it.

Exit code 65
~~~~~~~~~~~~

Set the :cli:`--jobexitcode<cmdoption-unfurl-deploy-jobexitcode>` option to ``abort``, ``error`` or ``degraded``.
Then a job that ends with waiting tasks and no failed tasks exits with code 65.
A job with a failed task exits with 64 as usual.
Use code 65 in a script to tell "waiting for a result" from "failed".

With ``abort``, a failed task doesn't change the exit code.
The command exits with 64 only if the job couldn't go ahead: Unfurl couldn't create or render its tasks, a critical task failed, or the job timed out.
Use ``unfurl plan --jobexitcode abort`` in a script to check that a plan has no errors.
By default (``never``), the command exits with 64 only if there is an unexpected error in Unfurl, or if uncommitted files or ``--expect-plan`` stop the job.

A job run with ``--commit`` or ``--dirty=abort`` doesn't start if the project's repositories have uncommitted or untracked files.
Files that jobs write, such as the project's ensembles and their ``changes`` folders, don't count.
Commit or stash the other files, or use ``--dirty=ok`` to run anyway.
With ``--commit``, that also commits the other files in the ensemble's folder.

Pending steps
~~~~~~~~~~~~~

A waiting operation can hand out a *pending step*.
A pending step has instructions for someone to carry out.
It also has a JSON Schema for the outputs they report back.
Unfurl saves the step in the instance's status in ``ensemble.yaml``, under ``pending_steps``, keyed by interface and operation:

.. code-block:: YAML

  status:
    instances:
      dns:
        pending_steps:
          Standard.configure:
            step_id: i4cywoes
            changeId: A6C1DiqX0001
            kind: manual
            workflow: deploy
            instructions: "Approve the DNS change, then report the ticket number."
            outputs_schema:
              type: object
              properties:
                ticket:
                  type: string
              required:
              - ticket
              additionalProperties: false

``changeId`` is the change ID of the task that handed out the step, as the job's change records give it.
``workflow`` is the workflow of that job.
The step doesn't repeat its instance, interface or operation: its place says them.
``unfurl steps``, ``unfurl status`` and a job's summary add them back when they list the step.

The step's ``kind`` says who carries it out: ``manual`` for a person, or ``prompt`` for an agent.
A `prompt operation in caller mode<Caller mode>` hands out a ``prompt`` step.

The ``step_id`` stays the same each time the operation hands out the step.
It changes when the ensemble, the target, the operation, the instructions or the schema change.
A result reported for the old ``step_id`` doesn't apply to the new step.
Your own IDs differ from the ones in these examples.

If a job's installation of an operation's tools waits, that step shows in ``unfurl steps`` too.
The job stops before it runs any task, and ends ``pending``.

This example uses a configurator that waits for a person.
To write one, see :py:meth:`unfurl.configurator.TaskView.awaiting` and :py:meth:`unfurl.configurator.TaskView.step_result`.

.. tab-set-code::

  .. literalinclude:: ./examples/manual_step.yaml
    :language: yaml

  .. literalinclude:: ./examples/manual_step.py
    :language: python

Run a job.
The ``dns`` task waits, and the ``site`` task, which requires ``dns``, waits with it.
Unfurl prints the step, and with ``--jobexitcode error`` the command exits with 65:

.. code-block:: text

  $ unfurl deploy ensemble.yaml --approve --jobexitcode error
  Job A6C1DiqX0000 completed in 0.052s: pending. 2 tasks (0 changed, 0 ok, 0 failed, 0 blocked, 2 waiting, 0 unknown, 0 skipped):
   ────────────────────────────────────────────────────────────────────────────── 
           Task   Resource   Operation   Reason   Status    State        Changed  
   ────────────────────────────────────────────────────────────────────────────── 
    1 (waiting)   dns        configure   add      PENDING   configuri…   No    
   Output: Approve the DNS change, then report the ticket number.                   
   ────────────────────────────────────────────────────────────────────────────── 
    2 (waiting)   site       configure   add      PENDING   configuri…   No    
   Output: it requires an instance that is waiting for a result                     
   ────────────────────────────────────────────────────────────────────────────── 
  1 step is waiting for a result:
    configure on dns, manual step i4cywoes:
      Approve the DNS change, then report the ticket number.
      Result: --step-result i4cywoes='{"outputs": {"ticket": "..."}}'
  To report a result, rerun the command that handed out the step, with the same ensemble and options, and add its --step-result.

The summary tells you how to report the result.
``Result:`` shows the ``--step-result`` option to add, and ``...`` marks the outputs to fill in.

Listing steps
~~~~~~~~~~~~~

The :cli:`unfurl steps<unfurl-steps>` command lists an ensemble's pending steps.
It prints the same text as the job.
With ``--output json`` it prints a list of the steps:

.. code-block:: text

  $ unfurl steps ensemble.yaml --output json
  [
    {
      "step_id": "i4cywoes",
      "target": "dns",
      "workflow": "deploy",
      "interface": "Standard",
      "operation": "configure",
      "instructions": "Approve the DNS change, then report the ticket number.",
      "outputs_schema": {
        "type": "object",
        "properties": {
          "ticket": {
            "type": "string"
          }
        },
        "required": [
          "ticket"
        ],
        "additionalProperties": false
      },
      "kind": "manual",
      "changeId": "A6C1DiqX0001"
    }
  ]

With no pending steps, the command prints "No steps are waiting for a result." (and ``[]`` as JSON).

The :cli:`unfurl status<unfurl-status>` command also shows each pending step, under its instance.
With ``--output json``, the instance has a ``pending_steps`` list.

.. code-block:: text

  $ unfurl status ensemble.yaml
  TopologyInstance('root')  computed 
      NodeInstance('dns') pending configuring 
          configure is waiting for step i4cywoes: Approve the DNS change, then report the ticket number.
      NodeInstance('site') pending configuring 
          configure is paused (task 52dzrfi2)

Reporting a result
~~~~~~~~~~~~~~~~~~

Whoever carries out the step reports the result with the ``--step-result`` option of a job command.
The option takes ``STEP=JSON`` or ``STEP=@FILE``, where ``STEP`` is the ``step_id``.
You can repeat it to report several steps.

A result is one of these JSON objects:

* ``{"outputs": {...}}`` means the step succeeded. The outputs must match the step's ``outputs_schema``.
* ``{"error": "message", "modified": true}`` means the step failed. ``modified`` is ``true`` if the work changed the resource, ``false`` if it didn't, or ``null`` if you don't know.

Rerun the command that handed out the step, with the same ensemble and options, and add ``--step-result``.
The job always runs the operation that owns the step.
It runs the operation even when change detection doesn't select it.
A filter such as ``--instance`` can still leave the operation out.

.. code-block:: text

  $ echo '{"outputs": {"ticket": "T-42"}}' > result.json
  $ unfurl deploy ensemble.yaml --approve --jobexitcode error --step-result i4cywoes=@result.json
  Job A6C1DiwK0000 completed in 0.053s: ok. 2 tasks (2 changed, 2 ok, 0 failed, 0 blocked, 0 unknown, 0 skipped):
   ────────────────────────────────────────────────────────────────────────────── 
            Task   Resource   Operation   Reason   Status   State        Changed  
   ────────────────────────────────────────────────────────────────────────────── 
     1 (success)   dns        configure   add      OK       configured   Yes   
   ────────────────────────────────────────────────────────────────────────────── 
     2 (success)   site       configure   add      OK       configured   Yes   
   Output: {'outputs': None, 'run': 'site'}                                         
   ────────────────────────────────────────────────────────────────────────────── 

The job runs the operation that owns the step and applies the result.
The configurator sets the ``ticket`` attribute from the outputs.
Unfurl removes the step from ``pending_steps``, and ``unfurl steps`` prints "No steps are waiting for a result."

If the result is an ``error``, the task fails.
Unfurl uses the message as the task's result and removes the step.
Tasks that depend on it are blocked.
With ``--output json``, the failed task's entry in ``tasks`` has an ``error`` field with the message.

Unfurl checks every ``--step-result`` before the job starts.
A malformed value stops the command before the job runs and names each problem:

* ``STEP=`` is missing, or the value isn't valid JSON.
* The value isn't an object with exactly one of ``outputs`` or ``error``.
* ``outputs`` doesn't match the step's schema.
* ``error`` isn't a string.

.. code-block:: text

  $ unfurl deploy ensemble.yaml --approve --step-result 'i4cywoes={"outputs": {}}'
    ERROR   UNFURL Could not create job: invalid --step-result:
    step i4cywoes: 'ticket' is a required property in 
  Unable to create job

Other cases log a warning and run the job:

* The step isn't pending, for example because you already reported its result: "Step i4cywoes isn't pending, so its result is ignored".
* The job doesn't reach the step's operation, for example because ``--instance`` selects another instance, or because the job has nothing to run: "The result reported for step i4cywoes wasn't applied: this job didn't run its operation".
* The operation ran without the result.
  A prompt step reported in a job that isn't in caller mode runs with an agent CLI.
  The warning says "its operation ran without it (a prompt runs with an agent CLI unless the job is in caller mode)".
* The step's instructions changed, so the step has a new ``step_id``: "The result reported for step 7i5v6qqu wasn't used: its instructions changed, so it is now step ov3f2t6s."
  The old result doesn't match the new step.
  If the instructions change on every run, for example because they include the time, the step can never complete.

The step's instructions can't contain a sensitive value.
If they do, the task fails and Unfurl hands out no step.

Previewing with plan
~~~~~~~~~~~~~~~~~~~~

:cli:`unfurl plan<unfurl-plan>` shows pending steps and accepts ``--step-result``.
The text output lists the step under its operation.
After a ``--step-result``, it adds "result reported for step i4cywoes".
With ``--output json``, the operation has a ``pending_step`` object, and ``result_reported`` is ``true`` when you passed a result for it:

.. code-block:: text

  $ unfurl plan ensemble.yaml --step-result i4cywoes=@result.json
  Node "dns" (pending, configuring):
  - operation configure (reason: add) (task cosd5nxg)
     result reported for step i4cywoes
  Node "site" (pending, configuring):
  - operation configure (reason: add) (task 52dzrfi2)
     paused in an earlier job

.. code-block:: text

  $ unfurl plan ensemble.yaml --output json --step-result i4cywoes=@result.json
  [
    {
      "instance": "dns",
      "status": "Status.pending",
      "state": "NodeState.configuring",
      "managed": null,
      "plan": [
        {
          "workflow": "deploy",
          "sequence": [
            {
              "operation": "configure",
              "reason": "add",
              "task_id": "cosd5nxg",
              "pending_step": {
                "step_id": "i4cywoes",
                "target": "dns",
                "workflow": "deploy",
                "interface": "Standard",
                "operation": "configure",
                "instructions": "Approve the DNS change, then report the ticket number.",
                "outputs_schema": {
                  "type": "object",
                  "properties": {
                    "ticket": {
                      "type": "string"
                    }
                  },
                  "required": [
                    "ticket"
                  ],
                  "additionalProperties": false
                },
                "kind": "manual",
                "changeId": "A6C1DiqX0001"
              },
              "rendered": {},
              "result_reported": true
            }
          ]
        }
      ]
    },
    ...
  ]

A plan doesn't run the operation, so it doesn't apply the result.

Running part of a job
~~~~~~~~~~~~~~~~~~~~~

You can run a job a few tasks at a time.
``unfurl plan`` shows each task's ID, which stays the same in every plan:

.. code-block:: text

  - operation configure (reason: add) (task ggyqzies)

``plan --output json`` gives the same ID as each operation's ``task_id``.

These job options stop the job part-way:

  :--run-until TASK_ID: Run tasks until the task with that ID finishes, then pause the tasks that haven't started.
                        Tasks that the plan lists after it never run, even if they are ready before it is.
                        If it needs one of those, it waits too: choose a later task.
                        If no task in the plan has that ID, the job stops with an error before running anything.
  :--step: Run one task, then pause the rest.
  :--interactive: Before each task, show it and ask ``continue? [y]es / [n]o / [s]kip / [a]ll``.
                  ``y`` runs it. ``n`` (or Ctrl-D) pauses it and every task that hasn't started.
                  ``s`` skips it without pausing it, so a rerun runs it only if planning selects it again.
                  ``a`` runs it and every remaining task without asking.
                  It replaces the "proceed with job?" question, so it doesn't need ``--approve``.
                  It needs a terminal, and it can't be used with ``--output json``.

A paused task ends as waiting, so the job's status is ``pending``, the tasks that depend on it wait, and ``--jobexitcode`` gives 65.
The summary ends with "N tasks are paused. Rerun the same command to continue."

To continue, rerun the same command.
Unfurl records each paused operation in the instance's ``pending_steps`` with ``kind: pause`` and the paused task's ``changeId``, so the next job runs it even if planning alone wouldn't select it, for example after ``deploy --force``.
A task that waited because something it needs was waiting is recorded the same way.
``unfurl status`` lists paused operations; ``unfurl steps`` lists only the steps that need a result.
A ``--step-result`` for a paused task's ID fails with "task ID is paused, not waiting for a result".

.. _usage_and_budgets:

Usage and budgets
~~~~~~~~~~~~~~~~~

An operation can report its usage: what it consumed while it ran.
Usage is a set of named amounts, called meters, such as ``input_tokens``, ``output_tokens`` or ``cost_usd`` from a prompt.
A meter's name uses lowercase letters, digits and underscores.
Unfurl adds the amounts up without knowing what they mean.

The job's summary shows the totals.
The text summary adds a line for each meter that isn't zero:

.. code-block:: text

  Usage: 1,004 input_tokens, 200 cached_input_tokens, 45 output_tokens, 0.0123 cost_usd

With ``--output json``, each task that reported usage has a ``usage`` map.
The job has ``usage`` with the totals for each meter, and the totals for each configurator:

.. code-block:: json

  "usage": {
    "totals": {"input_tokens": 1200, "output_tokens": 300},
    "by_configurator": {"PromptConfigurator": {"input_tokens": 1200, "output_tokens": 300}}
  }

The job's totals include the usage of tasks that failed.
Unfurl saves them as ``usage`` in the job's record: in the ensemble's ``lastJob`` and at the top of the job's file in ``changes``.
It also saves each task's ``usage`` in the task's change record.
The job's file in ``jobs`` has a record for every task that ran.
Its file in ``changes``, the one committed to git, leaves out a task that failed without changing anything.
So to add up what jobs used, read the job records or the files in ``jobs``, not the task records in ``changes``.

A budget caps how much of a meter a job uses.
Set it with ``--budget METER=AMOUNT``, which you can repeat:

.. code-block:: shell

  unfurl deploy --budget input_tokens=40000 --budget cost_usd=2

``UNFURL_BUDGET`` sets the same option, with the budgets separated by spaces: ``UNFURL_BUDGET="input_tokens=40000 cost_usd=2"``.
An environment in ``unfurl.yaml`` can also set ``budgets``, a map of meter to amount:

.. code-block:: yaml

  environments:
    defaults:
      budgets:
        cost_usd: 5

``--budget`` replaces the environment's amount for the meters it names.
The environment's other budgets still apply.

Before a task starts, Unfurl checks the meters its operation can report.
For example, a prompt operation reports ``input_tokens``, ``cached_input_tokens``, ``output_tokens`` and ``cost_usd`` (see `Prompt usage<prompt_usage>`).
If the job has already used the budget on one of them, Unfurl pauses the task, as ``--step`` does.
Tasks that can't report that meter keep running.
Tasks already running finish, so a job can use more than its budget.
The job ends ``pending`` and ``--jobexitcode`` gives 65.
The summary names each budget that paused tasks:

.. code-block:: text

  Budget reached: input_tokens 1,200 of 1,000. 1 task paused; a rerun continues with a fresh budget.

With ``--output json``, the job has ``budgets_reached``: a list with each budget's ``meter``, ``budget``, ``used`` and ``paused`` (how many tasks it paused).

To continue, rerun the same command.
A rerun counts usage from zero, so it gets the whole budget again.

A budget limits only the tasks that report its meter.
If a task runs and doesn't report a budgeted meter that its operation can report, Unfurl logs a warning, once for each meter:
"budget cost_usd: TASK reported no cost_usd, so the budget doesn't limit it".
The summary adds "Budget not enforced: some tasks reported no cost_usd", and the JSON summary lists the meters in ``budgets_unreported``.
For example, ``api:`` providers report tokens and no cost, so ``--budget cost_usd=5`` doesn't limit them.
To limit them, set a budget on ``input_tokens`` or ``output_tokens``.

Unfurl ignores budgets in a dry run, since no task reports real usage.
If a budget names a meter that no operation in the job reports, Unfurl logs "The budget on METER has no effect".
``unfurl plan`` accepts ``--budget`` and logs the same warning, but runs nothing.

JSON output
~~~~~~~~~~~

With ``--output json``, a job command prints only the JSON document on standard output.
The lines "Events: ...", "Done, full log written to ..." and "Events written to ..." go to standard error.

Running only the plan you reviewed
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``unfurl plan`` ends with a line like "Plan digest: 09ad8c2109be928a".
Give it to the job, so that it only runs if its plan is still the same:

.. code-block:: shell

  $ unfurl deploy --expect-plan 09ad8c2109be928a

If anyone changed the blueprint or another job ran in the meantime, the job can have other tasks, or the same tasks with other inputs.
Then it stops before its first task and exits with 64.

Use the same options for the plan and the job, such as ``--instance``, ``--var``, ``--dryrun`` and ``--step-result``. For a teardown, use ``unfurl plan --workflow undeploy``. For ``unfurl check``, use ``unfurl plan --workflow check``.

The digest covers the job's tasks, why they run, and the inputs Unfurl reads to plan them. It doesn't notice:

* a new value of a sensitive input
* a value that Unfurl only learns while the job runs, such as another task's output, and tasks that may run because of it
* a change inside a file that an input only names, such as a playbook

If an input is different each time, such as a temporary file's name, the digest is too, and you can't use this option.
Local dependencies that the plan needs are installed before the check.

.. _following a job:

Following a job
~~~~~~~~~~~~~~~

A job writes what happens to an events file, one JSON object per line, so you can follow it without reading its log.
When the job starts, Unfurl prints the file's path: "Events: ...".
Unfurl adds each line as it happens, so you can follow the file with ``tail -f``.
When the job ends, Unfurl moves the file next to the job's log in ``jobs``, as ``job....events.jsonl``, and prints its new location: "Events written to ...".

To choose the file, set ``--events FILE`` or ``UNFURL_EVENTS``.
Unfurl then starts that file over and leaves it where it is when the job ends.

Every line has an ``event``, a ``time`` and a ``job_id``. The events are:

  :status: The first line: the ensemble's instances and their status after the initial plan, as in ``unfurl status --output json``, but shorter: each node has its ``name``, ``type``, ``status``, ``local_status`` if it differs, ``pending_steps``, and ``connections``, its relationships with nodes other than the one it's nested in. The root's are the environment's.
  :planned: The plan, before you approve it. ``unfurl plan`` adds ``plan_digest``. ``not_deleted`` names the instances that a teardown keeps because `templates are missing <Removing a template>`, and ``kept`` maps the other instances it keeps to the reason. ``changed_keys`` names the inputs and attributes that changed since a task last ran, if its last record has their digests. A ``may_run`` task hasn't changed, but it reads from a task that will run. ``rendered`` has the paths of its rendered files when Unfurl made the plan. ``errors`` has the errors Unfurl found while rendering a task, and ``render_failed`` is true if no other task in the job can fix them. An ``instance`` in a nested topology has the topology's name first, such as ``prod:db``. ``error_types`` has the types of a task's ``errors``.
  :render_failed: Unfurl couldn't render a task, and no other task in the job can fix it: for example, a required property is set from a ``secret`` that isn't defined. ``errors`` has the errors. If this comes before ``planned``, a plan fails, and a job stops before any task runs. It can also come later, for a task that had to wait for another one: the job continues, but the rest of that instance's operations are blocked.
  :waiting: A task can't start yet. ``waits_for`` names what it needs from other tasks. If rendering it found errors that another task might fix, such as a property set from an attribute that task sets, ``errors`` has them. The event is repeated if ``waits_for`` changes.
  :deferred: A task hasn't changed, but it reads from instances whose tasks run first in this job. ``waits_for`` names those instances. Unfurl checks the task again after they run. This can come before ``planned``.
  :started: A task started. ``resumed`` means that a task continued after a wait.
  :interrupted: A signal stopped the job while this task ran. A ``finished`` event follows.
  :finished: A task ended. ``task`` is its entry in the job's JSON summary. A blocked or waiting task has this event but no ``started``. If a command failed, ``stderr`` has the end of its error output.
  :skipped: Unfurl didn't run a task. This can come before ``planned``. ``reason`` says why: "no change detected", or "changes couldn't be checked: ..." if there was no record to compare with or the comparison failed. For a deferred task, the reason goes on to say that Unfurl checked it again after the tasks it waited for ran, or that it didn't because one of them didn't run successfully. ``not_compared`` names the sensitive values it didn't compare.
  :job_finished: The last line. ``outcome`` is "finished", "declined", "cancelled", "interrupted" or "aborted". ``job`` is the ``job`` object of the JSON summary.

Unfurl redacts secrets in the file as it does in the job's log. That can miss some, so only you can read the file.

.. _background jobs:

Running a job in the background
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A job normally ends if the shell that started it ends.
With ``--detach``, a job goes on without that shell:

.. code-block:: shell

  unfurl deploy --detach --approve

Unfurl plans the job and shows errors as usual. Without ``--approve``, it asks you to approve the plan.
Once the job has locked the ensemble and starts its tasks, Unfurl prints the job's ID and the paths of its files, and exits with 0.
If the job can't start, because the ensemble is locked for example, or if you don't approve the plan, the exit code isn't 0.
If there's nothing to do, no job starts and the exit code is 0.

The job writes its log and events to the ensemble's ``jobs`` directory from the start, and what it would print to ``job....out``.
A job in the background can't ask for a password.
``--detach`` can't be used with ``--interactive``, on Windows, or if the project's runtime isn't a Python virtual environment.
A background job still stops if the machine or its container stops.
A chat app starts background jobs too, if you `approve jobs in the chat <Approve jobs in the chat>`.

These commands work for every job that runs in the same copy of the ensemble, with or without ``--detach``.
Name the ensemble with ``--ensemble`` if it isn't in the current directory.

:unfurl job list: The jobs that are running and the ones that ran last. (It takes the ensemble as its argument.)
:unfurl job status [ID]: The job's phase and which tasks run, wait and have finished. Without an ID, it's the latest job. With ``--output json``, a job that ended also has ``pending_steps``: the steps it handed out that still need a result.
:unfurl job wait [ID]: Wait until the job ends. The exit code is the job's own, so start the job with ``--jobexitcode error`` if you want to know whether it failed. With ``--timeout``, the exit code is 75 if the job is still running after that many seconds.
:unfurl job cancel ID: Stop the job after its current task. The rest of its tasks are paused, and the next job continues with them. With ``--now``, the job also interrupts its current task.
:unfurl job approve [ENSEMBLE]: Review the job that a chat planned, and run it in this terminal if you say yes. See `Approve jobs in a terminal`.

A job's phase is one of:

:running: Its process is running.
:completed: It ended.
:waiting_for_caller: It ended with tasks that wait for a result or are paused.
:failed: It ended with the ensemble in an error state, or it had to stop.
:cancelled: ``unfurl job cancel`` stopped it.
:interrupted: A signal stopped it, or its process was killed.
:unknown: It started on another machine, so Unfurl can't tell whether it still runs.

Interrupted jobs
~~~~~~~~~~~~~~~~

If a job gets SIGTERM, SIGHUP or Ctrl-C, it stops the command it's running and gives it time to clean up: see ``stop_grace_period`` in the :ref:`shell configurator <shell_configurator>`.
It then records that task as failed, saves the ensemble, and exits. A second signal can stop it before it has saved.

If the job's process is killed outright, it can't save anything or remove its lock.

Either way, what the task was changing may be half done. The next job warns about it and names the task.
Run ``unfurl check`` to find out what exists.


Generated Files
===============

When a job runs it creates several directories and files, some of which are committed to the ensemble's git repository.

During the planning stage, tasks can generate ("render") files that are used during deployment. They are saved in the ``planned`` directory in one of the subdirectories described below. It is the task's `configurator`'s responsibility to creates the files it needs -- for example, the Terraform configurator might generate a terraform module.

During the deployment stage, those files are moved to the ``active`` directory after the task completes successfully. If it fails, they are moved to a directory named ``failed/<changeid>``.

When the job completes, ``job.tsv`` is updated and files for that job are added to ``changes`` and ``jobs`` directories.

The ``planned`` and ``active`` directories can have the following subdirectories:

:artifacts: Persistent artifacts required for deployment.
:secrets: Sensitive artifacts (e.g. certificates). They are vault encrypted in the repository.
:tasks: Transient generated configuration files (excluded from repository).

Below is an example showing the directory of a simple ensemble with one resource templates (ec2compute) that has been deployed once (with a `job id<changeids>` of A41VNXbB).

|  ├── ensemble.yaml
|  ├── changes
|  │   ├── job2024-01-31-23-33-37-A41VNXbB.yaml  
|  ├── jobs
|  │   ├── job2024-01-31-23-33-37-A41VNXbB.yaml
|  │   ├── job2024-01-31-23-33-37-A41VNXbB.log
|  │   ├── job2024-01-31-23-33-37-A41VNXbB.events.jsonl
|  │   └── job2024-01-31-23-33-37-A41VNXbB.run.json
|  ├── jobs.tsv
|  ├── active
|  │   ├── artifacts
|  │   ├── secrets
|  │   │   ├── ec2compute
|  │   │   │   └── terraform.tfstate.yaml
|  │   └── tasks
|  │       ├── ec2compute
|  │       │   ├── main.unfurl.tmp.tf
|  │       │   ├── terraform.tfstate
|  │       │   └── vars.tmp.tfvars.json

``jobs.tsv``: a tab separated file with a line for each task and job providing a history of . It is designed for fast loading and conflict free merging by git (the project skeleton's ``.gitattributes`` file sets it merge strategy to "union").

``job2024-01-31-23-33-37-A41VNXbB.yaml`` is a `job.yaml` file. The one is in ``changes`` is committed, while the one is ``jobs`` is not. The latter is more verbose and may contain content that is not safe to commit.

 ``job2024-01-31-23-33-37-A41VNXbB.log`` are a copy of the log messages logged to console when the job was run.

``job2024-01-31-23-33-37-A41VNXbB.events.jsonl`` lists what happened in the job, one JSON object per line: see :ref:`Following a job <following a job>`.

``job2024-01-31-23-33-37-A41VNXbB.run.json`` is what ``unfurl job`` reads: the job's process, options and files, and how it ended. It leaves out options that can hold secrets, such as ``--var``.

``active/secrets/ec2compute/terraform.tfstate.yaml`` -- the Terraform configurator needs to commit its Terraform state as a secret because it may contain confidential data.

The files in ``active/tasks/ec2compute`` are used during deployment by Terraform and left in place for review even though they not committed and will be regenerated if missing.

See `Project folders` for the API that configurators use to manage the files they need and :std:ref:`get_dir` and :std:ref:`abspath` for expression functions that provide access to this directories.

Of the above files and directories only 
``ensemble.yaml``, ``jobs.tsv``, ``changes``, ``active/artifacts`` and ``active/secrets`` are committed to git, the rest are excluded in the project's ``.gitignore`` file. Files excluded from git are safe to delete after the job completes.

During the planning phase the files that will end up in the ``active`` directory are first written to the ``planned``. You can review them before deployment using the :cli:`unfurl plan<unfurl-plan>` command or by running a dry run job. The directory structure will look like this:

|  ├── planned
|  │   ├── previous/...
|  │   └── tasks
|  │       ├── ...
|  │   ├── job2020-01-01-02-00-00-A0112000.ensemble.yaml
|  │   ├── job2020-01-01-02-00-00-A0112000.yaml
|  │   ├── job2020-01-01-02-00-00-A0112000.log
|  ├── failed
|  │   ├── A41VNXbB/...

``job2020-01-01-02-00-00-A0112000.ensemble.yaml`` -- when running a dry run job ``ensemble.yaml`` will not be modified (because those any changes aren't real), instead a copy will be saved to the planned directory.

``failed/A41VNXbB`` If a task fails to deploy, its directory in ``planned/tasks`` is moved to ``failed/<<task id>>`` for examination (if it created artifacts).

Updating a deployment
=====================

After ensemble is created, running a job will compared with the current state of its resources.

The deploy workflow follows these rules:

* Any existing instance that not at the expecting status or state. (this is controlled by the :cli:`--repair<cmdoption-unfurl-deploy-repair>` option). (reason: repair)
* An instance with a relationship that was torn down or failed, for example because the instance at its other end was deleted and is being created again. If the relationship defines ``pre_configure_*`` or ``post_configure_*`` operations for the instance, they run again with its ``configure`` and ``start`` operations. (also controlled by :cli:`--repair<cmdoption-unfurl-deploy-repair>`) (reason: repair)
* Previously created resources already in their desired state are evaluated to see if their configuration changed (controlled by the :cli:`--change-detection<cmdoption-unfurl-deploy-change-detection>` option) (reason: reconfigure).
* New templates will create new resources (reason "new") (disabled by the :cli:`--skip-new<cmdoption-unfurl-deploy-skip-new>` flag)
* If the :cli:`--check<cmdoption-unfurl-deploy-check>` flag is set, the ``"check" operation`` will be run before trying to create the instance.
* Existing resources that the model no longer uses are not removed unless the :cli:`--prune<cmdoption-unfurl-deploy-prune>` flag is used. These are the instances of templates that a deploy now leaves out, such as one with the ``conditional`` directive whose requirements are no longer met. A template that no other template requires is still deployed, so its instance isn't removed. When :cli:`--prune<cmdoption-unfurl-deploy-prune>` is used, deletion follows the rules of the `Undeploy (teardown)` workflow described below. It can't delete an instance whose template you removed from the blueprint: see `Removing a template`. Use ``--instance`` to prune only some instances. ``--prune`` can't be used with ``--template``.

Applying configuration changes.
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default, deploy jobs have the :cli:`--change-detection<cmdoption-unfurl-deploy-change-detection>` job option is set to "evaluate", which means the job will check if deployed resources need to updated because their configuration changed. 
Unfurl checks if they need to be updated by comparing a resource's current state as recorded in ``ensemble.yaml`` to the expected state given the current service template. If it differs, a configure operation will be added to the plan with the reason set to "reconfigure".

Note that it doesn't determine the state from live resources, just from the last known state recorded in the ensemble.

You can skip this check per resource by setting the "customized" field to true in the instance's status.
This indicates that the resource has intentionally diverged from its template and shouldn't be set back to that configuration. It is automatically set when a custom operation (including "discover" operations) modifies an attribute that was previously set or used by a configure operation -- Unfurl marks the instance as customized to prevent a future configure operation from overwriting those changes.

Setting the :cli:`--change-detection<cmdoption-unfurl-deploy-change-detection>` job option to "always" will ignore the "customized" field and potentially the configure operation will re-run and overwrite custom changes to the instance. Setting the :cli:`--change-detection<cmdoption-unfurl-deploy-change-detection>` job option to "skip" disables this check.

Changes are detected by comparing a digest of the values of the inputs and properties accessed the last time a configuration operation was run with a digest of their current values. (This is saved in the `Config Change` record.)  Changes to referenced files, directories, and container images are also included in the digest (via Unfurl's `External values` API). Note that sensitive values are excluded from the digest, as are maps and lists that contain one. The exceptions are the ``definition`` of a Kubernetes resource and the Kompose configurator's inputs, such as ``container``: if the ensemble has a vault password, only their sensitive values are excluded. Unfurl warns when it can't compare one of those Kompose inputs. For resources created from a container, these include the value of every environment variable.

If the ``configure`` operation hasn't run before, for example because the template renamed its ``create`` operation, Unfurl compares with the instance's last ``create`` or ``configure``, and an input that operation didn't have counts as a change. If there is no record to compare with, Unfurl doesn't run the operation. Unfurl doesn't run it either if it can't evaluate what the operation read last time, for example because an expression reads a file that you deleted. In both cases Unfurl logs a warning and the plan lists the operation under "Skipped". The ``skipped`` event's ``reason`` says that its changes couldn't be checked, and why. To run it anyway, deploy with ``--instance INSTANCE --force``.

If a configure operation `waits<Waiting for a result>`, Unfurl doesn't record that it applied the new configuration.
The next job detects the change again and runs the operation again.

Skipping an operation with preconditions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

An operation's ``implementation`` can set ``preconditions`` to an expression. Unfurl evaluates it before rendering the operation's task. If it evaluates to false, the task is skipped; if it evaluates to a string, the task is skipped and the plan gives the string as the reason. Any other value lets the task run.

.. code-block:: YAML

  interfaces:
    Standard:
      operations:
        configure:
          implementation:
            className: unfurl.configurators.TemplateConfigurator
            preconditions:
              eval:
                if: .::ready
                then: true
                else:
                  q: not ready yet

``if`` evaluates ``then`` and ``else`` as expressions, so quote a literal message with ``q``. In the Python DSL, pass the expression as the ``preconditions`` argument of `tosca.operation`.

Forcing operations to run
~~~~~~~~~~~~~~~~~~~~~~~~~

Use :cli:`--force<cmdoption-unfurl-deploy-force>` to run an instance's operations again even if nothing changed.
Unfurl still checks the instances it depends on: if a required one isn't ready, or failed in this job, the operation is blocked.

To run the operation anyway, name the instance to ignore with :cli:`--ignore-dependency<cmdoption-unfurl-deploy-ignore-dependency>`.
When a job has blocked operations, it ends by printing the options that ignore what blocked them.
It leaves out instances that failed or were blocked in that job, because their operations need to succeed first.
You can't ignore an operation's dependency on an attribute that isn't set yet.

:ref:`check` skips an instance if a required one isn't operational, and lists it with the reason when the job ends.
``--ignore-dependency`` checks it anyway.

Both options apply to the ``--instance`` they follow, or to every instance if they come before any ``--instance``:

.. code-block:: shell

  # force both instances
  unfurl deploy --force --instance db --instance app

  # force only app, and run it even if db isn't ready
  unfurl deploy --instance db --instance app --force --ignore-dependency db

Undeploy (teardown)
=====================

The undeploy workflow (invoked by the :cli:`unfurl teardown<unfurl-teardown>` command) builds a plan where resources are deleted from the edges to the root, based on the topology's dependency graph -- essentially the reverse order of how it was deployed.

A resource will be excluded from deletion if any of the following are true:

* It was not created by the deployment (e.g. it was `discovered <Resource Discovery>`). This can be overridden by the :cli:`--destroyunmanaged<cmdoption-unfurl-deploy-destroyunmanaged>` job option. This is by the determined by the ``created`` field in the resource's status.

* It is managed by another resource. In that case, the name of the resource that manages it is the value of its ``created`` field. In this case, it is the responsibility of the managing resource's delete operation to also delete this resource.

* Its status has ``protected`` set to true.

* Its node template has the `"protected" directive <tosca.NodeTemplateDirective.protected>` set.

* It is a abstract, virtual, or imported resource.

* Resources whose removal will break required resources that we want to keep operational. The ``--force`` job option disables this check. Individual dependent resources can be excluded from this check by changing either their status or their `priority` from "required" to "optional" or "ignore".

When it ends, the job lists the protected instances it kept, and the ones they need, under "Kept" with the reason.
The plan lists them too. The JSON summary and the events file have them in ``kept``.
They can keep costing money. Keeping them doesn't change the exit code.

If a delete operation `waits<Waiting for a result>`, the instance keeps its status.
Run ``unfurl teardown`` again to run the delete operation again.

Removing a template
~~~~~~~~~~~~~~~~~~~

Unfurl needs an instance's template to delete it, so delete the instance before you remove its template from the blueprint:

.. code-block:: shell

  unfurl teardown --instance <name>

If you remove the template first, the instance keeps its status and ``unfurl status`` shows that its template is missing.
``unfurl teardown`` and ``unfurl deploy --prune`` don't delete it.
Unless you use ``--force``, they also keep the instance that it's hosted on, and what that one depends on.
They list what they kept under "Not deleted", and exit with 64 if you set ``--jobexitcode`` to ``error`` or ``degraded``.

To delete the instance, put its template back and run the command above.
If it's already gone, remove its entry from ``status`` in ``ensemble.yaml`` by hand.

Unfurl only records which instance it's hosted on. If it depends on others, a teardown can delete those.

Temporary instances
~~~~~~~~~~~~~~~~~~~

A node template with the `"temporary" directive <tosca.NodeTemplateDirective.temporary>` is created only when a deploy job needs it, and deleted at the end of that job: after the job's other tasks, it runs the template's ``delete`` operation, with ``temporary`` as the task's reason, and the instance's status becomes ``absent``.

Unfurl deletes it only if the rest of the job succeeded. If a task failed, couldn't run, or is waiting for a result, or the job stopped early, the job skips the delete and keeps the instance. The skipped task's reason says why. The next deploy that succeeds deletes it. To delete it sooner, run ``unfurl teardown --instance <name>``.

A deploy job needs a temporary instance if another task in it will run, one that isn't skipped as unchanged. If the topology has a root (its ``substitution_mappings`` node), only a task on an instance that depends on the temporary one counts. Otherwise the instance's tasks are skipped, and a deploy where nothing else changed has nothing to do.

An instance that already exists, such as one created before its template had the directive, is deleted by the next deploy whatever else runs. The rules above still apply, so a protected instance, or one this ensemble didn't create, is kept. Check and discover jobs don't delete it.

Resource Discovery
==================

If a node template has a ``discover`` operation associated with it, Unfurl can use that operation to discover existing resources that match the template instead of creating a new resource.

Those operations will be invoked when by running the :cli:`unfurl-discover` command, which trigger the "discover" workflow.

When running the deploy workflow, you can indicate that individual node templates should discover its resource instead of creating it by setting the `discover node template directive <tosca.NodeTemplateDirective.discover>`.

Checking resources
==================

The ``check`` operation checks and updates the live state and status of a resource. It is typically run right before a deploy operation (e.g. create or configure) to check if that operation should be run or skipped. If any of the following are true, a check operation (if found) will be scheduled for a resource when running a deploy job:

* If the --check job option is set, check operations will be run first if the resource hasn't been created yet.
* the resource's status is set to "unknown"
* the resource's node template has the `"check" directive <tosca.NodeTemplateDirective.discover>`

You can also use the :cli:`unfurl check<unfurl-check>` command to the run the "check" workflow, which runs the "check" operation on all resources that have that operation defined.

If a check operation `waits<Waiting for a result>`, the instance keeps its status.
Run ``unfurl check`` again to run the check operation again.

Ad-hoc Jobs
===========

You can execute any operation across your ensemble using the :cli:`unfurl run<unfurl-run>` command. That command will create a job that executes the given operation on any instance that has that operation defined. Instance selection can be limited using the generic job filter options (e.g. :cli:`--operation<cmdoption-unfurl-run-instance>`).

.. code-block:: shell

  > unfurl run --operation Standard.start

``unfurl run`` can also execute ad hoc shell command in the context of your ensemble's environment. 

You can run an ad-hoc shell command in the context of your ensemble's environment. In place of the :cli:`--operation<cmdoption-unfurl-run-operation>` option, use ``--`` to separate the given shell command, for example:

.. code-block:: shell

  > unfurl run -- echo 'hello!'

If ``--host`` or ``--module`` is set, the `ansible configurator` will be used to execute the shell command on the give host (or localhost if omitted). For example:

.. code-block:: shell

  > unfurl run --host=my_server -- echo "hello!'

This will use ansible to connect to the resource named "my_server" in your ensemble and execute the shell command there.

Running an shell command will be executed once for each given ``--instance``, in that instance's context. The shell command will be evaluated in Jinj2a expressions. For example, this will the current instance's name: ``echo "hello {{ '.name' | eval }}'"``.  If none are present, the shell command will be executed once in the global context of the ensemble. (e.g. environment variables, executable versions via asdf). It can be saved in the job history with the ``--save`` flag.

Locking
=======

When a job is running Unfurl will lock the ensemble to prevent other instances of Unfurl from modifying the same ensemble.
There are two kinds of locks: a local lock that prevents access to the same local copy of an ensemble and a global lock which takes a `git lfs`_ lock to prevent access to the ensemble across remote servers.
Note that locks don't cause the job to block, instead the job will just abort when it starts if the lock was already taken. If a job aborts due to a lock, it is up to the user to re-run the job when the lock is free.

Local locks are a pid file based on the ensemble's path with ".lock" extension, e.g. "/path/to/ensemble/ensemble.yaml.lock". Local locking is per ensemble and is always enabled. A job that was killed leaves its lock behind: the next job then says that the process is gone. Local locks can be manually freed by deleting that file.

Global remote locks need to be enabled via the ``lfs_lock`` section in your project's `environments<environment_schema>` configuration. The following settings are available:

:lock: Whether to use git lfs when locking an ensemble, it can be set to one of:

    "no", don't try to lock (the default if missing)

    "try", take a lock if th e git lfs server is available

    "require", abort job if unable to take a git lfs lock

:url: The URL of the Git LFS server to use. If missing, the ensemble's git repository's "origin" remote will be used.

:name: Name of the lock file to use. Note that with git lfs, the file doesn't need to exist in in the git repository. If omitted, the local lock's file path will be used.
  By setting this you can set the scope to be coarser (or narrower) than each individual ensemble as any ensemble using the same name will be locked.

  The following string substitutions are available to dynamically generate the name: ``$ensemble_uri``, ``$environment``, and ``$local_lock_path``. For example, setting a name like "group1/$environment" would prevent jobs from simultaneously running for ensemble with the lock name "group1" and in same the environment.

As these settings are `environment` settings, they will be merged with the current project, home project, and the ensemble's environment sections. Unlike most other environment settings, the ensemble's settings takes priority and overrides the project's settings.

Use ``git lfs locks`` to see existing locks in a git repository and ``git lfs unlock`` to manually remove a lock. 

In additional to locking, you can ensure local deployments are in sync with each by using the :cli:`--check-upstream<unfurl>` global option (or the equivalent ``UNFURL_CHECK_UPSTREAM`` environment variable). If set, when Unfurl starts it will pull the latest upstream changes for the git repositories the ensemble depends on.

.. _git lfs: https://git-lfs.com/

Operational status and state
=============================

When a workflow job is run, it updates the status of its affected instances.
Each `instance` represented in a manifest has a status that indicates
its relationship to its specification:

  :Unknown:  The operational state of the instance is unknown.
  :Pending:  Instance is being brought up or hasn't been created yet.
  :OK:       Instance is operational
  :Degraded: Instance is operational but in a degraded state.
  :Error:    Instance is not operational.
  :Absent:   Instance confirmed to not exist.

When a workflow is applied to an instance it will be skipped if it already has
the desired status (either "OK" or "Absent"). If its status is ``Unknown``,
:ref:`check` will be run first. If the check finds the instance,
`deploy` runs ``configure`` only if its inputs changed since it last succeeded.
If the check finds that the instance no longer exists, `deploy` creates, configures and starts it again.
Otherwise the workflow will be applied by executing one or more :ref:`operations<operation>` on a target instance.

If it succeeds, the target instance status will be set to either ``OK`` or ``Absent``
for `deploy` and `undeploy<teardown>`, respectively.
If it fails, the status will depend on whether the instance was modified by the operation.
If it has been, the status is set to ``Error`` (or to ``Degraded`` the task was optional);
if the operation didn't report whether or not it was modified, it is set to ``Unknown``.
Otherwise, the status won't be changed.

If the operation `waits<Waiting for a result>` for a result from outside the job, the status doesn't change.
A new instance stays ``Pending``.

Node state
~~~~~~~~~~

In addition, each instance has a ``node state`` which indicates where the instance is in
it deployment lifecycle. Node states are defined by TOSCA and include:
``initial``, ``creating``, ``created``, ``configuring``, ``configured``,
``starting``, ``started``, ``stopping``, ``deleting``, ``deleted``, and ``error``.

As :ref:`operations<operation>` are executed during a job, the target instance's ``node state`` is updated.
A waiting operation leaves the state it started in, such as ``configuring``, until a later job completes the operation.

.. seealso::

 :tosca_spec:`TOSCA 1.3, §3.4.1 <_Toc454457724>` for a complete definitions

ChangeIds
~~~~~~~~~

Each :ref:`task<tasks>` in a :std:ref:`Job` corresponds to an operation that was executed and is assigned a
`changeid`. Each task is recorded in the job's :ref:`changelog<job.yaml>` as a `Config Change`, which designed so that it can replayed to reproduce the instance.

ChangeIds are unique within the lifespan of an ensemble and sortable using an encoded timestamp.
All copies of an ensemble maintain a consistent view of time to ensure proper serialization and easy of merging of changes
(using locking if necessary).

Instances keep track of the last operation that was applied to it and also of the last
task that observed changes to the internal state of the instance (which may or may not be
reflected in attributes exposed in the topology model). Tracking internal state
is useful because dependent instances may need to know when it has changed and to know
if it is safe to delete an instance.

YAML example
~~~~~~~~~~~~

When status of an instance is saved in the manifest, the attributes described above
can be found in the `status` section of the instance, for example:

.. code-block:: YAML

  readyState:
    local: ok # the explicit `status` of this instance
    effective: ok #  `status` with dependencies' statuses considered
    state: started # Node state
  lastConfigChange: A0AP4P9C0001 # change id of the last ConfigChange that was applied
  priority: optional  # or "required" (the default), "critical", "ignore"
  created: A0AP4P9C0001 # change id that created this or name of instance that manages this resource
  protected: true # (optional) prevents deletion
  customized: true # (optional) prevents reconfiguring from spec
