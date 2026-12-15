#!/usr/bin/env python3
"""Run a headless Claude Code worker in its own git worktree.

  worker.py new <job>                      create worktree and branch foreman/<job>
  worker.py run <job> --allow "npm test"   first run sends brief.md, later runs resume
                                           the same session with fix-1.md, fix-2.md, ...

Everything for a job lives in <repo>/.foreman/<job>/, outside the worker's reach.
"""
import argparse
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

MAX_FIXES = 3

RULES = """

---
Working rules for this session (nobody is available to answer questions or approve prompts):
- Do the work yourself; do not hand it to another Claude session.
- First read CLAUDE.md (or AGENTS.md) here, if present, for the project's conventions.
- Work only inside the current directory. Change only what the task needs.
- Besides file edits, these shell commands are pre-approved: {commands}
  Run each one exactly as written, as its own call. A trailing ` *` means any arguments may follow;
  without it, extra arguments are refused. Adding `cd`, `;`, `&&`, `echo` or redirects gets it refused.
- If something is refused or missing, do not work around it. Finish what you can and report it.
- Do not commit, push, or switch branches. Leave the changes in the working tree.
- Do not weaken, skip or delete tests to make them pass.
- End with a short report: what changed per file, which commands you ran with their real results,
  assumptions you made, and anything unfinished.
"""


def die(message):
    sys.exit(f"error: {message}")


def git(*args, cwd=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        die(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.rstrip()


def main_root():
    """Root of the main checkout, even when called from inside a worktree."""
    first = git("worktree", "list", "--porcelain").splitlines()[0]
    return Path(first[len("worktree "):])


def save(job_dir, state):
    (job_dir / "state.json").write_text(json.dumps(state, indent=2, ensure_ascii=False))


def new(args):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.job):
        die("job name must be lowercase letters, digits and dashes")
    root = main_root()
    base = git("rev-parse", "--verify", "HEAD", cwd=root)
    job_dir = root / ".foreman" / args.job
    if job_dir.exists():
        die(f"{job_dir} already exists; pick another job name")

    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=root))
    exclude = common / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    if "/.foreman/" not in text.splitlines():
        exclude.write_text(text + ("" if not text or text.endswith("\n") else "\n") + "/.foreman/\n")

    dirty = git("status", "--short", cwd=root)
    worktree = job_dir / "worktree"
    git("worktree", "add", "-b", f"foreman/{args.job}", str(worktree), base, cwd=root)
    save(job_dir, {"base": base, "runs": 0, "session": None, "allow": []})
    print(f"worktree: {worktree}\nbranch:   foreman/{args.job}\nbase:     {base}\nbrief:    {job_dir / 'brief.md'}")
    if dirty:
        print(f"\nwarning: uncommitted changes in the main checkout are NOT in the worktree:\n{dirty}")


def run(args):
    job_dir = main_root() / ".foreman" / args.job
    if not (job_dir / "state.json").exists():
        die(f"no job '{args.job}'; run `new` first")
    state = json.loads((job_dir / "state.json").read_text())
    n = state["runs"]
    if n > MAX_FIXES and not args.extra_round:
        die(f"{MAX_FIXES} fix rounds used. Report to the user; --extra-round only if they ask for more.")

    prompt_file = job_dir / ("brief.md" if n == 0 else f"fix-{n}.md")
    if not prompt_file.exists():
        die(f"write {prompt_file} first")
    allow = list(dict.fromkeys(state["allow"] + args.allow))
    commands = ", ".join(f"`{c}`" for c in allow) or "none"
    prompt = prompt_file.read_text() + RULES.format(commands=commands)

    first = state["session"] is None
    session = state["session"] or str(uuid.uuid4())
    cmd = ["claude", "-p", "--output-format", "json",
           "--session-id" if first else "--resume", session,
           # Load no settings files. Personal plugins can stall an unattended run by asking
           # questions, and a repo's .claude/settings.json can run hooks or allow commands
           # the user never agreed to. Permissions come only from --allow.
           "--setting-sources", "", "--strict-mcp-config",
           "--permission-mode", "acceptEdits", "--permission-prompts", "none",
           "--max-budget-usd", str(args.budget),
           "--disallowedTools", "Bash(git commit *)", "Bash(git push *)"]
    if args.model:
        cmd += ["--model", args.model]
    if allow:
        cmd += ["--allowedTools"] + [f"Bash({c})" for c in allow]

    # Saved before launch so an interrupted run can still be resumed.
    previous = dict(state)
    state.update(runs=n + 1, session=session, allow=allow)
    save(job_dir, state)
    try:
        r = subprocess.run(cmd, input=prompt, cwd=job_dir / "worktree", capture_output=True, text=True)
    except FileNotFoundError:
        save(job_dir, previous)
        die("`claude` is not on PATH")
    (job_dir / f"run-{n}.json").write_text(r.stdout)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        save(job_dir, previous)  # never started, so it does not count as a round
        die(f"worker did not start (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:2000]}")

    ok = r.returncode == 0 and not out.get("is_error")
    print(f"status: {'finished' if ok else 'STOPPED EARLY'} ({out.get('subtype')})")
    print(f"round: {'initial' if n == 0 else f'fix {n} of {MAX_FIXES}'}   session cost so far: ${out.get('total_cost_usd') or 0:.2f}")
    print(f"session: {session}")
    denials = out.get("permission_denials") or []
    if denials:
        print("refused:")
        for d in denials:
            i = d.get("tool_input", {})
            print(f"  - {d.get('tool_name')}: {str(i.get('command') or i.get('file_path') or i)[:200]}")
    print(f"changed files (vs base {state['base'][:8]}):")
    git("add", "--intent-to-add", ".", cwd=job_dir / "worktree")
    print(git("diff", "--stat", state["base"], cwd=job_dir / "worktree") or "  none")
    print(f"\nworker's report (claims, not evidence):\n{out.get('result') or out.get('errors') or '(empty)'}")
    sys.exit(0 if ok else 1)


p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
sub = p.add_subparsers(required=True)
a = sub.add_parser("new")
a.add_argument("job")
a.set_defaults(func=new)
a = sub.add_parser("run")
a.add_argument("job")
a.add_argument("--allow", action="append", default=[], metavar="CMD", help="exact shell command the worker may run, e.g. 'npm test'; end with ' *' to allow any arguments; repeatable, remembered between rounds")
a.add_argument("--model", help="worker model; omit for the CLI default")
a.add_argument("--budget", type=float, default=5, help="USD ceiling per run (default 5)")
a.add_argument("--extra-round", action="store_true", help="go past the fix limit after the user agrees")
a.set_defaults(func=run)
args = p.parse_args()
args.func(args)
