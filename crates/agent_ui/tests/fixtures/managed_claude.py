"""Run the real profile controller on a PTY with a fake Claude executable."""

import argparse
import json
import os
from pathlib import Path
import pty
import select
import sys

parser = argparse.ArgumentParser()
parser.add_argument("controller")
parser.add_argument("home", type=Path)
parser.add_argument("--conversation", required=True)
parser.add_argument("--socket", required=True)
args = parser.parse_args()
home = args.home
root = home / "Library/Application Support/Claude Profile Switch Proof"
root.mkdir(parents=True)
(root / "named-profiles.json").write_text(json.dumps({
    "apps": {"config": "A", "identity": ["a@example.test", "test-org"]},
    "tech": {"config": "B", "identity": ["b@example.test", "test-org"]},
}))
claude = home / "claude"
claude.write_text("#!" + sys.executable + "\n" + r'''
import json, os, sys, uuid
from pathlib import Path

assert "CLAUDE_SWITCH_TOKEN" not in os.environ
config = Path(os.environ["CLAUDE_CONFIG_DIR"])
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai",
                      "email": config.name.lower() + "@example.test", "orgId": "test-org"}))
    sys.exit(0)

assert os.isatty(0) and os.isatty(1)
with (Path.home() / "tty.log").open("a") as tty:
    tty.write(os.ttyname(0) + "\n")
history = ""
assert "--resume" not in sys.argv and "--fork-session" not in sys.argv
assert "--" not in sys.argv
paths = list(Path(os.environ["SWITCH_PROOF_EVENT"]).parent.glob("conversation-context-*.jsonl"))
if paths:
    path = max(paths, key=lambda file: file.stat().st_mtime_ns)
    history = "".join(json.loads(line)["content"] for line in path.read_text().splitlines())
with (Path.home() / "history.jsonl").open("a") as log:
    log.write(json.dumps(history) + "\n")
session = str(uuid.uuid4())
transcript = config / "projects" / (session + ".jsonl")
transcript.parent.mkdir(parents=True, exist_ok=True)
transcript.write_text(json.dumps({"type": "user", "uuid": session,
                                  "message": {"content": config.name}}) + "\n")
Path(os.environ["SWITCH_PROOF_EVENT"]).write_text(json.dumps({
    "session_id": session, "transcript_path": str(transcript)
}) + "\n")
sys.exit(0 if sys.stdin.readline().strip() == "/exit" else 1)
''')
claude.chmod(0o700)
os.environ["HOME"] = str(home)
os.environ["PATH"] = str(home) + os.pathsep + os.environ.get("PATH", "")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
pid, terminal = pty.fork()
if pid == 0:
    os.execv(sys.executable, [sys.executable, args.controller,
                            "--conversation", args.conversation, "--socket", args.socket])
inputs = [terminal, sys.stdin.fileno()]
try:
    while terminal in inputs:
        ready = select.select(inputs, [], [], 20)[0]
        if not ready:
            break
        for fd in ready:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            if not data:
                inputs.remove(fd)
            elif fd != terminal:
                os.write(terminal, data)
finally:
    os.close(terminal)
    _, status = os.waitpid(pid, 0)
sys.exit(os.waitstatus_to_exitcode(status))
