---
name: unfurl
description: Run the Unfurl CLI for a user. Use it to check the status of a deployment, validate a TOSCA blueprint or ensemble, preview a plan, deploy, tear down, check or discover live resources, or search a cloud map. Also use it to carry out the pending steps a job hands back. Use this skill whenever the user mentions Unfurl, an ensemble, `unfurl.yaml`, a TOSCA deployment managed by Unfurl, a job that is "waiting" or exited 65, `unfurl steps`, `--step-result`, or a prompt operation, even if they don't name a command.
---

# Using the Unfurl CLI

Unfurl deploys the services a TOSCA blueprint describes and records what it did in an **ensemble**: a manifest (`ensemble.yaml`) holding the deployment's spec and the observed state of each instance. Every job command reads and updates that ensemble, so work out which ensemble you're acting on before you run anything.

Run `unfurl <command> --help` when you need an option not covered here. Options differ between commands; don't assume one command's option exists on another.

For what this skill doesn't cover, read the user docs for the installed Unfurl: run `unfurl ai docs` and read the files in the folder it prints. Start with `jobs.rst`, which says how a job plans, renders and runs, and the files it writes. Others include `ensembles.rst`, `configurators.rst`, `expressions.rst`, `secrets.rst` and `cloudmap.md`. If `unfurl ai docs` fails, use https://docs.unfurl.run instead.

If the project has an `AGENTS.md`, read it first: it says what's particular to the project. Update it when the user asks you to.

## Choose the command

| The user wants to | Run | Notes |
| --- | --- | --- |
| See what is deployed and its health | `unfurl status [ENSEMBLE] --output json` | Read-only. JSON goes to stdout; log messages go to stderr. |
| Check a blueprint, ensemble, project or cloud map for errors | `unfurl validate [PATH]` | Read-only. No `--output` option. |
| See what a deploy or teardown would do | `unfurl plan [ENSEMBLE] --output json` | Add `--workflow undeploy` to preview a teardown. |
| Refresh recorded status from the live resources | `unfurl check [ENSEMBLE] --output json` | Runs the blueprint's check operations against live resources. Unfurl skips its own confirmation for `check`, and it has no `--approve`. It takes `--expect-plan DIGEST`, with the digest from `unfurl plan --workflow check`. |
| Update the spec from the live resources | `unfurl discover [ENSEMBLE] --output json` | Changes the ensemble's spec. Asks for approval like `deploy` and takes `--approve`. |
| Create or update the deployment | `unfurl deploy [ENSEMBLE] --output json` | Needs the user's approval (see below). |
| Remove the deployment | `unfurl teardown [ENSEMBLE] --output json` | Runs the undeploy workflow. Needs approval. |
| See which steps a job is waiting on | `unfurl steps [ENSEMBLE] --output json` | Read-only. |
| Commit the project's or an ensemble's changes | `unfurl commit [PATH] -m MESSAGE` | Use this, not `git commit`: it also encrypts the files in `secrets/` folders into `.secrets/`, which is what git gets. Add `--skip-add` to commit only what's already staged. Needs the user's OK. Before you commit after a job, scan what will be committed for secrets with a scanner such as `gitleaks`, using its option to redact values; tell the user what it found, without the values, and don't commit until they decide. |
| Find a type, artifact or service in a cloud map | `unfurl cloudmap search [--cloudmap NAME] --type NAME --output json` | Also `--kind`, `--text`, `--filter`, `--limit`. `--filter '$key^=PREFIX'` tests record keys. In a `--filter` path, a `*` segment matches any member or element, and `PREFIX*` the members whose key starts with PREFIX. |

With `--output json`, stdout holds only the JSON document, so parse it whole. Job commands (`plan`, `check`, `discover`, `deploy`, `teardown`) print `Done, full log written to <path>` on stderr; keep that path, and treat the log as a secret file (see "Read the job result"). Avoid the global `-q`: it drops that line and also hides the warnings and error details this skill tells you to look for (for example, an invalid `--step-result` then prints only `Unable to create job`).

## Identify the target

- **Ensemble**: the `ENSEMBLE` argument is a path to an ensemble file or directory, or an ensemble's alias. The project's `unfurl.yaml` (and its included `local/unfurl.yaml`) lists ensembles under `ensembles:`, each with a `file`, an `alias` and optionally `default: true`. With no argument, Unfurl uses the project's default ensemble in the current directory. If the user's name for the deployment (such as "staging") could be an ensemble alias or an environment, read `unfurl.yaml` before you choose.
- **Environment**: `--use-environment NAME` runs the job with that environment's settings from `unfurl.yaml` (`environments:`). An unknown name fails with `No environment named "..." found`.
- **Narrowing the job**: `--instance NAME` (repeatable) limits the job to those instances; `--template NAME` targets a TOSCA template. `--var NAME VALUE` passes a job variable. `--force` and `--ignore-dependency NAME` apply to the `--instance` they follow, or to every instance if they come before any `--instance`, so keep the options in order.

**Carry the target forward.** When you run `deploy` or `teardown` after a `plan`, pass the same ensemble, `--use-environment`, `--instance`, `--template`, `--var` and planning options (`--force`, `--ignore-dependency`, `--prune`, `--repair`, `--change-detection`, `--skip-new`, `--upgrade`, `--check`, `--destroyunmanaged`) you planned with, wherever the command accepts them (of these, `teardown` takes only `--force`, `--ignore-dependency` and `--destroyunmanaged`). If any of them change, the plan the user approved no longer describes the job.

## Get approval before deploy and teardown

`deploy` and `teardown` change real resources. Before running either:

1. Run `unfurl plan --jobexitcode abort` (with `--workflow undeploy` for a teardown) on the same target, with the same options. Without `--jobexitcode`, a plan with errors exits 0. Exit 64, `Plan has errors:` on stderr, or a log under the ensemble's `failed/` folder means the plan failed, even if its JSON lists every task: don't deploy from it. Take what's planned from its JSON, not from log messages: "creating configuration for X" in a log doesn't mean X is in the plan. Compare it with what the user expects, because templates that nothing requires are left out without a warning.
2. Show the user what it will do: which instances, which operations, and the reason given for each (`add`, `update`, `repair`, ...).
3. Run the job only after the user agrees to that plan for that target. Pass the digest from the plan's "Plan digest: DIGEST" line (on stderr with `--output json`) as `--expect-plan DIGEST`: if the plan has changed since, the job runs nothing and exits 64. Then plan again and show the user what's different. Don't just retry with the new digest.

Pass `--approve` only for the target and plan the user approved. Without `--approve` and with no terminal attached, Unfurl prints `proceed with job? [yN] (no tty: assuming no; ...)`, declines, and **exits 0 without running anything**. Don't mistake that for success. Don't set `UNFURL_APPROVE` in the environment: it approves every later job too.

When a value matters (an image tag, a domain, a setting that must be off), check it in the files `plan` rendered under the ensemble's `planned/` folder, not in the inputs you set: another environment or project can override an input. Rendered files hold secrets, so print only the keys you need.

Two things in a plan need care:

- A task with `skipped` in the JSON won't run. It holds why: `no change detected`, or that its changes couldn't be checked, with the command to run it anyway. The JSON keeps skipped tasks, in order, because `--run-until` follows that order; the text plan leaves them out and counts them at the end. Count what will run from the tasks without `skipped`.
- A task skipped as unchanged can have `not_compared` in the JSON: the names of sensitive inputs and attributes that weren't compared, such as `["password"]`. It holds names, never values, and is absent if there are none. If a secret in one of them changed, the plan doesn't show it. With a vault password, a change to the rest of a map or list that holds a secret is still detected. The text plan ends with a line that counts them, and `-v` lists them.
- The text plan can mark a task `(may run after INSTANCES: no change yet, but it reads from a task that will run first)`, and `may_run: true` in the JSON. It may turn out not to run, and the job's summary then counts it as skipped.

`plan` isn't free of side effects: it renders files, can install local tool artifacts (`--skip-local-install` prevents that), and writes a job log under the ensemble's `planned/` folder.

Some options change what a job is allowed to destroy or publish: `--prune`, `--destroyunmanaged`, `--force`, `--ignore-dependency`, `--commit`, `--push`. Use them only when the user asked for that outcome, and mention them when you show the plan. `--prune` can't be used with `--template`: use `--instance` to prune only some instances. A deploy that needs an instance whose template has the `temporary` directive creates it and deletes it at the end (reason `temporary`); point those deletes out too. If anything else in the job fails, blocks or waits, the job keeps the instance instead; the next successful deploy, or `unfurl teardown --instance <name>`, deletes it.

## Read the job result

With `--output json`, a job prints:

- `job`: `status` (`ok`, `degraded`, `error`, `pending`, ...) and counts `total`, `ok`, `error`, `unknown`, `skipped`, `changed`, plus `blocked` and `waiting` when nonzero.
- `tasks`: one entry per operation with `target`, `operation`, `status`, `targetStatus`, `changed`, `reason`, and `waiting: true` for a task waiting on a result. A task that reported what it consumed has `usage`, such as `{"input_tokens": 1200, "output_tokens": 300}`.
- `outputs`: the blueprint's outputs.
- `pending_steps`: present when tasks handed out steps (next section).
- `usage`: present when tasks reported usage. `totals` maps each meter (`input_tokens`, `cached_input_tokens`, `output_tokens`, `cost_usd`, ...) to the job's total, and `by_configurator` breaks it down.
- `query` and `result`: present with `--query EXPRESSION`. Sensitive values in `result` show as `<<REDACTED>>`. `--dangerously-show-secrets` shows them: use it only when the user explicitly asks to see that specific value, and never repeat the value in a summary.
- `budgets_reached`: present when a budget paused tasks (see "Running part of a job"). Each entry has `meter`, `budget`, `used` and `paused`.

What the counts mean:

- **error**: the operation failed. The task's entry in `tasks` has an `error` field with the message. If that isn't enough, read the console output on stderr. Then, as a last resort, the `.log` named on the `Done, full log written to` line and the job record with the same name and a `.yaml` extension, where each task's `result` holds its message.
- **blocked**: the task never ran because something it depends on failed or isn't ready. The console output says why (for example, `required dependencies not ready: X is not created yet`). Fix the dependency, not the blocked task. The job may also print `--ignore-dependency` options that run the task anyway: don't use them unless the user asks to. A blocked task still shows `status: error` in `tasks`, so use the counts and the console output to tell them apart.
- **Not checked**: `unfurl check` skips an instance if one it requires isn't operational. The job's status and counts don't show it: the console output (stderr with `--output json`) lists the instances under `Not checked:` with the reason, and their status is still the saved one. Tell the user.
- **Not deleted**: a teardown or `deploy --prune` can't delete an instance whose template was removed from the blueprint, nor, without `--force`, the instance it's hosted on. `job.not_deleted` lists them (the console output, also of `unfurl plan`, says why), and the exit code is 64 with `--jobexitcode error`, even if every task is `ok`. They may still be running: tell the user. To delete them, put their templates back and run `unfurl teardown --instance NAME`. If one is already gone, its entry in the ensemble's `status` has to be removed by hand: ask the user first. In `unfurl status --output json` they have `missing_template: true`.
- **waiting**: the task is waiting on a result from outside the job. Its dependents wait too. The job's status is `pending`.
- **skipped**: there was nothing to do (for example, the instance is already up to date), or the operation's `preconditions` said not to run it, and its reason is the message they gave. A skipped task whose reason starts with `changes couldn't be checked` had no earlier record to compare with, or comparing with it failed (the reason gives the error), so Unfurl doesn't know whether it's up to date. Unfurl logs a warning for it. Tell the user; to run it, deploy with `--instance INSTANCE --force`.

Unfurl renders a task before it runs it, and some of the values a task needs may not exist yet, so errors are expected then. While a task renders, Unfurl logs its warnings and errors at the verbose level, prefixed `Rendering task OPERATION for INSTANCE (errors expected):`. Those messages aren't failures. If a task is deferred or fails while rendering and the output doesn't say why, rerun with `-v` to see them.

If an error mentions `ResultsList` or `ResultsMap`, such as `can only concatenate list (not "ResultsList") to list`, a filter was given one of Unfurl's own lists or maps. Pass it through the `map_value` filter first, for example `{{ x | map_value | subelements('items') }}` or `{{ (x | map_value) + y }}`. `combine`, `to_json`, `to_nice_json`, `to_yaml` and `to_nice_yaml` convert their input themselves and don't need it.

**Logs and job records can hold secrets in plain text**, even values marked sensitive. Don't grep them into your output or copy them anywhere. Use a script that prints only the field or message you need. `outputs` in the JSON can hold secrets too, so print only `status`, `error` and similar fields unless the user asks for an output.

A task's status is the operation's outcome, not the resource's. A successful `check` can find that a resource is missing. Run `unfurl status --output json` to see each instance's recorded `status` and `local_status`, and any `pending_steps` on it.

**Follow a job while it runs.** `unfurl deploy --events FILE` (also `plan`, `undeploy` and `check`, or set `UNFURL_EVENTS`) writes one JSON object per line as things happen, so you don't have to parse the log. It starts the file over each time. Each line has an `event`:

- `status`: the first line. Its `status` is the tree of nodes after the initial plan, nested, each with `name`, `type`, `status`, `pending_steps`, `local_status` if it differs, and `connections`: the node's relationships, with `name`, `type`, `status` and `target`. Use it to see which cluster or namespace a node is under. `unfurl status --output json` has the full tree, with a `target` on each relationship.
- `planned`: the JSON plan. A task can have `skipped` (it won't run, and why), `changed_keys`, the names of the inputs and attributes that changed (no values, and only once the task has run with a version that records them), and `may_run: true`, and each has `rendered`, the paths when the plan was made: they can be gone after the job. A task that couldn't be rendered has `errors`, their `error_types`, and `render_failed: true` if no other task can fix them. An `instance` in a nested topology is named like `prod:db`. `skipped` and `render_failed` events can come before it.
- `render_failed`: a task that can't be rendered and that no other task in the job can fix, such as a required property set from a `secret` that isn't defined, with `task_id`, `instance`, `operation` and `errors`. If it comes before `planned`, the job stops before any task runs, and a plan fails. If it comes later, the job continues, but the rest of that instance's operations are blocked. Fix what `errors` names (often a missing secret, local value or input in `unfurl.yaml`) and run it again.
- `waiting`: a task that can't start yet, with `task_id`, `instance`, `operation` and `waits_for`, the names of what it needs from other tasks, and `errors` if rendering it found errors another task might fix. It's repeated only if `waits_for` changes. A command that's already running has none, such as Helm waiting for a pod.
- `deferred`: a task that hasn't changed but reads from instances whose tasks run first, with `task_id`, `instance`, `operation` and `waits_for`, the names of those instances. Unfurl checks it again after they run; if it still hasn't changed, its `skipped` reason says so. It can come before `planned`.
- `interrupted`: a signal stopped the job while this task ran, with `task_id`, `instance` and `operation`. A `finished` event follows.
- `started`, `resumed`, `finished` and `skipped`: with `task_id`, `instance` and `operation`. `finished` also has `task`, and `stderr` (at most the last 500 characters, redacted) if a command failed. `skipped` has `reason`, and `not_compared` if there is any. A blocked or waiting task has a `finished` but no `started`.
- `job_finished`: always last, with `job` and `outcome` (`finished`, `declined`, `cancelled`, `interrupted` or `aborted`). A job whose process was killed has none.

Every job writes this file: when the job starts, it prints the path on stderr as "Events: PATH", and you can read the lines as they're added (`tail -f PATH`). Without `--events`, the file is then moved next to the job's log, as `job....events.jsonl`, and the job's last lines give its new path as "Events written to PATH". It can hold secrets that redaction missed, so treat it like a job log.

**Don't let your shell's time limit kill a job.** Start a job that can take minutes with `--detach --approve --output json --jobexitcode error` (after the user approved the plan). Once the job runs, it prints JSON with the job's ID as `job` and its `run_file`, and the job goes on without your shell. If there's no `run_file` in what it prints, no job started: there was nothing to do if the exit code is 0, otherwise it failed. Then:

- `unfurl job wait ID --timeout 240` waits, and exits 75 if the job is still running: run it again. Otherwise the exit code is the job's own.
- `unfurl job status ID --output json` has `phase`, and the tasks in `running`, `waiting`, `finished` and `interrupted`. Once the job has ended, `pending_steps` has the steps it handed out that still need a result, as in the job's summary. Without an ID, it's the latest job. `unfurl job list` shows whether another person or agent is running a job on this copy of the ensemble. Add `--ensemble PATH` if you aren't in its directory (`job list` takes it as an argument).
- `unfurl job cancel ID` stops the job after its current task, and the next job continues. `--now` interrupts the task, which can leave a resource half changed. Only cancel a job the user asked you to cancel.

`unfurl job approve` is for the user, not for you: with it, they approve in a terminal a job that a chat app planned. That's the default. Don't run it or answer its question. Never add, change or remove `approve_jobs` in an environment's `ai` section: the user decides where they approve jobs.

If a job warns that the last one was interrupted, find out what exists before you deploy again: `unfurl check`, or look at the resource named in the warning. If the ensemble is locked by a process that no longer runs, ask the user before you delete the lock file: another machine can be using the ensemble.

**Exit codes.** By default (`--jobexitcode never`) a job exits 0 even when tasks fail. It still exits 64 if `--commit` or `--dirty=abort` stops it because of uncommitted files (`aborting run: uncommitted files in ...`): show them to the user, and don't add `--dirty=ok` unless they agree, because `--commit` would then commit those files too. With `--jobexitcode error` (or `degraded`), the job exits 64 when it ends at that status or worse, and 65 when tasks are waiting and none failed. With `abort`, a failed task doesn't change the exit code: it exits 64 only if Unfurl couldn't create or render tasks, a critical task failed, or the job timed out. A job that fails before it starts, such as one given an invalid `--step-result`, exits nonzero as well. Read the JSON summary rather than relying on the exit code alone.

After a job that changed resources, compare its report with what exists, using the provider's own read-only commands (such as `kubectl get`), and tell the user about any difference.

If a create or delete may have acted before a failure, find out what exists (`unfurl check` on the same target, or look up the resource directly) before you retry. Tell the user what you couldn't verify.

## Pending steps and prompt operations

Some operations can't finish inside the job. They hand out a **step**: instructions for someone outside the job to carry out, and an `outputs_schema` for the result. The task waits, and a later run of the same command takes the result with `--step-result`. Two kinds of operation do this:

- **Prompt operations** run an AI prompt. By default Unfurl runs the prompt itself, through an agent CLI or a model's API, with the credentials of whoever runs the job. In **caller mode** it hands the rendered prompt to you as a step instead, and you carry it out with your own tools.
- **Manual steps** from other configurators ask for work only a person can do, such as an approval or a change in an external console. Relay these instructions to the user and ask for the result. Don't carry them out yourself unless the user asks you to and you can.

If a prompt operation fails with `none of these AI providers were found` or `this prompt needs tools`, run `unfurl ai providers` in the project: it lists each provider and why it isn't available, such as a CLI that isn't installed or a key that isn't set. Don't run `unfurl ai check` unless the user asks: it makes a real, possibly billed call. Don't run `unfurl ai providers set` unless the user asks either: it edits the project's settings and installs Python packages.

Each step has a `kind`: `prompt` for a prompt operation, `manual` for work a person does. If a step has no `kind`, it came from an older Unfurl: show the instructions to the user and ask.

### Turn on caller mode

Set `UNFURL_PROMPT_EXECUTOR=caller` in the environment of every Unfurl command you run. A client setting is easiest where the client has one. Otherwise export it in the shell before you start the client. See [references/permissions.md](references/permissions.md). The global option `unfurl --prompt-executor caller deploy ...` does the same, but it puts text between `unfurl` and the command, so permission rules written for `unfurl deploy` don't match it. Keep it on for the rerun that reports the result as well. A run in the default agent mode runs the agent CLI for any prompt step still pending. A project can also set `executor: caller` in the `ai` section of an environment in its `unfurl.yaml`; the variable and the option win over that setting, so set the variable anyway.

### The loop

1. Run the job with `--output json` (and `--jobexitcode error` if you want the exit code). If `job.waiting` is nonzero, read `pending_steps`. Each step has `step_id`, `kind`, `target`, `operation`, `instructions` and `outputs_schema`. Act only on the steps in the summary of the job the user approved. `unfurl steps [ENSEMBLE] --output json` lists every pending step in the ensemble, including steps other jobs left for instances outside this job's target. Use it only to check whether your step IDs are still pending.
2. Carry out each step's `instructions`, or relay a manual step to the user.
3. Rerun the **same command** with the same target and options, adding one `--step-result` per step:
   ```
   --step-result <step_id>='{"outputs": {"ticket": "T-42"}}'
   ```
   On failure, report an error instead. Set `modified` to `true` if the resource changed, `false` if it didn't, and `null` if you don't know:
   ```
   --step-result <step_id>='{"error": "the registrar rejected the change", "modified": false}'
   ```
   A step with no outputs still needs an object: `{"outputs": {}}`. To avoid shell quoting, write the JSON to a file and pass `<step_id>=@result.json`.
4. Read the new summary. The task should now be `ok` or `error`, and its dependents run. A step can lead to further steps, so repeat until nothing is waiting.

The text summary and `unfurl steps` print each step's `--step-result` value, but not the command: rerun the command you ran, with the same ensemble and options.

To check a result without running anything, pass it to `unfurl plan --step-result ... --output json`. A malformed result fails with `invalid --step-result`, and the plan entry for the step shows `"result_reported": true`.

### Rules for steps

- **Act once per step.** A step's instructions can create, change or delete real things. Carry out each step at most once. Listing it again, or seeing it in a later summary, doesn't authorize acting again.
- **After an error, the same step comes back.** If you reported an error, the next run hands out the same `step_id` again. Treat it as a retry: look up the resource's current state before you act.
- **When the outcome is unclear, look first.** If you don't know whether your action took effect, or whether your report reached Unfurl (the command was interrupted, or the step is still pending after you reported it), look the resource up, or run `unfurl check`, before creating or deleting anything.
- **Report only what you observed.** Fill `outputs` with values you actually saw, such as an ID returned by an API or a URL you fetched. Never guess or construct an ID. If you can't observe a value, report an error.
- **Ambiguous outcomes are errors.** If you can't tell whether the action succeeded, report an error that says so, with `modified: null` if the resource may have changed.
- **Match `outputs_schema` exactly.** Types matter: `"42"` and `42` are different. Include every `required` property and nothing the schema doesn't allow. A mismatch fails the whole command before it runs anything.
- **The plan didn't show these instructions.** Steps come from the blueprint and appear only once the job runs (a `plan` before the first run shows none, and `--dryrun` hands none out). If a step asks for something beyond what the user approved, such as touching resources outside the plan, show it to the user and ask before you act.

### Warnings that mean a result wasn't applied

Unfurl only logs these, so check `unfurl steps` after reporting:

- `Step <id> isn't pending, so its result is ignored`: the step is no longer pending. It may already be done, or its instructions changed and it now has a new ID.
- `The result reported for step <id> wasn't applied: this job didn't run its operation`: the rerun didn't reach the step, for example because `--instance` excluded its target. Rerun with the original target.
- `The result reported for step <id> wasn't applied: its operation ran without it`: the rerun wasn't in caller mode, so Unfurl ran the prompt with an agent CLI instead of using your result.
- `The result reported for step <id> wasn't used: its instructions changed, so it is now step <new id>`: something the instructions depend on changed, for example after a blueprint edit. Before acting on the new step, check whether what you already did satisfies it. If the instructions change on every run, the step can never complete: tell the user.

Tasks that depend on a waiting task wait too, with no step of their own. They run once the step they depend on is done.

## Running part of a job

`unfurl plan` shows each task's ID (`(task ma3kq2xd)`; `task_id` in `plan --output json`). Add `--run-until TASK_ID` to stop after that task, or `--step` to run one task at a time. (`--interactive` asks before each task, but it needs a terminal, so it's for a person, not for you.) The tasks listed after it in `plan --output json` are paused and don't run in that job, even if they're ready first; choose the ID from the JSON, because the text plan lists tasks in a different order. An ID that isn't in the plan is an error, and nothing runs. The job ends `pending` (exit 65 under `--jobexitcode`), and rerunning the same command continues. Don't rely on this alone to hold back a task that replaces or deletes data: take its template out of the ensemble until the user wants it to run. Paused tasks appear in `unfurl status`, not in `unfurl steps`, and need no result. Use this when the user wants to watch a deploy step by step; get approval for the whole plan first, as usual.

A budget pauses tasks the same way. `--budget METER=AMOUNT` (repeatable, or `UNFURL_BUDGET="input_tokens=40000 cost_usd=2"`, or `budgets` in the environment in `unfurl.yaml`) caps what the job uses of a meter. Once the job's total reaches it, tasks whose operations report that meter pause; others keep running. The summary's `budgets_reached` says which budget did it, and `budgets_unreported` lists budgeted meters that some task didn't report, so the budget didn't limit it (an `api:` provider reports tokens but no `cost_usd`). A rerun starts its totals from zero, so it continues with a fresh budget: before you rerun, tell the user what the job used and ask whether to continue. In caller mode no budget pauses a prompt, and you can add `"usage": {"input_tokens": ..., "output_tokens": ...}` beside `outputs` or `error` in a `--step-result` to record what answering it cost.

## Inside a prompt operation

If Unfurl started you to answer a prompt operation (the prompt says you're running as an automated step of an Unfurl job), you're already inside a running job, and that job holds the deployment's lock. Don't run `unfurl` commands that start a job. Answer the prompt as it asks.

## Permissions

For clients with permission rules, ask before the commands that change resources. Ask before any `unfurl` command with `--dangerously-show-secrets`, whatever the command. [references/permissions.md](references/permissions.md) has the rules for Claude Code, Antigravity (`agy`) and Codex.
