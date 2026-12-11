#!/usr/bin/env python3
"""Keep one terminal open while switching between interactive Claude profiles."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

import handoff
import proof


ERRORS = (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired)
CLI_ERRORS = ERRORS + (KeyboardInterrupt,)



@contextmanager
def exclusive_lock(path):
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("This profile registry or conversation is already open.") from None
        yield lock.fileno()


def profiles_path():
    return proof.ROOT / "named-profiles.json"


def load_profiles():
    path = profiles_path()
    return json.loads(path.read_text()) if path.exists() else {}


def add_profile(name, existing, cwd):
    if name in ("q", "quit"):
        raise RuntimeError("Choose a profile name other than q or quit.")
    proof.ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive_lock(proof.ROOT / "profiles.lock"):
        profiles = load_profiles()
        if name in profiles:
            raise RuntimeError(f"Profile {name} already exists.")
        config = existing or name
        if any(profile["config"] == config for profile in profiles.values()):
            raise RuntimeError("That Claude configuration already has a name.")
        if not existing:
            proof.invoke(config, ["auth", "login", "--claudeai"], cwd, capture=False)
        identity = list(proof.identity(config, cwd))
        if any(profile["identity"][0] == identity[0] for profile in profiles.values()):
            raise RuntimeError("This account already has a named profile.")
        profiles[name] = {"config": config, "identity": identity}
        proof.save_state(profiles_path(), profiles)
    print(f"Registered {name} ({identity[0]}).")


def read_session(event):
    if not event.exists():
        raise RuntimeError("Claude did not report a session.")
    events = (json.loads(line) for line in event.read_text().splitlines())
    sessions = {(entry["session_id"], entry["transcript_path"]) for entry in events}
    if len(sessions) != 1:
        raise RuntimeError("Claude changed sessions in the terminal.")
    return next(iter(sessions))


def session_transcript(profile, event, previous):
    session_id, reported_path = read_session(event)
    session_id = str(uuid.UUID(session_id))
    transcript = Path(reported_path).resolve()
    projects = (proof.ROOT / "profiles" / profile / "projects").resolve()
    if not transcript.is_relative_to(projects) or transcript.name != f"{session_id}.jsonl":
        raise RuntimeError("Claude reported a transcript outside the selected profile.")
    if any(entry["session"] == session_id for entry in previous):
        raise RuntimeError("Claude reopened an earlier session without forking.")
    return session_id, transcript


def checkpoint(directory, profile, event, previous):
    session_id, transcript = session_transcript(profile, event, previous)
    if not transcript.is_file() or not transcript.stat().st_size:
        raise RuntimeError("Claude did not save a transcript. Send a message before exiting.")
    checksum = proof.digest(transcript)
    snapshot = directory / f"{session_id}.jsonl"
    partial = directory / f"copy-{uuid.uuid4().hex}.tmp"
    try:
        with transcript.open("rb") as source, partial.open("xb") as destination:
            shutil.copyfileobj(source, destination)
        proof.assert_unchanged({transcript: checksum, partial: checksum})
        partial.replace(snapshot)
    finally:
        partial.unlink(missing_ok=True)
    return {
        "profile": profile, "session": session_id, "original": str(transcript),
        "snapshot": str(snapshot), "digest": checksum,
    }


class DestinationError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def verify_destination(profile, state, cwd):
    config = profile["config"]
    expected = profile["identity"]
    pinned = state["identities"].get(config)
    if pinned is not None and pinned != expected:
        raise DestinationError("identity_mismatch", "This configuration was previously used with a different identity.")
    if list(proof.identity(config, cwd)) != expected:
        raise DestinationError("identity_mismatch", "The actual Claude account or organization differs from the registered profile.")
    if state["turns"]:
        source = state["identities"][state["turns"][-1]["profile"]]
        if source != expected and (not source[1] or source[1] != expected[1]):
            raise DestinationError("transfer_denied", "Conversation transfers require the same verified organization.")


def remove_launch_event(event):
    try:
        event.unlink(missing_ok=True)
    except OSError:
        print("Could not remove the local launch event.", file=sys.stderr, flush=True)


def prepare_launch(directory, manifest, state, name, profile):
    event = directory / f"launch-{uuid.uuid4().hex}.json"
    args = ["--settings", json.dumps(proof.session_settings("_interactive_hook"))]
    previous = state["turns"]
    prompt = None
    if previous:
        source = previous[-1]
        if state["identities"][source["profile"]] == profile["identity"]:
            args.extend(["--resume", source["snapshot"], "--fork-session"])
        else:
            context = handoff.build_context(directory, previous)
            if context is not None:
                prompt = handoff.initial_prompt(context)
    proof.save_state(manifest, {**state, "pending": {"profile": name, "event": event.name}})
    return event, args, prompt


def save_checkpoint(directory, cwd, manifest, state, profile, event):
    previous = state["turns"]
    proof.verify_transcripts(previous)
    verify_destination(profile, state, cwd)
    entry = checkpoint(directory, profile["config"], event, previous)
    updated = {
        **state, "turns": [*previous, entry],
        "identities": {**state["identities"], profile["config"]: profile["identity"]},
    }
    proof.save_state(manifest, updated)
    return updated


def launch(directory, cwd, manifest, state, name, profile, lock_fd):
    verify_destination(profile, state, cwd)
    event, args, prompt = prepare_launch(directory, manifest, state, name, profile)
    if prompt:
        print(f"Handoff ready. Paste this prompt in Claude when you want to continue:\n{prompt}", flush=True)
    try:
        print(f"Starting Claude profile {name} ({profile['identity'][0]}).", flush=True)
        proof.invoke(profile["config"], args, cwd, capture=False,
                     extra_env={"SWITCH_PROOF_EVENT": str(event)},
                     pass_fds=(lock_fd,))
        updated = save_checkpoint(directory, cwd, manifest, state, profile, event)
    except ERRORS:
        # A failed launch or checkpoint leaves the confirmed pointer unchanged.
        # If this write also fails, startup handles the pending record.
        proof.save_state(manifest, state)
        raise
    finally:
        remove_launch_event(event)
    print(f"Saved checkpoint {len(updated['turns'])} for {name}; verified all earlier hashes.", flush=True)
    return updated


def load_conversation(directory, cwd):
    manifest = directory / "state.json"
    state = json.loads(manifest.read_text()) if manifest.exists() else {
        "cwd": str(cwd), "identities": {}, "turns": [],
    }
    if state["cwd"] != str(cwd):
        raise RuntimeError("This conversation belongs to a different working directory.")
    proof.verify_transcripts(state["turns"])
    pending = state.pop("pending", None)
    if pending:
        event_name = pending["event"]
        if re.fullmatch(r"launch-[0-9a-f]{32}\.json", event_name):
            remove_launch_event(directory / event_name)
        proof.save_state(manifest, state)
        print("Recovered the last confirmed checkpoint after an interrupted launch.", flush=True)
    return manifest, state


def run_terminal(directory, cwd, profiles, lock_fd):
    manifest, state = load_conversation(directory, cwd)
    print(f"Managed conversation: {directory.name}. Use /exit in Claude to switch.", flush=True)
    display_names = {profile["config"]: name for name, profile in profiles.items()}
    while True:
        proof.verify_transcripts(state["turns"])
        previous = state["turns"]
        last = previous[-1]["profile"] if previous else None
        prefix = f"Last checkpoint: {display_names.get(last, last)}. " if last else ""
        try:
            name = input(f"{prefix}Enter {', '.join(profiles)}, or quit: ").strip().lower()
        except EOFError:
            return
        if name in ("q", "quit"):
            return
        if name not in profiles:
            print("Unknown profile.", flush=True)
            continue
        try:
            state = launch(directory, cwd, manifest, state, name, profiles[name], lock_fd)
        except ERRORS as error:
            proof.verify_transcripts(state["turns"])
            print(f"Switch paused. Last checkpoint retained. {error}", file=sys.stderr, flush=True)


def name_argument(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", value):
        raise argparse.ArgumentTypeError("Use 1–40 letters, digits, underscores or hyphens.")
    return value


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("--conversation", type=name_argument, help="Stable name for this Zed thread.")
    commands.add_argument("--add-profile", type=name_argument, metavar="NAME")
    commands.add_argument("--list-profiles", action="store_true")
    parser.add_argument("--socket", type=Path, help="Connect to a managed host Unix socket.")
    parser.add_argument("--existing", choices=("A", "B"), help="Name an existing proof profile without logging in.")
    args = parser.parse_args()
    if args.existing and not args.add_profile:
        parser.error("--existing requires --add-profile.")
    if args.socket and not args.conversation:
        parser.error("--socket requires --conversation.")
    cwd = Path.cwd().resolve()
    if args.add_profile:
        add_profile(args.add_profile.lower(), args.existing, cwd)
        return
    profiles = load_profiles()
    if args.list_profiles:
        for name, profile in profiles.items():
            print(f"{name}\t{profile['identity'][0]}")
        return
    if not profiles:
        parser.error("Register at least one profile with --add-profile.")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("Run from an interactive terminal.")
    directory = proof.ROOT / "interactive" / args.conversation
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive_lock(directory / "lock") as lock_fd:
        if args.socket:
            from controller_protocol import connect
            from managed_controller import ManagedController

            token = os.environ.pop("CLAUDE_SWITCH_TOKEN", "")
            with connect(args.socket, args.conversation, token) as channel:
                ManagedController(directory, cwd, profiles, lock_fd, channel).run()
        else:
            run_terminal(directory, cwd, profiles, lock_fd)


if __name__ == "__main__":
    try:
        main()
    except CLI_ERRORS as error:
        sys.exit(f"Controller stopped: {error}")
