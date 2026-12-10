# Permission rules for Unfurl commands

Allow the commands that only read, and have the client ask before the commands that change resources.

Ask before any command with `--dangerously-show-secrets`, whatever the command, because it prints secrets. Claude Code's rule below catches the option anywhere in the command. The `agy` and Codex rules match only a command's leading words, so they can't catch it; there the agent asks because the skill tells it to.

## Claude Code

Add to `.claude/settings.json` (shared with the project) or `.claude/settings.local.json` (yours only):

```json
{
  "env": {
    "UNFURL_PROMPT_EXECUTOR": "caller"
  },
  "permissions": {
    "allow": [
      "Bash(unfurl ai docs *)",
      "Bash(unfurl status *)",
      "Bash(unfurl steps *)",
      "Bash(unfurl validate *)"
    ],
    "ask": [
      "Bash(unfurl deploy *)",
      "Bash(unfurl teardown *)",
      "Bash(unfurl * deploy *)",
      "Bash(unfurl * teardown *)",
      "Bash(unfurl *--dangerously-show-secrets*)"
    ]
  }
}
```

- `env` sets `UNFURL_PROMPT_EXECUTOR` for every command, so prompt operations hand their prompts back as steps and commands keep the plain `unfurl <command>` form. Allow rules don't match a command that starts with an assignment such as `UNFURL_PROMPT_EXECUTOR=caller unfurl status`, so that form prompts every time.
- `Bash(unfurl status *)` also matches a bare `unfurl status`.
- The `unfurl * deploy *` and `unfurl * teardown *` rules catch a global option before the command, such as `unfurl -q deploy` or `unfurl --prompt-executor caller deploy`, which `Bash(unfurl deploy *)` doesn't match. The allow rules don't match those forms either, so `unfurl -q plan` prompts.
- Claude Code checks `deny`, then `ask`, then `allow`, and the first match wins. Ask and deny rules also match inside compound commands such as `cd x && unfurl deploy`.
- `plan` isn't in the allow list because it writes a log under the ensemble's `planned/` folder and can install local tool artifacts, so Claude Code asks each time. Add `--skip-local-install` to a plan that only previews.
- Consider asking before `unfurl discover *` and `unfurl check *` too: `discover` changes the ensemble's spec, and `check` runs the blueprint's check operations against live resources.
- Rules match a command's text, not the program that runs, so they aren't a security boundary.

## Antigravity CLI (`agy`)

Add to `~/.gemini/antigravity-cli/settings.json` (macOS/Linux) or `%USERPROFILE%\.gemini\antigravity-cli\settings.json` (Windows):

```json
{
  "permissions": {
    "allow": [
      "command(unfurl ai docs)",
      "command(unfurl status)",
      "command(unfurl steps)",
      "command(unfurl validate)",
      "command(unfurl cloudmap search)"
    ],
    "ask": [
      "command(unfurl deploy)",
      "command(unfurl teardown)",
      "command(unfurl undeploy)",
      "command(unfurl discover)",
      "command(unfurl check)",
      "command(unfurl plan)",
      "command(regex:unfurl -\\S+ (deploy|teardown|undeploy|discover|check|plan))",
      "command(unfurl --prompt-executor caller deploy)",
      "command(unfurl --prompt-executor caller teardown)",
      "command(unfurl --prompt-executor caller undeploy)",
      "command(unfurl --prompt-executor caller discover)",
      "command(unfurl --prompt-executor caller check)",
      "command(unfurl --prompt-executor caller plan)",
      "unsandboxed(unfurl deploy)",
      "unsandboxed(unfurl teardown)",
      "unsandboxed(unfurl undeploy)",
      "unsandboxed(unfurl discover)",
      "unsandboxed(unfurl check)",
      "unsandboxed(unfurl plan)"
    ]
  }
}
```

- **Prefix matching, not `*` globs:** `agy` uses `command(...)` and `unsandboxed(...)` instead of `Bash(...)`. Targets match by literal word/token prefix by default, so write `command(unfurl status)`, not `command(unfurl status *)` (which looks for a literal `*` token).
- **Global flags before the subcommand:** `regex:` evaluates each whitespace-separated token as an anchored regex (`^(?:pattern)$`), so `unfurl -\S+ ...` catches single-token flags like `-q`, while two-token flags like `--prompt-executor caller` need their own rule.
- **Precedence and compound commands:** `agy` checks `deny`, then `ask`, then `allow`. Compound shell operators (`&&`, `||`, `;`, `|`, `$(...)`, backticks, `$VAR`, `{a,b}`) and wrapper commands (`env`, `timeout`, `xargs`, ...) disable prefix matching and re-prompt.
- **Terminal sandbox and `unsandboxed(...)`:** Under `agy`'s `Default` and `Auto` presets, `command(...)` only allows running inside the OS sandbox (no network access, no `.env` reads, and no paths outside the workspace and `/tmp` such as `~/.unfurl_home`, `~/.aws`, `~/.kube`, `~/.ssh`, or a Docker socket). Commands that need network access or host credentials require matching `unsandboxed(...)` rules (or approval) to run outside the sandbox. Add `unsandboxed(unfurl status)` and `unsandboxed(unfurl search)` to `allow` if you want read-only commands that access `~/.unfurl_home`, `.env`, or a remote cloud map to run outside the sandbox without prompting.
- **`plan` and `check` ask:** `plan` writes a log under the ensemble's `planned/` folder and can install local tool artifacts. Add `--skip-local-install` to a plan that only previews. `check` runs the blueprint's check operations against live resources.
- **Setting `UNFURL_PROMPT_EXECUTOR=caller`:** `agy`'s `settings.json` has no top-level `env` block for shell commands (and prepending `UNFURL_PROMPT_EXECUTOR=caller unfurl ...` on the command line breaks prefix matching). Export `UNFURL_PROMPT_EXECUTOR=caller` in your shell before launching `agy`, or use a `PreToolUse` hook in `.agents/hooks.json` matching `run_command` to prepend it via `overwrite.CommandLine`.

## Codex

Set caller mode in the trusted project's `.codex/config.toml`, or in `~/.codex/config.toml` to use it across projects. Codex then passes the setting to both the initial Unfurl command and the rerun that submits `--step-result`. [Codex configuration](https://developers.openai.com/codex/config-basic/) · [Shell environment settings](https://developers.openai.com/codex/config-reference/)

```toml
[shell_environment_policy.set]
UNFURL_PROMPT_EXECUTOR = "caller"
```

To request approval for live job commands, add this optional rule to `.codex/rules/unfurl.rules` in the trusted project and restart Codex. It also covers `undeploy`, the alias for `teardown`, and `check`, which runs live operations without an Unfurl confirmation prompt. [Codex command rules](https://developers.openai.com/codex/rules/)

```python
prefix_rule(
    pattern = ["unfurl", ["deploy", "teardown", "undeploy", "discover", "check"]],
    decision = "prompt",
)
```

Rules match argument prefixes. The environment setting keeps the command in the matching form, such as `unfurl deploy staging`. A global option before the command, as in `unfurl --prompt-executor caller deploy staging`, falls outside this rule. To check the rule without executing a deployment, run the following command.

```sh
codex execpolicy check --rules .codex/rules/unfurl.rules -- unfurl deploy staging
```

Keep `status`, `steps`, `validate`, and `plan` under the normal sandbox policy. A Codex `allow` rule can permit execution outside the sandbox. Planning writes files and can install local tool artifacts. Use `--skip-local-install` for a preview that should skip installation.

Obtain the user's approval for the deployment plan and target before passing Unfurl's `--approve`. In caller mode, the browser, connector, or command used to carry out a pending step has its own permissions.
