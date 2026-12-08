# Polaris Agent Instructions

These instructions apply to the whole repository unless a deeper
`AGENTS.md` overrides them.

## Source of truth

- Follow the repo's automated style and lint configuration in
  `pyproject.toml` and `.pre-commit-config.yaml`.
- If an instruction here conflicts with automated tooling, follow the
  automated tooling.

## Python environment

- This repository uses Pixi as the primary development environment manager.
- Check the root `.pixi/` and `pixi.toml` before creating or selecting any
  other Python environment.
- Prefer the `default` environment for Python tools such as `python`,
  `pytest`, `pre-commit`, `ruff`, and `mypy`: run `pixi run <command>` (or
  `pixi shell` for an interactive shell) from the repo root. This is the
  environment `pixi shell` creates, so it is usually the one already
  installed under `.pixi/envs/`.
- If the `default` environment is not available, fall back to an explicit
  Python environment such as `pixi run -e py314 <command>` (`py311`
  through `py314` are defined in `pixi.toml`). Note that selecting an
  environment that is not yet installed will make Pixi solve and install
  it, which can be slow.
- If no Pixi environment is installed at all, create the `default` one
  with `pixi install` from the repo root rather than building a separate
  virtual environment.
- Do not treat `pytest: command not found` in a plain shell as a missing
  dependency until you have tried the command through Pixi.

## Python style

- Keep Python lines at 79 characters or fewer whenever possible.
- Use `ruff format` style. Do not preserve manual formatting that Ruff
  would rewrite.
- Keep imports at module scope whenever possible. Avoid local imports
  unless they are needed to prevent circular imports, defer expensive
  dependencies, or avoid optional dependency failures.
- Avoid nested functions whenever possible. Prefer private module-level
  helpers instead.
- Put public functions before private helper functions whenever
  practical.
- Name private helper functions with a leading underscore when that fits
  existing repo conventions.


## Validation

- Run tests and linting through Pixi unless the task explicitly requires a
  different environment.
- Prefer `pixi run pytest` for tests (the `default` environment; see the
  "Python environment" section for fallbacks).
- Do not run `workflow_tests/test_deploy_workflow.py` during routine
  validation unless the user explicitly requests that workflow test.
- pre-commit on changed files is required before finishing; if sandboxed
  execution fails, request escalation and do not close the task until it has
  run or the user declines.
- Prefer `pixi run pre-commit run --files ...` for required validation.
- Prefer fixing lint and formatting issues rather than suppressing them.


## Commit messages

- Do not refer to issues or pull requests by number, such as `#564`, in
  a commit message. On a fork, GitHub renders the number as
  `E3SM-Project#564`, and the number means nothing once the commit is
  read outside its pull request. Name the related work in words instead.
  The pull request description is the place for issue and pull request
  links.

## GitHub pull requests and issues

- Do not hard-wrap. Write each paragraph and each bullet as a single
  line, however long. GitHub wraps them for display, and hard breaks
  make later edits show up as reflowed paragraphs in the diff.
- Start with a paragraph summarizing what the pull request or issue is
  about, then use sections for the detail.
- Follow `.github/pull_request_template.md`: the description goes at
  the top, keep only the checklist lines that apply, and use closing
  keywords for any issue the pull request fixes.
- Do not list individual commits in a pull request description. The
  commits are already on the pull request; describe what the change
  accomplishes as a whole instead.
- Do not describe testing in a pull request description. Testing goes
  in its own `Testing` comment on the pull request, which is what the
  template's checklist asks for.
- An issue should say what happens, what was expected instead, and
  enough about the configuration and commands used to reproduce it.

## Writing for human readers

These rules apply to anything a colleague reads: GitHub comments, pull
request descriptions, issues, plans, design notes. Not code comments or
commit messages, where a reader who wants the mechanism is already in the
right place. Per-artifact rules and worked examples are in
`.agents/skills/<artifact>/SKILL.md`, as plain markdown. Agents that do not
load skills by themselves should read the matching one before writing.
(`.claude/skills` is a link to the same directory.)

Assume that the audience or readership is a mache developer with
familiarity at a high level with the overall structure and intention of the
code base.

Never repeat explanations of existing, unchanged features already explained
in `docs`; instead, provide links to the relevant sections in `docs`.
Explanations are appropriate where there is a change, particularly one of a
conceptual nature. Explanations are also appropriate to highlight nuance
that informs the current discussion.

Write less; do not pack the same content into denser sentences. Keep
headings, tables and links. Colleagues mostly write unstructured prose, and
structure is an improvement on it. The problem is length.

- **Lead with the answer.** The first two sentences say what you found,
  changed, or propose. Setup and reproduction go last.
- **One point per paragraph, and few paragraphs.** Colleagues write one or
  two per comment; a recent AI-written one ran to thirty-five. That gap is
  the complaint. Say each thing once.
- **Do not narrate the mechanism.** The chain of calls, and why the fix is
  right, go in the commit message. Here, say what broke and where to look.
- **Cut clauses that qualify rather than inform**, and any sentence whose
  only job is to justify the one before it. One clause per sentence where
  one will do.
- **Use backticks about half as often as feels natural.** They are for what
  a reader would type or grep. Code blocks hold artifacts you did not
  write, never authored prose.
- **One document, one decision.** Anything still relevant after this merges
  is an issue, not a comment.

Sign anything posted to GitHub on someone's behalf: pull request
descriptions, issues, comments and release notes. Put the signature at the
end of a pull request description or release notes, below a line holding
only `---`, and on its own line at the top of anything else:

```
*Posted by <agent> on @<user>'s behalf*
```

That signature is only accurate when the user gave no significant input on
the content. When the text grew out of the user's own draft or substantial
direction, sign it instead with:

```
*Drafted by @<user> and <agent> together*
```

Name the agent, not the vendor: `Claude Code`, `Codex`, and so on. Add no
other attribution, such as a `Generated with Claude Code` line.
