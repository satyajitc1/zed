use anyhow::{Context as _, Result, ensure};
use serde::{Deserialize, Serialize};
use std::path::PathBuf;

const VERSION: u32 = 1;
const MAX_FRAME: usize = 16 * 1024;

#[cfg(target_os = "macos")]
pub(crate) fn bundled_controller(config_dir: &std::path::Path) -> Result<PathBuf> {
    use std::fs;

    // Running Claude hooks can still need the files from a previous Zed build.
    let directory = config_dir.join("managed-claude-75725b086794");
    let controller = directory.join("controller.py");
    if !controller.is_file() {
        fs::create_dir_all(config_dir)?;
        let staging = tempfile::tempdir_in(config_dir)?;
        macro_rules! install {
            ($($name:literal),+ $(,)?) => {
                $(fs::write(
                    staging.path().join($name),
                    include_bytes!(concat!("../resources/managed_claude/", $name)),
                )?;)+
            };
        }
        install!(
            "controller.py",
            "controller_protocol.py",
            "handoff.py",
            "managed_controller.py",
            "proof.py",
        );
        if let Err(error) = fs::rename(staging.path(), &directory)
            && !controller.is_file()
        {
            return Err(error).context("Installing the bundled Claude controller");
        }
    }
    Ok(controller)
}

#[cfg(target_os = "macos")]
#[test]
fn bundled_controller_installs_without_a_checkout() -> Result<()> {
    let config = tempfile::tempdir()?;
    let controller = bundled_controller(config.path())?;
    let directory = controller.parent().context("controller directory")?;
    for name in [
        "controller.py",
        "controller_protocol.py",
        "handoff.py",
        "managed_controller.py",
        "proof.py",
    ] {
        ensure!(
            directory.join(name).metadata()?.len() > 0,
            "{name} is empty"
        );
    }
    assert_eq!(controller, bundled_controller(config.path())?);
    Ok(())
}

#[derive(Clone, Debug, Deserialize)]
pub(crate) struct Profile {
    pub id: String,
    pub label: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub(crate) struct State {
    pub profiles: Vec<Profile>,
    pub active_profile: Option<String>,
    pub last_checkpoint_profile: Option<String>,
    pub pending_request_id: Option<String>,
    pub checkpoint: usize,
    pub error: Option<String>,
    pub handoff_prompt: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Message {
    Hello {
        version: u32,
        conversation_id: String,
        token: String,
    },
    State(State),
    SwitchStatus {
        request_id: String,
        state: String,
        code: Option<String>,
    },
    Error {
        request_id: Option<String>,
        code: String,
    },
}

#[derive(Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Request {
    SwitchProfile {
        request_id: String,
        profile_id: String,
    },
    CancelSwitch {
        request_id: String,
    },
}

pub(crate) enum Event {
    State(State),
    Status {
        request_id: String,
        state: String,
        code: Option<String>,
    },
    Disconnected,
}

pub(crate) struct Session {
    pub state: State,
    pub status: String,
    pub pending: Option<String>,
    pub can_cancel: bool,
    pub connected: bool,
    requests: async_channel::Sender<Request>,
}

impl Session {
    pub fn switch(&mut self, profile_id: String) {
        if self.connected && self.pending.is_none() {
            let request_id = uuid::Uuid::new_v4().simple().to_string();
            if self
                .requests
                .try_send(Request::SwitchProfile {
                    request_id: request_id.clone(),
                    profile_id,
                })
                .is_ok()
            {
                self.pending = Some(request_id);
                self.status = "Checking profile…".into();
            }
        }
    }

    pub fn cancel(&mut self) {
        if self.can_cancel
            && let Some(request_id) = self.pending.clone()
        {
            if self
                .requests
                .try_send(Request::CancelSwitch { request_id })
                .is_ok()
            {
                self.can_cancel = false;
            }
        }
    }

    pub fn apply(&mut self, event: Event) {
        match event {
            Event::State(state) => {
                self.connected = true;
                if self.pending.is_none() {
                    self.pending = state.pending_request_id.clone();
                    self.can_cancel = self.pending.is_some();
                    self.status = match &state.error {
                        Some(code) => error_label(code).into(),
                        None if self.can_cancel => "Waiting for Claude to exit".into(),
                        None => String::new(),
                    };
                }
                self.state = state;
            }
            Event::Status {
                request_id,
                state,
                code,
            } => {
                if self.pending.as_deref() != Some(&request_id) {
                    return;
                }
                self.status = match state.as_str() {
                    "validating" => "Checking profile…",
                    "waiting_for_exit" => "Type /exit in Claude to switch",
                    "saving" => "Saving conversation…",
                    "starting" => "Starting Claude…",
                    "ready" | "cancelled" => "",
                    "failed" => error_label(code.as_deref().unwrap_or("")),
                    _ => "Unknown switch status",
                }
                .into();
                self.can_cancel = state == "waiting_for_exit";
                if matches!(state.as_str(), "ready" | "cancelled" | "failed") {
                    self.pending = None;
                }
            }
            Event::Disconnected => {
                self.connected = false;
                self.pending = None;
                self.can_cancel = false;
                self.status = "Controller disconnected".into();
            }
        }
    }
}

fn error_label(code: &str) -> &'static str {
    match code {
        "identity_mismatch" => "Claude account differs from the saved profile",
        "sign_in_required" => "Sign in to the selected Claude profile",
        "transfer_denied" => "Conversation transfer is blocked between these profiles",
        "checkpoint_failed" | "source_exit_failed" => "Could not save Claude session",
        "cannot_cancel" => "The switch can no longer be cancelled",
        _ => "Switch failed. Last checkpoint retained",
    }
}

pub(crate) struct Launch {
    pub socket: PathBuf,
    pub token: String,
    pub session: Session,
    pub events: async_channel::Receiver<Event>,
}

impl Launch {
    pub fn new(conversation_id: String) -> Result<Self> {
        #[cfg(unix)]
        {
            use std::os::unix::{fs::PermissionsExt as _, net::UnixListener};

            let directory = tempfile::Builder::new().prefix("zc-").tempdir_in("/tmp")?;
            std::fs::set_permissions(directory.path(), std::fs::Permissions::from_mode(0o700))?;
            let socket = directory.path().join("s");
            let listener = UnixListener::bind(&socket)?;
            listener.set_nonblocking(true)?;
            let token = format!(
                "{}{}",
                uuid::Uuid::new_v4().simple(),
                uuid::Uuid::new_v4().simple()
            );
            let (requests, receiver) = async_channel::bounded(8);
            let (updates, events) = async_channel::bounded(64);
            let launch_token = token.clone();
            std::thread::Builder::new()
                .name("managed-claude-terminal".into())
                .spawn(move || {
                    let _directory = directory;
                    if let Err(error) = serve(
                        listener,
                        &conversation_id,
                        &launch_token,
                        &receiver,
                        &updates,
                    ) {
                        log::debug!("Managed Claude connection ended: {error}");
                    }
                    // Closing the channel also wakes GPUI if its buffer is full.
                })?;
            return Ok(Self {
                socket,
                token,
                events,
                session: Session {
                    state: State::default(),
                    status: "Connecting to controller…".into(),
                    pending: None,
                    can_cancel: false,
                    connected: false,
                    requests,
                },
            });
        }
        #[cfg(not(unix))]
        {
            let _ = conversation_id;
            anyhow::bail!("Managed Claude Terminal Threads require macOS.")
        }
    }
}

#[cfg(unix)]
fn serve(
    listener: std::os::unix::net::UnixListener,
    conversation_id: &str,
    token: &str,
    requests: &async_channel::Receiver<Request>,
    updates: &async_channel::Sender<Event>,
) -> Result<()> {
    use std::{
        io::{ErrorKind, Read as _},
        time::{Duration, Instant},
    };

    let deadline = Instant::now() + Duration::from_secs(8);
    let mut stream = loop {
        ensure!(
            !requests.is_closed() && Instant::now() < deadline,
            "Controller did not connect"
        );
        match listener.accept() {
            Ok((stream, _)) => break stream,
            Err(error) if error.kind() == ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(25))
            }
            Err(error) => return Err(error.into()),
        }
    };
    drop(listener);
    stream.set_read_timeout(Some(Duration::from_millis(75)))?;
    stream.set_write_timeout(Some(Duration::from_millis(400)))?;
    let mut buffer = Vec::new();
    let mut authenticated = false;
    while !requests.is_closed() {
        ensure!(
            authenticated || Instant::now() < deadline,
            "Controller handshake timed out"
        );
        if authenticated {
            while let Ok(request) = requests.try_recv() {
                write_frame(&mut stream, &request)?;
            }
        }
        let mut chunk = [0; 4096];
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(length) => buffer.extend_from_slice(&chunk[..length]),
            Err(error) if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {
                continue;
            }
            Err(error) => return Err(error.into()),
        }
        while let Some(end) = buffer.iter().position(|&byte| byte == b'\n') {
            ensure!(end <= MAX_FRAME, "Controller frame is too large");
            let message =
                serde_json::from_slice(&buffer[..end]).context("Invalid controller frame")?;
            buffer.drain(..=end);
            if !authenticated {
                let Message::Hello {
                    version,
                    conversation_id: claimed_id,
                    token: claimed_token,
                } = message
                else {
                    anyhow::bail!("Expected controller handshake");
                };
                ensure!(
                    version == VERSION && claimed_id == conversation_id && claimed_token == token,
                    "Controller handshake did not match"
                );
                write_frame(
                    &mut stream,
                    &serde_json::json!({
                        "type": "hello_ack", "version": VERSION, "conversation_id": conversation_id
                    }),
                )?;
                authenticated = true;
                continue;
            }
            let event = match message {
                Message::State(state) => Event::State(state),
                Message::SwitchStatus {
                    request_id,
                    state,
                    code,
                } => Event::Status {
                    request_id,
                    state,
                    code,
                },
                Message::Error {
                    request_id: Some(request_id),
                    code,
                } => Event::Status {
                    request_id,
                    state: "failed".into(),
                    code: Some(code),
                },
                Message::Error {
                    request_id: None, ..
                } => continue,
                Message::Hello { .. } => anyhow::bail!("Unexpected controller handshake"),
            };
            updates
                .try_send(event)
                .map_err(|_| anyhow::anyhow!("Controller event queue unavailable"))?;
        }
        ensure!(buffer.len() <= MAX_FRAME, "Controller frame is too large");
    }
    Ok(())
}

#[cfg(unix)]
fn write_frame(stream: &mut impl std::io::Write, value: &impl Serialize) -> Result<()> {
    let mut frame = serde_json::to_vec(value)?;
    ensure!(frame.len() <= MAX_FRAME, "Profile request is too large");
    frame.push(b'\n');
    stream.write_all(&frame)?;
    Ok(())
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::*;
    use std::{
        io::Write as _,
        path::Path,
        process::{Command, Stdio},
        time::{Duration, Instant},
    };

    fn wait(
        session: &mut Session,
        events: &async_channel::Receiver<Event>,
        done: impl Fn(&Session) -> bool,
    ) {
        let deadline = Instant::now() + Duration::from_secs(8);
        while !done(session) {
            match events.try_recv() {
                Ok(event) => session.apply(event),
                Err(async_channel::TryRecvError::Empty) => {
                    assert!(Instant::now() < deadline, "timed out: {}", session.status);
                    std::thread::sleep(Duration::from_millis(20));
                }
                Err(async_channel::TryRecvError::Closed) => {
                    panic!("controller disconnected: {}", session.status)
                }
            }
        }
    }

    #[test]
    #[ignore = "set ZED_CLAUDE_TEST_CONTROLLER to the phase 2 controller.py path"]
    fn managed_claude_eleven_launches_keep_pty_and_checkpoint() -> Result<()> {
        let controller = std::env::var("ZED_CLAUDE_TEST_CONTROLLER")?;
        let python = std::env::var("ZED_CLAUDE_TEST_PYTHON").unwrap_or_else(|_| "python3".into());
        let fixture = tempfile::tempdir()?;
        let conversation = uuid::Uuid::new_v4().to_string();
        let Launch {
            socket,
            token,
            mut session,
            events,
        } = Launch::new(conversation.clone())?;
        let mut child = Command::new(python)
            .args([
                "-B",
                "-c",
                include_str!("../tests/fixtures/managed_claude.py"),
                &controller,
            ])
            .arg(fixture.path())
            .arg("--conversation")
            .arg(&conversation)
            .arg("--socket")
            .arg(socket)
            .env("CLAUDE_SWITCH_TOKEN", token)
            .stdin(Stdio::piped())
            .spawn()?;
        let mut input = child.stdin.take().context("fixture input")?;
        wait(&mut session, &events, |session| {
            session.state.profiles.len() == 2
        });
        for index in 0..11 {
            let profile = if index % 2 == 0 { "apps" } else { "tech" };
            session.switch(profile.into());
            if index > 0 {
                wait(&mut session, &events, |session| session.can_cancel);
                assert_ne!(session.state.active_profile.as_deref(), Some(profile));
                input.write_all(b"/exit\n")?;
            }
            wait(&mut session, &events, |session| {
                session.state.active_profile.as_deref() == Some(profile)
            });
            assert_eq!(session.state.checkpoint, index);
        }
        input.write_all(b"/exit\n")?;
        wait(&mut session, &events, |session| {
            session.state.checkpoint == 11
        });
        let state_path = fixture
            .path()
            .join("Library/Application Support/Claude Profile Switch Proof")
            .join("interactive")
            .join(conversation)
            .join("state.json");
        let state: serde_json::Value = serde_json::from_slice(&std::fs::read(state_path)?)?;
        let turns = state["turns"].as_array().context("turns")?;
        for (index, turn) in turns.iter().enumerate() {
            let expected = &"ABABABABABA"[index..index + 1];
            for field in ["original", "snapshot"] {
                let path = Path::new(turn[field].as_str().context("transcript path")?);
                let record: serde_json::Value = serde_json::from_slice(&std::fs::read(path)?)?;
                assert_eq!(record["message"]["content"], expected);
                assert_eq!(
                    std::fs::read(path)?,
                    std::fs::read(turn["original"].as_str().context("original")?)?
                );
            }
        }
        let history = std::fs::read_to_string(fixture.path().join("history.jsonl"))?;
        let history = history
            .lines()
            .map(serde_json::from_str::<String>)
            .collect::<std::result::Result<Vec<_>, _>>()?;
        assert_eq!(
            history,
            (0..11)
                .map(|index| &"ABABABABABA"[..index])
                .collect::<Vec<_>>()
        );
        let tty_log = std::fs::read_to_string(fixture.path().join("tty.log"))?;
        let ttys = tty_log.lines().collect::<Vec<_>>();
        assert_eq!(ttys.len(), 11);
        assert!(ttys.windows(2).all(|pair| pair[0] == pair[1]));
        drop(session);
        drop(input);
        assert!(child.wait()?.success());
        Ok(())
    }
}
