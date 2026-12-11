#!/usr/bin/env python3
"""Two-profile Claude Code integration probe with synthetic conversation data."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid

ROOT = Path.home() / "Library/Application Support/Claude Profile Switch Proof"
CLAUDE = shutil.which("claude")


def launch_parameters(profile, args, extra_env=None):
    if not CLAUDE:
        raise RuntimeError("Claude Code was not found on PATH.")
    config = ROOT / "profiles" / profile
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {key: os.environ[key] for key in
           ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "TERM")
           if key in os.environ}
    env["CLAUDE_CONFIG_DIR"] = str(config)
    env.update(extra_env or {})
    return [CLAUDE, *args], env


def invoke(profile, args, cwd=None, capture=True, extra_env=None, pass_fds=()):
    command, env = launch_parameters(profile, args, extra_env)
    timeout = 10 if args[:2] == ["auth", "status"] else 180
    result = subprocess.run(
        command, cwd=cwd, env=env, text=True, capture_output=capture,
        timeout=timeout if capture else None, pass_fds=pass_fds,
    )
    if result.returncode:
        if capture and "--print" in args:
            try:
                message = json.loads(result.stdout).get("result", "")
            except ValueError:
                message = ""
            if isinstance(message, str) and message.startswith("You've hit your "):
                raise RuntimeError(f"Profile {profile}: {message.splitlines()[0]}")
        raise RuntimeError(f"Profile {profile}: claude {args[0]} exited {result.returncode}.")
    return json.loads(result.stdout) if capture else None


def identity(profile, cwd):
    status = invoke(profile, ["auth", "status", "--json"], cwd)
    email = status.get("email")
    if not status.get("loggedIn") or not isinstance(email, str) or not email:
        raise RuntimeError(f"Profile {profile}: sign in with 'python3 proof.py login {profile}'.")
    if status.get("authMethod") != "claude.ai":
        raise RuntimeError(f"Profile {profile}: expected Claude subscription sign-in.")
    return email.casefold(), status.get("orgId")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def session_settings(command="_hook"):
    helper = Path(__file__).resolve()
    hook = shlex.join([sys.executable, str(helper), command])
    return {"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": hook}
    ]}]}}


def turn(profile, cwd, prompt, source=None):
    event = cwd / f"session-{uuid.uuid4().hex}.json"
    args = ["--print", "--output-format", "json", "--tools", "",
            "--strict-mcp-config", "--settings", json.dumps(session_settings())]
    if source:
        args.extend(["--resume", str(source), "--fork-session"])
    args.extend(["--", prompt])
    try:
        response = invoke(profile, args, cwd, extra_env={"SWITCH_PROOF_EVENT": str(event)})
        if response.get("is_error") or response.get("subtype") != "success":
            raise RuntimeError(f"Profile {profile}: Claude reported an unsuccessful turn.")
        metadata = json.loads(event.read_text())
    finally:
        event.unlink(missing_ok=True)
    session_id = str(uuid.UUID(response["session_id"]))
    path = Path(metadata["transcript_path"]).resolve(strict=True)
    project_root = (ROOT / "profiles" / profile / "projects").resolve()
    if (metadata["session_id"] != session_id or not path.is_relative_to(project_root)
            or path.name != f"{session_id}.jsonl" or not path.is_file()):
        raise RuntimeError(f"Profile {profile}: unexpected session metadata or transcript location.")
    return session_id, path, response["result"]


def assert_unchanged(paths):
    for path, expected in paths.items():
        if digest(path) != expected:
            raise RuntimeError(f"Transcript was changed unexpectedly: {path.name}")


ORDER = "ABABABABA"


def current_identities(cwd):
    return {profile: list(identity(profile, cwd)) for profile in ("A", "B")}


def check_identities(expected, cwd):
    if current_identities(cwd) != expected:
        raise RuntimeError("At least one saved identity changed during the run.")


def save_state(path, state):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(state, indent=2) + "\n")
    pending.replace(path)


def verify_transcripts(turns):
    for previous in turns:
        assert_unchanged({
            Path(previous["original"]): previous["digest"],
            Path(previous["snapshot"]): previous["digest"],
        })


def prove(run_name):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", run_name):
        raise RuntimeError("Run name must contain 1–40 letters, digits, underscores or hyphens.")
    run = ROOT / "runs" / run_name
    cwd = run / "work"
    cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (run / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"Run {run_name} is active in another process.") from None
        run_turns(run, cwd)


def run_turns(run, cwd):
    manifest = run / "state.json"
    identities = current_identities(cwd)
    if identities["A"][0] == identities["B"][0]:
        raise RuntimeError("A and B must be signed in as distinct accounts.")
    if manifest.exists():
        state = json.loads(manifest.read_text())
        if state["identities"] != identities:
            raise RuntimeError("The saved run belongs to a different account pair.")
    else:
        state = {"identities": identities, "turns": []}
        save_state(manifest, state)

    turns = state["turns"]
    verify_transcripts(turns)
    print(f"Both accounts are signed in. Verified checkpoints: {len(turns)}/{len(ORDER)}.", flush=True)
    for index in range(len(turns), len(ORDER)):
        profile = ORDER[index]
        token = uuid.uuid4().hex
        prompt = (
            f"Remember this new synthetic token: {token}. "
            "Reply with every synthetic token from this conversation, including the new one."
        )
        source = Path(turns[-1]["snapshot"]) if turns else None
        print(f"Turn {index + 1}/{len(ORDER)} on profile {profile}.", flush=True)
        try:
            session, original, answer = turn(profile, cwd, prompt, source)
        finally:
            verify_transcripts(turns)
        if any(session == previous["session"] for previous in turns):
            raise RuntimeError("Claude reused an earlier session ID.")
        expected_tokens = [previous["token"] for previous in turns] + [token]
        if not isinstance(answer, str) or not all(value in answer for value in expected_tokens):
            raise RuntimeError(f"Profile {profile} did not recall every token at turn {index + 1}.")
        snapshot = run / f"{index + 1}-{session}.jsonl"
        shutil.copyfile(original, snapshot)
        checksum = digest(original)
        assert_unchanged({snapshot: checksum})
        check_identities(identities, cwd)
        turns.append({
            "session": session,
            "token": token,
            "original": str(original),
            "snapshot": str(snapshot),
            "digest": checksum,
        })
        save_state(manifest, state)
        print(f"PASS: {index + 1}/{len(ORDER)} turns. All tokens recalled; earlier transcripts intact.", flush=True)

    check_identities(identities, cwd)
    verify_transcripts(turns)
    print("PASS: A → B → A → B → A → B → A → B → A. Both logins persisted and all transcripts are intact.")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    login = subparsers.add_parser("login")
    login.add_argument("profile", choices=("A", "B"))
    probe = subparsers.add_parser("prove")
    probe.add_argument("--run", default="default", help="Resume this named run or create it if absent.")
    subparsers.add_parser("_hook", help=argparse.SUPPRESS)
    subparsers.add_parser("_interactive_hook", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command in ("_hook", "_interactive_hook"):
        fields = json.load(sys.stdin)
        event = Path(os.environ["SWITCH_PROOF_EVENT"])
        mode = "x" if args.command == "_hook" else "a"
        with event.open(mode) as output:
            output.write(json.dumps({key: fields[key] for key in ("session_id", "transcript_path")}) + "\n")
    elif args.command == "login":
        with tempfile.TemporaryDirectory(prefix="claude-switch-login-") as directory:
            invoke(args.profile, ["auth", "login", "--claudeai"], directory, capture=False)
    else:
        prove(args.run)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        sys.exit(f"Proof stopped: {error}")
