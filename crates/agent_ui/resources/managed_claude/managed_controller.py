"""Supervise Claude inside the existing terminal while serving a local host."""

from dataclasses import dataclass
from pathlib import Path
import subprocess
import time
from typing import Optional

import controller
from controller_protocol import IDENTIFIER, ProtocolError
import proof


@dataclass
class ActiveChild:
    process: subprocess.Popen
    profile: str
    request_id: str
    event: Path
    handoff_prompt: Optional[str]
    ready: bool = False


class ManagedController:
    def __init__(self, directory, cwd, profiles, lock_fd, channel):
        self.directory = directory
        self.cwd = cwd
        self.profiles = profiles
        self.lock_fd = lock_fd
        self.channel = channel
        self.manifest, self.state = controller.load_conversation(directory, cwd)
        self.connected = True
        self.child: Optional[ActiveChild] = None
        self.queued = None
        self.requests = {}
        self.last_error = None

    def disconnect(self):
        if self.connected:
            print("Profile selector disconnected. Exit Claude normally to save the checkpoint.", flush=True)
        self.connected = False
        self.queued = None

    def send(self, message):
        if self.connected:
            try:
                self.channel.send(**message)
            except (OSError, ProtocolError):
                self.disconnect()

    def state_update(self):
        turns = self.state["turns"]
        last_config = turns[-1]["profile"] if turns else None
        last_profile = next((name for name, profile in self.profiles.items()
                             if profile["config"] == last_config), None)
        self.send({
            "type": "state",
            "profiles": [{"id": name, "label": name} for name in self.profiles],
            "active_profile": self.child.profile if self.child and self.child.ready else None,
            "last_checkpoint_profile": last_profile,
            "pending_request_id": self.queued[0] if self.queued else None,
            "checkpoint": len(turns),
            "error": self.last_error,
            "handoff_prompt": self.child.handoff_prompt if self.child and self.child.ready else None,
        })

    def report(self, request_id, status, **details):
        message = {"type": "switch_status", "request_id": request_id, "state": status, **details}
        self.requests[request_id] = message
        self.send(message)

    def check_destination(self, name):
        try:
            controller.verify_destination(self.profiles[name], self.state, self.cwd)
        except controller.DestinationError as error:
            return error.code
        except controller.ERRORS:
            return "sign_in_required"
        if self.child and self.child.profile != name:
            source_org = self.profiles[self.child.profile]["identity"][1]
            if not source_org or source_org != self.profiles[name]["identity"][1]:
                return "transfer_denied"
        return None

    def handle(self, message):
        request_id = message.get("request_id")
        if not isinstance(request_id, str) or not IDENTIFIER.fullmatch(request_id):
            self.send({"type": "error", "code": "invalid_request_id"})
            return
        kind = message.get("type")
        if kind == "cancel_switch":
            if self.queued and self.queued[0] == request_id:
                self.queued = None
                self.report(request_id, "cancelled")
                self.state_update()
            else:
                self.send({"type": "error", "request_id": request_id, "code": "cannot_cancel"})
            return
        if kind != "switch_profile":
            self.send({"type": "error", "request_id": request_id, "code": "unknown_request"})
            return
        if request_id in self.requests:
            self.send(self.requests[request_id])
            return
        if len(self.requests) >= 1024:
            self.send({"type": "error", "request_id": request_id, "code": "request_limit"})
            return
        name = message.get("profile_id")
        if not isinstance(name, str) or name not in self.profiles:
            self.report(request_id, "failed", code="unknown_profile")
            return
        if self.queued or (self.child and not self.child.ready):
            self.report(request_id, "failed", code="switch_in_progress")
            return
        self.report(request_id, "validating")
        if not self.child and self.connected:
            self.start(request_id, name)
            return
        error = self.check_destination(name)
        if error:
            self.report(request_id, "failed", code=error)
        elif self.child and self.child.profile == name:
            self.report(request_id, "ready", active_profile=name)
        elif self.child and self.connected:
            self.queued = request_id, name
            self.report(request_id, "waiting_for_exit", active_profile=self.child.profile)
            self.state_update()

    def start(self, request_id, name):
        error = self.check_destination(name)
        if error:
            self.report(request_id, "failed", code=error)
            return
        self.last_error = None
        self.report(request_id, "starting", target_profile=name, checkpoint=len(self.state["turns"]))
        if not self.connected:
            return
        event = None
        try:
            proof.verify_transcripts(self.state["turns"])
            event, args, prompt = controller.prepare_launch(self.directory, self.manifest, self.state, name, self.profiles[name])
            command, env = proof.launch_parameters(
                self.profiles[name]["config"], args, {"SWITCH_PROOF_EVENT": str(event)}
            )
            process = subprocess.Popen(
                command, cwd=self.cwd, env=env, pass_fds=(self.lock_fd,)
            )
        except controller.ERRORS:
            if event is not None:
                controller.remove_launch_event(event)
            self.restore_manifest()
            self.report(request_id, "failed", code="launch_failed")
            return
        self.child = ActiveChild(process, name, request_id, event, prompt)

    def poll_child(self):
        child = self.child
        returncode = child.process.poll()
        if returncode is not None:
            self.finish(child, returncode)
        elif not child.ready and child.event.exists():
            try:
                controller.session_transcript(
                    self.profiles[child.profile]["config"], child.event, self.state["turns"]
                )
            except controller.ERRORS:
                return  # The hook can still be writing. Validate again after exit.
            child.ready = True
            self.report(child.request_id, "ready", active_profile=child.profile,
                        checkpoint=len(self.state["turns"]))
            self.state_update()

    def restore_manifest(self):
        try:
            proof.save_state(self.manifest, self.state)
        except OSError:
            print("Could not clear the pending record. Reopening will retry recovery.", flush=True)

    def finish(self, child, returncode):
        self.child = None
        queued, self.queued = self.queued, None
        failure = None
        try:
            if returncode:
                failure = "source_exit_failed" if child.ready else "startup_unconfirmed"
            else:
                if queued:
                    self.report(queued[0], "saving", checkpoint=len(self.state["turns"]))
                self.state = controller.save_checkpoint(
                    self.directory, self.cwd, self.manifest, self.state,
                    self.profiles[child.profile], child.event,
                )
        except controller.ERRORS:
            failure = "checkpoint_failed" if child.ready else "startup_unconfirmed"
        finally:
            controller.remove_launch_event(child.event)
        if failure:
            self.last_error = failure
            self.restore_manifest()
            if queued:
                self.report(queued[0], "failed", code=failure)
            elif not child.ready:
                self.report(child.request_id, "failed", code=failure)
            print("Claude session could not be saved. Last confirmed checkpoint retained.", flush=True)
        elif not child.ready:
            self.report(child.request_id, "failed", code="exited_before_ready")
        self.state_update()
        if queued and not failure and self.connected:
            self.start(*queued)

    def run(self):
        self.state_update()
        while self.connected or self.child:
            if self.child:
                self.poll_child()
            if not self.connected:
                if self.child:
                    time.sleep(0.1)
                continue
            try:
                message = self.channel.receive()
            except (EOFError, OSError, ProtocolError):
                self.disconnect()
                continue
            if message is not None:
                self.handle(message)
