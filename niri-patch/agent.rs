//! secondseat agent seat: window-targeted input, human arbitration, and direct capture.
//!
//! All input goes through a second `wl_seat` with its own pointer, keyboard, focus and grabs, so it
//! is directed to the requested window. Only explicit foreground Focus changes the user's focus.
//! Capture renders straight to a caller-provided shared-memory
//! file and never touches the selection.

use std::collections::HashMap;
use std::os::fd::AsRawFd as _;
use std::os::unix::net::UnixStream;
use std::rc::{Rc, Weak};
use std::time::{Duration, Instant};

use crate::niri::PopupGrabState;
use anyhow::{anyhow, ensure, Context as _};
use niri_ipc::{AgentCaptured, AgentEvent, AgentStatus};
use smithay::backend::allocator::Fourcc;
use smithay::backend::input::{Axis, AxisSource, ButtonState, KeyState};
use smithay::desktop::{
    PopupKeyboardGrab, PopupKind, PopupManager, PopupPointerGrab, PopupUngrabStrategy,
    WindowSurfaceType,
};
use smithay::input::keyboard::FilterResult;
use smithay::input::pointer::Focus;
use smithay::input::pointer::{AxisFrame, ButtonEvent, MotionEvent};
use smithay::input::Seat;
use smithay::reexports::calloop::timer::{TimeoutAction, Timer};
use smithay::reexports::calloop::LoopHandle;
use smithay::reexports::wayland_server::backend::ClientId;
use smithay::reexports::wayland_server::protocol::wl_surface::WlSurface;
use smithay::reexports::wayland_server::{Client, Resource as _};
use smithay::utils::Serial;
use smithay::utils::{Logical, Point, Scale, Transform, SERIAL_COUNTER};
use smithay::wayland::selection::data_device::set_data_device_focus;
use smithay::wayland::selection::primary_selection::set_primary_focus;

use crate::layout::{LayoutElement as _, LayoutElementRenderElement};
use crate::niri::State;
use crate::render_helpers::RenderTarget;
use crate::utils::get_monotonic_time;
use smithay::backend::renderer::damage::OutputDamageTracker;
use smithay::backend::renderer::element::surface::WaylandSurfaceTexture;
use smithay::backend::renderer::element::{Element, RenderElement, UnderlyingStorage};
use smithay::backend::renderer::gles::{ffi, GlesRenderer, GlesTexture};
use smithay::backend::renderer::{Bind, Color32F, ContextId, Offscreen, Renderer as _, Texture};
use smithay::utils::{Physical, Rectangle, Size};

/// How long a window keeps receiving frame callbacks after the agent last touched it.
const ACTIVE_FOR: Duration = Duration::from_millis(400);
/// Frame callback period for agent-active windows, which may be on a hidden workspace.
const TICK: Duration = Duration::from_millis(4);
const CLICK_HOLD: Duration = Duration::from_millis(8);
/// How long after agent input its target client may not set the user's clipboard.
const SELECTION_FENCE: Duration = Duration::from_secs(2);
/// Destination files with a retained frame.
const MAX_CAPTURES: usize = 8;

struct Revision {
    serial: u64,
    guards: Vec<Weak<UnixStream>>,
}

impl Drop for Revision {
    fn drop(&mut self) {
        for watcher in self.guards.drain(..).filter_map(|s| s.upgrade()) {
            let _ = watcher.shutdown(std::net::Shutdown::Both);
        }
    }
}

// A shortcut can finish without damaging the surface. Keep checking for
// live damage but spend at most one redraw budget per input on idle reads.
const INPUT_REDRAW_MS: u64 = 24;

struct PendingInput {
    click: bool,
    first_capture: Option<Instant>,
}

/// What to do once a surface, or any surface, commits.
struct CommitWaiter {
    token: u64,
    surface: Option<WlSurface>,
    run: Box<dyn FnOnce(&mut State)>,
}

#[derive(PartialEq)]
enum InputAck {
    Selection(ClientId),
    PopupClosed(WlSurface),
}

struct InputWaiter {
    token: u64,
    ack: InputAck,
    finish: Box<dyn FnOnce()>,
}

/// The broker tag identifies a grant only within its live connection.
/// Resolve the source app from the actual toplevel, never from a caller hint.
#[derive(Clone)]
struct SelectionScope {
    broker: Weak<UnixStream>,
    owner: u64,
    expires_ms: u64,
    client: ClientId,
    app: Option<String>,
    apps: Option<Vec<String>>,
}

fn before_expiry(expires_ms: u64) -> bool {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .is_ok_and(|t| t.as_millis() < expires_ms.into())
}

impl SelectionScope {
    fn live(&self) -> bool {
        // The socket closes at revocation. Check HUP even before the
        // compositor event loop has processed the disconnect callback.
        State::agent_connected(&self.broker) && before_expiry(self.expires_ms)
    }

    fn owns(&self, broker: &Weak<UnixStream>, owner: Option<u64>) -> bool {
        self.broker.ptr_eq(broker) && owner.is_none_or(|o| self.owner == o)
    }
}

pub struct AgentState {
    pub seat: Seat<State>,
    // Keep a serial only for observed toplevels. Any surface of the same
    // client may affect its tree (popups, embedded controls, other windows).
    revision: u64,
    observed: HashMap<WlSurface, Revision>,
    last_input: Option<WlSurface>,
    /// Each concurrently driven workspace needs callbacks until its own deadline.
    active: HashMap<u64, Instant>,
    popup: Option<PopupGrabState>,
    symbols: String,
    /// Retained frames by destination file, so that a capture only transfers what changed.
    captures: HashMap<String, CaptureSlot>,
    differ: Option<Differ>,
    ticking: bool,
    /// Window that got agent input and did not commit since.
    input_pending: HashMap<WlSurface, PendingInput>,
    /// Just painted in response to input. Coalesce the next callback with the next
    /// input batch if it follows immediately, or release it on the regular tick.
    painted: HashMap<WlSurface, Instant>,
    commit_waiters: Vec<CommitWaiter>,
    next_waiter: u64,
    input_waiters: Vec<InputWaiter>,
    /// Last physical keyboard event and the window that had keyboard focus at that time.
    physical: Option<(Instant, Option<u64>)>,
    // Changing primary focus must not clear the human's protection on the prior editor.
    typing: HashMap<u64, Instant>,
    /// The last click or shortcut of the human, and the client it went to.
    hand: Option<(Instant, ClientId)>,
    /// Clients that recently got agent input.
    fenced: HashMap<ClientId, Instant>,
    // Smithay keeps the wl_seat in private device data. Remember its identity
    // at bind time so a default-seat copy can use the agent device instead.
    devices: HashMap<smithay::reexports::wayland_server::backend::ObjectId, bool>,
    recipient: Option<SelectionScope>,
    origin: Option<SelectionScope>,
    ticket: std::sync::Arc<[u8]>,
    copied: Option<smithay::reexports::wayland_server::protocol::wl_data_source::WlDataSource>,
    launches: HashMap<i32, Launch>,
    coverage: Vec<Coverage>,
    controls: HashMap<u64, Weak<UnixStream>>,
    gestures: HashMap<u64, (Weak<UnixStream>, Vec<u64>)>,
    awake: std::collections::HashSet<u64>,
    background_clock: bool,
    direct: Option<DirectPointer>,
    keys: Option<KeptKeys>,
    keys_timer: bool,
    held_buttons: Vec<u32>,
    drag_owner: Weak<UnixStream>,
    pub(crate) dnd: bool,
    pub(crate) drop_accepted: bool,
    pub(crate) overlay_queued: bool,
    pub(crate) overlay_timer: Option<smithay::reexports::calloop::RegistrationToken>,
    unlock_watchers: Vec<Weak<UnixStream>>,
    human_watchers: Vec<Weak<UnixStream>>,
    pub(crate) consent_button: Option<u32>,
    pub(crate) allow_motion: Option<(u64, Instant)>,
    last_activity: Option<(u64, bool, Instant)>,
}

impl AgentState {
    pub fn new(seat: Seat<State>) -> Self {
        Self {
            seat,
            revision: 0,
            observed: HashMap::new(),
            last_input: None,
            active: HashMap::new(),
            popup: None,
            symbols: String::new(),
            captures: HashMap::new(),
            differ: None,
            ticking: false,
            input_pending: HashMap::new(),
            painted: HashMap::new(),
            commit_waiters: Vec::new(),
            next_waiter: 0,
            input_waiters: Vec::new(),
            physical: None,
            typing: HashMap::new(),
            hand: None,
            fenced: HashMap::new(),
            devices: HashMap::new(),
            recipient: None,
            origin: None,
            ticket: Default::default(),
            copied: None,
            launches: HashMap::new(),
            coverage: Vec::new(),
            controls: HashMap::new(),
            gestures: HashMap::new(),
            awake: Default::default(),
            background_clock: false,
            direct: None,
            keys: None,
            keys_timer: false,
            held_buttons: Vec::new(),
            drag_owner: Weak::new(),
            dnd: false,
            drop_accepted: false,
            overlay_timer: None,
            overlay_queued: false,
            unlock_watchers: Vec::new(),
            human_watchers: Vec::new(),
            consent_button: None,
            allow_motion: None,
            last_activity: None,
        }
    }

    pub fn invalidate_layout(&mut self) {
        self.observed.clear();
    }

    pub fn invalidate_client(&mut self, root: &WlSurface) {
        if self.observed.is_empty() {
            return;
        }
        let id = root.id();
        self.observed
            .retain(|s, _| s.is_alive() && !s.id().same_client_as(&id));
    }

    /// Shutdown is synchronous. When lock() returns even a sleeping broker sees
    /// EOF on its watch socket, without having to process any queued events.
    fn locking(&mut self) {
        self.invalidate_layout();
        self.human_watchers.clear();
        self.gestures.clear();
        self.allow_motion = None;
        self.last_activity = None;
        for watcher in self.unlock_watchers.drain(..).filter_map(|s| s.upgrade()) {
            let _ = watcher.shutdown(std::net::Shutdown::Both);
        }
    }

    /// Whether a selection request from this client is a reaction to agent input.
    ///
    /// Toolkits put copied text on their default seat's clipboard, even when the keys came from
    /// the agent seat. When the user happens to have the same window focused, that would replace
    /// the user's clipboard. Physical input lifts the fence at once.
    pub fn is_selection_fenced(&self, client: &Client) -> bool {
        self.fenced
            .get(&client.id())
            .is_some_and(|at| at.elapsed() < SELECTION_FENCE)
    }

    /// Called on every commit with the root surface.
    pub fn on_commit(&mut self, root: &WlSurface, event_loop: &LoopHandle<'static, State>) {
        self.invalidate_client(root);
        if self.input_pending.remove(root).is_some_and(|p| p.click) {
            self.painted.retain(|_, t| t.elapsed() < CLICK_HOLD);
            self.painted.insert(root.clone(), Instant::now());
        }
        // Idle callbacks run once this commit is applied, but still ahead of the redraw it causes.
        for waiter in self
            .commit_waiters
            .extract_if(.., |w| w.surface.as_ref().is_none_or(|s| s == root))
        {
            event_loop.insert_idle(waiter.run);
        }
    }

    pub fn coalescing(&self, root: &WlSurface) -> bool {
        self.painted
            .get(root)
            .is_some_and(|t| t.elapsed() < CLICK_HOLD)
    }
}

/// The last frame written to one destination file.
struct CaptureSlot {
    window: Option<u64>,
    size: Size<i32, Physical>,
    scale: Scale<f64>,
    // Absent when reading a single window surface directly.
    texture: Option<GlesTexture>,
    valid: bool,
    pulse: Instant,
    tracker: OutputDamageTracker,
    history: Option<Rc<u32>>,
    // Frames left to read directly after a comparison error.
    skip: u32,
    pixels: SealedMap,
}

/// A writable mapping of a file that is sealed against shrinking, so that access cannot fault.
struct SealedMap {
    ptr: *mut libc::c_void,
    len: usize,
    file: (u64, u64),
}

/// Device and inode, to tell whether a path still names the file that was mapped.
fn file_id(meta: &std::fs::Metadata) -> (u64, u64) {
    use std::os::unix::fs::MetadataExt as _;
    (meta.dev(), meta.ino())
}

impl SealedMap {
    fn new(path: &str) -> anyhow::Result<Self> {
        let file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(path)?;
        let meta = file.metadata()?;
        let len = meta.len() as usize;
        // SAFETY: plain syscalls on an open file; the mapping is unmapped exactly once, on drop.
        unsafe {
            let seals = libc::fcntl(file.as_raw_fd(), libc::F_GET_SEALS);
            ensure!(
                seals != -1 && seals & libc::F_SEAL_SHRINK != 0,
                "capture file must be a memfd sealed against shrinking"
            );
            let ptr = libc::mmap(
                std::ptr::null_mut(),
                len,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                file.as_raw_fd(),
                0,
            );
            ensure!(
                ptr != libc::MAP_FAILED,
                "mmap: {}",
                std::io::Error::last_os_error()
            );
            Ok(Self {
                ptr,
                len,
                file: file_id(&meta),
            })
        }
    }
}

impl Drop for SealedMap {
    fn drop(&mut self) {
        // SAFETY: mapped in new() and not exposed beyond the lifetime of self.
        unsafe { libc::munmap(self.ptr, self.len) };
    }
}

use smithay::input::keyboard::{KeyboardHandle, KeymapFile};
use smithay::reexports::wayland_server::protocol::{
    wl_keyboard::WlKeyboard,
    wl_pointer::{self, WlPointer},
};

// These are protocol leases, not Smithay seat0 grabs. Keyboard events form
// whole chords within one dispatch. Restore the original keymap even when
// validation of a subsequent event fails.
//
// A lease outlives its dispatch while the human is in another client. To an
// application every leave is a loss of focus, which closes command palettes,
// lists and suggestions before the next key can reach them.
struct DirectKeys {
    devices: Vec<WlKeyboard>,
    surface: WlSurface,
    restore: KeymapFile,
    // A single wl_keyboard can serve several toplevels. Restore this
    // client's receiver before dispatching any further physical events.
    resume: Option<(WlSurface, KeyboardHandle<State>)>,
}

fn keymap(state: &mut State, handle: &KeyboardHandle<State>) -> KeymapFile {
    handle.with_xkb_state(state, |ctx| {
        let xkb = ctx.xkb().lock().unwrap();
        // SAFETY: KeymapFile serializes the map inside this lock and retains no XKB references.
        KeymapFile::new(unsafe { xkb.keymap() })
    })
}

impl DirectKeys {
    fn enter(
        state: &mut State,
        devices: Vec<WlKeyboard>,
        surface: WlSurface,
    ) -> Result<Self, String> {
        let agent = state.niri.agent.seat.get_keyboard().unwrap();
        let physical = state.niri.seat.get_keyboard().unwrap();
        let restore = keymap(state, &physical);
        let map = keymap(state, &agent);
        let mut lease = Self {
            devices: Vec::new(),
            surface: surface.clone(),
            restore,
            resume: physical
                .current_focus()
                .filter(|s| s.id().same_client_as(&surface.id()))
                .map(|s| (s, physical)),
        };
        let serial = SERIAL_COUNTER.next_serial();
        for device in devices {
            map.send(&device).map_err(|_| "bad_keymap")?;
            if let Some((previous, _)) = &lease.resume {
                device.leave(serial.into(), previous);
            }
            device.enter(serial.into(), &lease.surface, Vec::new());
            lease.devices.push(device);
        }
        lease.modifiers(&agent, serial);
        Ok(lease)
    }

    fn modifiers(&self, handle: &KeyboardHandle<State>, serial: Serial) {
        let m = handle.modifier_state().serialized;
        for device in &self.devices {
            device.modifiers(
                serial.into(),
                m.depressed,
                m.latched,
                m.locked,
                m.layout_effective,
            );
        }
    }
}

impl Drop for DirectKeys {
    fn drop(&mut self) {
        let serial = SERIAL_COUNTER.next_serial();
        for device in &self.devices {
            if self.surface.is_alive() {
                device.leave(serial.into(), &self.surface);
            }
            let _ = self.restore.send(device);
            if let Some((previous, _)) = &self.resume {
                // Do not replay keys (including compositor shortcuts) to the client.
                device.enter(serial.into(), previous, Vec::new());
            }
        }
        if let Some((_, physical)) = &self.resume {
            self.modifiers(physical, serial);
        }
    }
}

/// The keyboard of a client without support for the agent seat, between two batches of keys.
struct KeptKeys {
    lease: DirectKeys,
    used: Instant,
    owner: Weak<UnixStream>,
    grant: Option<u64>,
    expires_ms: Option<u64>,
}

struct DirectPointer {
    devices: Vec<WlPointer>,
    surface: WlSurface,
    origin: Point<f64, Logical>,
    owner: Weak<UnixStream>,
    expires_ms: Option<u64>,
}

fn frame(device: &WlPointer) {
    if device.version() >= 5 {
        device.frame();
    }
}

impl DirectPointer {
    fn button(&self, serial: Serial, time: u32, button: u32, state: ButtonState) {
        for p in &self.devices {
            p.button(serial.into(), time, button, state.into());
            frame(p);
        }
    }

    fn axis(&self, time: u32, dx: f64, dy: f64) {
        for p in &self.devices {
            if p.version() >= 5 {
                p.axis_source(wl_pointer::AxisSource::Wheel);
            }
            for (axis, v) in [
                (wl_pointer::Axis::HorizontalScroll, dx),
                (wl_pointer::Axis::VerticalScroll, dy),
            ] {
                if v == 0. {
                    continue;
                }
                let steps = (v * 120.).round() as i32;
                if p.version() >= 8 && steps != 0 {
                    p.axis_value120(axis, steps);
                } else if (5..8).contains(&p.version()) && v.trunc() != 0. {
                    p.axis_discrete(axis, v as i32);
                }
                p.axis(time, axis, v * 15.);
            }
            frame(p);
        }
    }
}

impl AgentState {
    fn release_pointer(&mut self) {
        if let Some(lease) = self.direct.take() {
            let time = get_monotonic_time().as_millis() as u32;
            for button in self.held_buttons.drain(..) {
                lease.button(
                    SERIAL_COUNTER.next_serial(),
                    time,
                    button,
                    ButtonState::Released,
                );
            }
            self.drag_owner = Weak::new();
            if lease.surface.is_alive() {
                let serial = SERIAL_COUNTER.next_serial();
                for p in lease.devices {
                    p.leave(serial.into(), &lease.surface);
                    frame(&p);
                }
            }
        }
    }

    // Before Smithay delivers a real enter on the same connection, end
    // synthetic hover / implicit drag, including on workspace changes.
    pub(crate) fn before_pointer_focus(&mut self, next: Option<&WlSurface>) {
        if self
            .direct
            .as_ref()
            .is_some_and(|p| next.is_some_and(|s| s.id().same_client_as(&p.surface.id())))
        {
            self.release_pointer();
        }
    }

    fn direct_motion(
        &mut self,
        devices: &[WlPointer],
        owner: &Weak<UnixStream>,
        focus: Option<(WlSurface, Point<f64, Logical>)>,
        location: Point<f64, Logical>,
        serial: Serial,
        time: u32,
    ) -> Result<(), String> {
        if self.held_buttons.is_empty() {
            let (surface, origin) = focus.ok_or("outside_window")?;
            if self.direct.as_ref().is_none_or(|d| {
                d.surface != surface || d.devices != devices || !d.owner.ptr_eq(owner)
            }) {
                self.release_pointer();
                let local = location - origin;
                for p in devices {
                    p.enter(serial.into(), &surface, local.x, local.y);
                }
                self.direct = Some(DirectPointer {
                    devices: devices.to_vec(),
                    surface,
                    origin,
                    owner: owner.clone(),
                    expires_ms: self.recipient.as_ref().map(|r| r.expires_ms),
                });
            } else if let Some(d) = &mut self.direct {
                d.origin = origin;
            }
        }
        let d = self.direct.as_ref().ok_or("drag_not_started")?;
        let local = location - d.origin;
        for p in &d.devices {
            p.motion(time, local.x, local.y);
            frame(p);
        }
        Ok(())
    }
}

// The broker holds the new session leader behind a pipe until registration
// returns. A Wayland peer's kernel credentials, not its app ID or title,
// identify this launch. A fork/exec launcher can exit before its child maps.
struct Launch {
    workspace: String,
    foreground: bool,
    apps: Option<Vec<String>>,
    // A program that is running already opens the window itself, in a session of its own.
    // Without these it would come up in front, under what the human is typing.
    hints: Vec<String>,
    /// The processes that had windows when this began, and the window that one of them opened for it.
    running: Vec<i32>,
    claimed: Option<WlSurface>,
    broker: Weak<UnixStream>,
    // Keep the placement rule after the wait ends so a late window
    // cannot fall through to ordinary human workspace placement.
    expires: Instant,
    activation_deadline_ms: u64,
    mapped: Option<Result<u64, String>>,
    mapped_at: Option<Instant>,
}

struct Coverage {
    owner: u64,
    controls: u64,
    stopped: bool,
    // Last targeted windows and whether the human paused them.
    targets: HashMap<u64, bool>,
    broker: Weak<UnixStream>,
    apps: Option<Vec<String>>,
    expires_ms: u64,
}

impl AgentState {
    pub(crate) fn watch_controls(&mut self, key: u64, stream: Weak<UnixStream>) {
        self.controls.retain(|_, c| c.strong_count() > 0);
        self.controls.insert(key, stream);
    }

    pub(crate) fn guard_action(&self, id: u64, gesture: Option<u64>) -> Result<(), String> {
        if let Some(token) = gesture {
            if !self
                .gestures
                .get(&token)
                .is_some_and(|(stream, ids)| ids.contains(&id) && State::agent_connected(stream))
            {
                return Err("human_takeover".into());
            }
        }
        Ok(())
    }

    pub(crate) fn target_grant(&mut self, owner: u64, id: u64, input: bool) -> Result<(), String> {
        let c = self
            .coverage
            .iter_mut()
            .find(|c| c.owner == owner)
            .ok_or("revoked")?;
        if c.stopped || !State::agent_connected(&c.broker) {
            return Err("revoked".into());
        }
        if !before_expiry(c.expires_ms) {
            return Err("expired".into());
        }
        if *c.targets.entry(id).or_default() && input {
            return Err("user_paused".into());
        }
        Ok(())
    }

    pub(crate) fn pause_target(&mut self, owner: u64, id: u64, paused: bool) -> Option<Duration> {
        let c = self
            .coverage
            .iter_mut()
            .find(|c| c.owner == owner && !c.stopped)?;
        c.targets.insert(id, paused);
        let deadline = std::time::UNIX_EPOCH.checked_add(Duration::from_millis(c.expires_ms))?;
        deadline.duration_since(std::time::SystemTime::now()).ok()
    }

    // Close the input gate before notifying the broker. Nothing queued on
    // either IPC channel can republish a layer or deliver a final click.
    pub(crate) fn stop_grant(&mut self, owner: u64) {
        use std::io::Write;
        if let Some(c) = self
            .coverage
            .iter_mut()
            .find(|c| c.owner == owner && !c.stopped)
        {
            c.stopped = true;
            if let Some(s) = self.controls.get(&c.controls).and_then(Weak::upgrade) {
                let message = format!("{owner}\n");
                if !matches!((&*s).write(message.as_bytes()), Ok(n) if n == message.len()) {
                    let _ = s.shutdown(std::net::Shutdown::Both);
                }
            }
        }
    }

    pub(crate) fn cover(
        &mut self,
        broker: Weak<UnixStream>,
        apps: Option<Vec<String>>,
        expires_ms: u64,
        owner: u64,
        controls: u64,
    ) -> Result<(), String> {
        if !self.controls.contains_key(&controls) {
            return Err("controls_unavailable".into());
        }
        self.coverage.retain(|c| !c.broker.ptr_eq(&broker));
        self.coverage.push(Coverage {
            broker,
            apps,
            expires_ms,
            owner,
            controls,
            stopped: false,
            targets: HashMap::new(),
        });
        Ok(())
    }

    fn launch_for(&self, surface: &WlSurface) -> Option<i32> {
        if self.launches.is_empty() {
            return None;
        }
        let pid = crate::utils::get_credentials_for_surface(surface)?.pid;
        if pid <= 0 {
            return None;
        }
        // SAFETY: getsid reads kernel metadata and takes only a PID.
        let sid = unsafe { libc::getsid(pid) };
        let now = Instant::now();
        if self.launches.get(&sid).is_some_and(|l| now < l.expires) {
            return Some(sid);
        }
        self.launches
            .iter()
            .find(|(_, l)| l.claimed.as_ref() == Some(surface) && now < l.expires)
            .map(|(pid, _)| *pid)
    }

    /// Decided once, before its first configure: whether a window that a running program opens
    /// by itself is what a pending launch waits for.
    fn claim(&mut self, surface: &WlSurface) -> Option<()> {
        let pid = crate::utils::get_credentials_for_surface(surface)?.pid;
        // The human has just asked this program for something, which can be a window.
        let client = surface.client()?.id();
        if self
            .hand
            .as_ref()
            .is_some_and(|(at, c)| *c == client && at.elapsed() < Duration::from_millis(600))
        {
            return None;
        }
        let app = smithay::wayland::compositor::with_states(surface, |states| {
            let role = states
                .data_map
                .get::<smithay::wayland::shell::xdg::XdgToplevelSurfaceData>()?;
            let role = role.lock().unwrap();
            role.app_id.clone().filter(|_| role.parent.is_none())
        })?;
        let now = Instant::now();
        self.launches
            .values_mut()
            .filter(|l| {
                l.mapped.is_none()
                    && l.claimed.as_ref().is_none_or(|s| !s.is_alive())
                    && now < l.expires
                    && before_expiry(l.activation_deadline_ms)
                    && l.broker.strong_count() > 0
                    && l.running.contains(&pid)
                    && l.hints.contains(&app)
            })
            .min_by_key(|l| l.expires)?
            .claimed = Some(surface.clone());
        Some(())
    }

    /// Firefox asks for the focus for each window that it has just opened. For one that an agent
    /// has asked for, that is not what the human wants.
    pub(crate) fn is_arriving(&self, surface: &WlSurface) -> bool {
        let launch = self.launch_for(surface).map(|pid| &self.launches[&pid]);
        launch.is_some_and(|l| {
            let settled = |at: Instant| at.elapsed() > Duration::from_secs(3);
            !l.foreground && !l.mapped_at.is_some_and(settled)
        })
    }

    pub(crate) fn launch_workspace(&mut self, surface: &WlSurface) -> Option<String> {
        if self.launch_for(surface).is_none() {
            self.claim(surface);
        }
        let sid = self.launch_for(surface)?;
        Some(self.launches[&sid].workspace.clone())
    }

    pub(crate) fn launch_result(
        &self,
        pid: i32,
        broker: &Weak<UnixStream>,
    ) -> Result<Option<u64>, String> {
        let launch = self
            .launches
            .get(&pid)
            .filter(|l| l.broker.ptr_eq(broker))
            .ok_or("unknown_launch")?;
        launch.mapped.clone().transpose()
    }
}

impl State {
    pub(crate) fn agent_register_launch(
        &mut self,
        pid: i32,
        workspace: String,
        foreground: bool,
        activation_deadline_ms: u64,
        apps: Option<Vec<String>>,
        hints: Vec<String>,
        broker: Weak<UnixStream>,
    ) -> Result<(), String> {
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return Err("locked".into());
        }
        if pid <= 1
            || unsafe { libc::getsid(pid) } != pid
            || workspace.is_empty()
            || workspace.len() > 128
            || workspace.chars().any(char::is_control)
        {
            return Err("invalid_launch".into());
        }
        let windows = self.niri.layout.windows();
        let running = windows
            .filter_map(|(_, m)| {
                crate::utils::get_credentials_for_surface(m.toplevel().wl_surface())
            })
            .map(|c| c.pid)
            .collect();
        let agent = &mut self.niri.agent;
        let now = Instant::now();
        agent.launches.retain(|_, l| now < l.expires);
        if agent.launches.len() >= 256 {
            return Err("busy".into());
        }
        agent.launches.insert(
            pid,
            Launch {
                workspace,
                foreground,
                apps,
                hints,
                running,
                claimed: None,
                broker,
                expires: now + Duration::from_secs(90),
                activation_deadline_ms,
                mapped: None,
                mapped_at: None,
            },
        );
        Ok(())
    }

    pub(crate) fn agent_place(
        &mut self,
        mapped: &crate::window::Mapped,
    ) -> Option<(
        crate::layout::workspace::WorkspaceId,
        crate::layout::ActivateWindow,
    )> {
        use crate::layout::ActivateWindow;
        let toplevel = mapped.toplevel();
        let sid = self.niri.agent.launch_for(toplevel.wl_surface())?;
        let unlocked = matches!(self.niri.lock_state, crate::niri::LockState::Unlocked);
        let launch = self.niri.agent.launches.get_mut(&sid)?;
        let app = crate::utils::with_toplevel_role(toplevel, |r| r.app_id.clone());
        let allowed = launch
            .apps
            .as_ref()
            .is_none_or(|apps| app.as_ref().is_some_and(|id| apps.contains(id)));
        let live = unlocked
            && before_expiry(launch.activation_deadline_ms)
            && Self::agent_connected(&launch.broker);
        let first = launch.mapped.is_none();
        launch.mapped_at.get_or_insert_with(Instant::now);
        let foreground = allowed && live && launch.foreground && first;
        if !allowed {
            toplevel.send_close();
        }
        launch.mapped.get_or_insert_with(|| {
            if allowed {
                Ok(mapped.id().get())
            } else {
                Err("out_of_scope".into())
            }
        });
        // A rejected or cancelled foreground request must never appear on
        // the human's desktop, even if a toolkit ignores send_close.
        if first && (!allowed || !live) && launch.workspace == "current" {
            launch.workspace = "agent".into();
        }
        let name = if allowed { &launch.workspace } else { "agent" };
        let layout = &mut self.niri.layout;
        let id = if name == "current" {
            layout.active_workspace()?.id()
        } else {
            layout.ensure_agent_workspace(name);
            layout.find_workspace_by_name(name)?.1.id()
        };
        Some((
            id,
            if foreground {
                ActivateWindow::Yes
            } else {
                ActivateWindow::No
            },
        ))
    }

    // Ordinary invisible clients are throttled to ~1 Hz. Keep only the
    // named workspace and live grant recipients on a regular frame clock.
    pub(crate) fn agent_refresh_awake(&mut self) {
        use smithay::reexports::wayland_protocols::xdg::shell::server::xdg_toplevel;
        let unlocked = matches!(self.niri.lock_state, crate::niri::LockState::Unlocked);
        if self.niri.agent.keys.as_ref().is_some_and(|k| {
            !k.lease.surface.is_alive()
                || !k.expires_ms.is_none_or(before_expiry)
                || !Self::agent_connected(&k.owner)
                || k.grant.is_some_and(|g| {
                    let stopped = |c: &Coverage| c.owner == g && c.stopped;
                    self.niri.agent.coverage.iter().any(stopped)
                })
        }) {
            self.agent_release_keys();
        }
        let agent = &mut self.niri.agent;
        agent.awake.clear();
        if agent.direct.as_ref().is_some_and(|d| {
            !d.surface.is_alive()
                || !d.expires_ms.is_none_or(before_expiry)
                || !Self::agent_connected(&d.owner)
        }) {
            agent.release_pointer();
        }
        if !unlocked {
            return;
        }
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis();
        agent
            .coverage
            .retain(|c| c.broker.strong_count() > 0 && now < c.expires_ms.into());
        for (mon, idx, ws) in self.niri.layout.workspaces() {
            if mon.is_none_or(|m| m.active_workspace_idx() == idx) {
                continue;
            }
            let named = ws.name().is_some_and(|n| n.eq_ignore_ascii_case("agent"));
            for mapped in ws.windows() {
                let top = mapped.toplevel();
                if named
                    || agent.active.contains_key(&mapped.id().get())
                    || (!agent.coverage.is_empty()
                        && crate::utils::with_toplevel_role(top, |r| {
                            agent.coverage.iter().any(|c| {
                                c.apps.as_ref().is_none_or(|apps| {
                                    r.app_id.as_ref().is_some_and(|id| apps.contains(id))
                                })
                            })
                        }))
                {
                    top.with_pending_state(|s| s.states.unset(xdg_toplevel::State::Suspended));
                    agent.awake.insert(mapped.id().get());
                }
            }
        }
        if agent.awake.is_empty() || agent.background_clock {
            return;
        }
        agent.background_clock = true;
        const FRAME: Duration = Duration::from_micros(13333);
        self.niri
            .event_loop
            .insert_source(Timer::from_duration(FRAME), |_, _, state| {
                let agent = &mut state.niri.agent;
                if agent.awake.is_empty() {
                    agent.background_clock = false;
                    return TimeoutAction::Drop;
                }
                let now = get_monotonic_time();
                state.niri.layout.with_windows_mut(|m, output| {
                    let id = m.id().get();
                    if agent.awake.contains(&id) && !agent.active.contains_key(&id) {
                        if let Some(output) = output {
                            m.send_frame(output, now, Some(Duration::ZERO), |_, _| None);
                        }
                    }
                });
                TimeoutAction::ToDuration(FRAME)
            })
            .unwrap();
    }
}

struct Target {
    id: u64,
    app_id: Option<String>,
    surface: WlSurface,
}

impl State {
    fn agent_target(&self, id: Option<u64>) -> Option<Target> {
        let mapped = match id {
            Some(id) => {
                self.niri
                    .layout
                    .windows()
                    .find(|(_, m)| m.id().get() == id)?
                    .1
            }
            None => self.niri.layout.focus()?,
        };
        let surface = mapped.toplevel().wl_surface().clone();
        let app_id = crate::utils::with_toplevel_role(mapped.toplevel(), |r| r.app_id.clone());
        Some(Target {
            id: mapped.id().get(),
            app_id,
            surface,
        })
    }

    /// A snapshot is reusable only while its toplevel and session are live.
    pub fn agent_revision(
        &mut self,
        id: u64,
        guard: Option<Weak<UnixStream>>,
        pixels: bool,
    ) -> Result<u64, String> {
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return Err("locked".into());
        }
        let surface = self.agent_target(Some(id)).ok_or("stale_window")?.surface;
        // A short pixel guard must cover every possible change of scale,
        // render policy, popup and client contents. Across multiple outputs
        // prefer a live capture to tracking moves between different scales.
        if pixels {
            if self.niri.layout.outputs().count() != 1
                || self.niri.agent.input_pending.contains_key(&surface)
            {
                return Err("needs_capture".into());
            }
            // Keep a guarded visible window current even if it is moved off
            // screen immediately afterwards. Never let a guard outlive this lease.
            if let Some(until) = self.niri.agent.active.get_mut(&id) {
                *until = Instant::now() + ACTIVE_FOR;
            } else {
                self.agent_keep_active(id);
            }
        }
        let agent = &mut self.niri.agent;
        agent.observed.retain(|s, _| s.is_alive());
        let revision = agent.observed.entry(surface).or_insert_with(|| {
            agent.revision = agent.revision.wrapping_add(1);
            Revision {
                serial: agent.revision,
                guards: Vec::new(),
            }
        });
        if let Some(guard) = guard {
            revision
                .guards
                .retain(|s| s.strong_count() > 0 && !s.ptr_eq(&guard));
            revision.guards.push(guard);
        }
        Ok(revision.serial)
    }

    /// Dedicated nonblocking subscribers. Never expose a key, button or position.
    pub fn agent_presence(&self, key: u64) -> Result<Vec<(u64, u64, String)>, String> {
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return Err("locked".into());
        }
        let mut rows = Vec::new();
        for c in &self.niri.agent.coverage {
            if c.controls != key || c.stopped || !before_expiry(c.expires_ms) {
                continue;
            }
            for (_, w) in self.niri.layout.windows() {
                let id = w.id().get();
                if let Some(paused) = c.targets.get(&id) {
                    let state = if *paused {
                        "paused"
                    } else {
                        w.agent_scene.borrow().status(c.owner)
                    };
                    rows.push((c.owner, id, state.to_owned()));
                }
            }
        }
        Ok(rows)
    }

    // Keep the guard armed through the last input batch, including any
    // semantic revalidation or wait for the pointer lock after the glide.
    pub fn agent_gesture(
        &mut self,
        client: Weak<UnixStream>,
        ids: Vec<u64>,
    ) -> Result<u64, String> {
        if !(1..=2).contains(&ids.len()) {
            return Err("invalid_targets".into());
        }
        self.agent_watch_unlock(client.clone())?;
        let agent = &mut self.niri.agent;
        agent.next_waiter += 1;
        let token = agent.next_waiter;
        agent.gestures.insert(token, (client, ids));
        Ok(token)
    }

    pub fn agent_watch_human(&mut self, client: Weak<UnixStream>) -> Result<(), String> {
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return Err("locked".into());
        }
        let watchers = &mut self.niri.agent.human_watchers;
        watchers.retain(|s| s.strong_count() > 0 && !s.ptr_eq(&client));
        watchers.push(client);
        self.niri.agent.last_activity = None;
        Ok(())
    }

    pub fn agent_human_activity(&mut self, pointer: bool, motion: bool) {
        let niri = &mut self.niri;
        // A real click, scroll or key always ends the post-approval grace.
        if !motion {
            niri.agent.allow_motion = None;
        }
        if (niri.agent.human_watchers.is_empty()
            && niri.agent.overlay_timer.is_none()
            && niri.agent.gestures.is_empty())
            || !matches!(niri.lock_state, crate::niri::LockState::Unlocked)
        {
            return;
        }
        let focus = if pointer {
            niri.seat.get_pointer().unwrap().current_focus()
        } else {
            niri.seat.get_keyboard().unwrap().current_focus()
        };
        let Some(surface) = focus else { return };
        let root = niri.find_root_shell_surface(&surface);
        let Some((mapped, _)) = niri.layout.find_window_and_output(&root) else {
            return;
        };
        let id = mapped.id().get();
        if let Some((approved, at)) = niri.agent.allow_motion {
            if id == approved && at.elapsed() < Duration::from_millis(1250) {
                return;
            }
            niri.agent.allow_motion = None;
        }
        if pointer && motion && mapped.agent_scene.borrow().confirming() {
            return;
        }
        self.agent_takeover(id, if pointer { "pointer" } else { "keyboard" });
    }

    pub(crate) fn agent_takeover(&mut self, id: u64, device: &str) {
        use std::io::Write;
        let mut changed = false;
        if let Some((_, mapped)) = self.niri.layout.windows().find(|(_, w)| w.id().get() == id) {
            changed = mapped
                .agent_scene
                .borrow_mut()
                .human_takeover(device == "pause");
        }
        if changed {
            self.schedule_overlays();
        }
        let agent = &mut self.niri.agent;
        let mut interrupted = false;
        agent.gestures.retain(|_, (s, ids)| {
            if !ids.contains(&id) {
                return true;
            }
            if let Some(stream) = s.upgrade() {
                interrupted = true;
                let _ = (&*stream).write_all(b"human_takeover\n");
                let _ = stream.shutdown(std::net::Shutdown::Both);
            }
            false
        });
        let pointer = device != "keyboard";
        // Bound high-frequency motion and collapse the two edges of a key press.
        if !interrupted
            && device != "pause"
            && agent.last_activity.is_some_and(|(prev, p, at)| {
                (prev, p) == (id, pointer) && at.elapsed() < Duration::from_millis(75)
            })
        {
            return;
        }
        agent.last_activity = Some((id, pointer, Instant::now()));
        let line = format!("[{id},\"{device}\"]\n");
        agent.human_watchers.retain(|s| {
            let Some(stream) = s.upgrade() else {
                return false;
            };
            if matches!((&*stream).write(line.as_bytes()), Ok(n) if n == line.len()) {
                return true;
            }
            let _ = stream.shutdown(std::net::Shutdown::Both);
            false
        });
    }

    /// Records a physical key event, for human/agent arbitration.
    pub fn agent_note_physical_key(&mut self) {
        // A physical key invalidates the receiver, including popup
        // grabs. Focus changes additionally invalidate the whole layout.
        let keyboard = self.niri.seat.get_keyboard().unwrap();
        let chord = keyboard.modifier_state();
        if let Some(surface) = keyboard.current_focus() {
            self.niri.agent.invalidate_client(&surface);
            if let Some(client) = surface.client().filter(|_| chord.ctrl || chord.logo || chord.alt) {
                self.niri.agent.hand = Some((Instant::now(), client.id()));
            }
        }
        let focused = self.niri.layout.focus().map(|m| m.id().get());
        let now = Instant::now();
        let agent = &mut self.niri.agent;
        agent.physical = Some((now, focused));
        if let Some(id) = focused {
            agent
                .typing
                .retain(|_, at| at.elapsed() < Duration::from_secs(60));
            agent.typing.insert(id, now);
        }
        self.agent_restore_selection();
    }

    /// The human may resume pasting immediately. Re-offer the unchanged selection.
    /// Before the press of a human reaches its client.
    pub fn agent_note_click(&mut self) {
        let under = self.niri.seat.get_pointer().unwrap().current_focus();
        if let Some(client) = under.as_ref().and_then(|s| s.client()) {
            self.niri.agent.hand = Some((Instant::now(), client.id()));
        }
        // Otherwise the agent's keyboard would leave after the press, and close what it opens.
        self.agent_yield_keys(under.as_ref());
    }

    pub fn agent_restore_selection(&mut self) {
        self.agent_note_click();
        let seat = &self.niri.seat;
        let Some(client) = seat
            .get_keyboard()
            .unwrap()
            .current_focus()
            .and_then(|s| s.client())
        else {
            return;
        };
        if self.niri.agent.fenced.remove(&client.id()).is_some() {
            let dh = &self.niri.display_handle;
            set_data_device_focus(dh, seat, Some(client.clone()));
            set_primary_focus(dh, seat, Some(client));
        }
    }

    /// Withdraw any offers already cached by the target's default GTK seat. Removing
    /// selection focus alone only prevents *future* offers. Leave the owner intact.
    fn agent_fence(&mut self, client: Client, changed: bool) {
        use smithay::reexports::wayland_server::protocol::wl_data_device::WlDataDevice;
        use smithay::reexports::wayland_protocols::wp::primary_selection::zv1::server::zwp_primary_selection_device_v1::ZwpPrimarySelectionDeviceV1 as Primary;
        let dh = &self.niri.display_handle;
        let seat = &self.niri.seat;
        if seat
            .get_keyboard()
            .unwrap()
            .current_focus()
            .and_then(|s| s.client())
            .is_some_and(|c| c.id() == client.id())
        {
            set_data_device_focus(dh, seat, None);
            set_primary_focus(dh, seat, None);
        }
        let fenced = &mut self.niri.agent.fenced;
        let existing = fenced.insert(client.id(), Instant::now()).is_some();
        if existing && !changed {
            return;
        }
        let mut devices = Vec::new();
        let _ = dh.backend_handle().with_all_objects_for(client.id(), |id| {
            if id.interface().name == WlDataDevice::interface().name
                || id.interface().name == Primary::interface().name
            {
                devices.push(id);
            }
        });
        for id in devices {
            if let Ok(device) = WlDataDevice::from_id(dh, id.clone()) {
                device.selection(None);
            } else if let Ok(device) = Primary::from_id(dh, id) {
                device.selection(None);
            }
        }
        // There may be no keyboard-enter when a fence is renewed on the
        // same window after a physical event or a long pause.
        if self
            .niri
            .agent
            .seat
            .get_keyboard()
            .unwrap()
            .current_focus()
            .and_then(|s| s.client())
            == Some(client.clone())
        {
            self.agent_selection_focus(Some(client.clone()));
        }
        if existing {
            return;
        }
        let id = client.id();
        self.niri
            .event_loop
            .insert_source(Timer::from_duration(SELECTION_FENCE), move |_, _, state| {
                let Some(t) = state.niri.agent.fenced.get(&id) else {
                    return TimeoutAction::Drop;
                };
                if t.elapsed() < SELECTION_FENCE {
                    return TimeoutAction::ToDuration(SELECTION_FENCE.saturating_sub(t.elapsed()));
                }
                if state
                    .niri
                    .seat
                    .get_keyboard()
                    .unwrap()
                    .current_focus()
                    .and_then(|s| s.client())
                    .is_some_and(|c| c.id() == id)
                {
                    state.agent_restore_selection();
                }
                state.niri.agent.fenced.remove(&id);
                TimeoutAction::Drop
            })
            .unwrap();
    }

    pub fn agent_grab_popup(&mut self, root: WlSurface, popup: PopupKind, serial: Serial) {
        let seat = self.niri.agent.seat.clone();
        let keyboard = seat.get_keyboard().unwrap();
        let pointer = seat.get_pointer().unwrap();
        if self.niri.is_locked()
            || (keyboard.current_focus().as_ref() != Some(&root)
                && !self
                    .niri
                    .agent
                    .popup
                    .as_ref()
                    .is_some_and(|g| g.root == root))
        {
            let _ = PopupManager::dismiss_popup(&root, &popup);
            return;
        }
        if let Ok(grab) = self
            .niri
            .popups
            .grab_popup(root.clone(), popup, &seat, serial)
        {
            keyboard.set_grab(self, PopupKeyboardGrab::new(&grab), serial);
            pointer.set_grab(self, PopupPointerGrab::new(&grab), serial, Focus::Keep);
            keyboard.set_focus(self, grab.current_grab(), serial);
            self.niri.agent.popup = Some(PopupGrabState {
                root,
                grab,
                has_keyboard_grab: true,
            });
        }
    }

    fn agent_finish_popup(&mut self) {
        if let Some(mut g) = self.niri.agent.popup.take() {
            if !g.grab.has_ended() {
                g.grab.ungrab(PopupUngrabStrategy::All);
            }
            let seat = self.niri.agent.seat.clone();
            let keyboard = seat.get_keyboard().unwrap();
            keyboard.unset_grab(self);
            let serial = SERIAL_COUNTER.next_serial();
            seat.get_pointer().unwrap().unset_grab(
                self,
                serial,
                get_monotonic_time().as_millis() as u32,
            );
            keyboard.set_focus(self, g.root.is_alive().then_some(g.root), serial);
        }
    }

    pub fn agent_status(&self) -> AgentStatus {
        let physical = self.niri.agent.physical;
        AgentStatus {
            seat: self.niri.agent.seat.name().to_owned(),
            overlay_version: 3,
            physical_idle_ms: physical.map(|(at, _)| at.elapsed().as_secs_f64() * 1000.),
            physical_window: physical.and_then(|(_, id)| id),
        }
    }

    /// Revoke lock watches and release any press while the agent still
    /// owns it. A broker's ordinary cleanup request will be denied once
    /// the compositor starts waiting for lock surfaces.
    pub fn agent_locking(&mut self) {
        if matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            self.agent_clear_overlays(None, None, None);
            self.niri.agent.locking();
            self.niri.agent.recipient = None;
            self.niri.agent.origin = None;
            if let Some(source) = self.niri.agent.copied.take().filter(|s| s.is_alive()) {
                source.cancelled();
            }
            smithay::wayland::selection::data_device::clear_data_device_selection(
                &self.niri.display_handle,
                &self.niri.agent.seat,
            );
            self.agent_finish_popup();
            self.agent_leave();
        }
    }

    pub fn agent_watch_unlock(&mut self, client: Weak<UnixStream>) -> Result<(), String> {
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return Err("locked".into());
        }
        let watchers = &mut self.niri.agent.unlock_watchers;
        watchers.retain(|s| s.strong_count() > 0 && !s.ptr_eq(&client));
        watchers.push(client);
        Ok(())
    }

    pub fn agent_disconnect(&mut self, client: &Weak<UnixStream>) {
        let agent = &mut self.niri.agent;
        agent.coverage.retain(|c| !c.broker.ptr_eq(client));
        agent.gestures.retain(|_, (s, _)| !s.ptr_eq(client));
        if agent
            .recipient
            .as_ref()
            .is_some_and(|s| s.broker.ptr_eq(client))
        {
            agent.recipient = None;
        }
        if agent
            .origin
            .as_ref()
            .is_some_and(|s| s.broker.ptr_eq(client))
        {
            agent.origin = None;
            if let Some(source) = agent.copied.take().filter(|s| s.is_alive()) {
                source.cancelled();
            }
            smithay::wayland::selection::data_device::clear_data_device_selection(
                &self.niri.display_handle,
                &agent.seat,
            );
        }
        if self.niri.agent.overlay_timer.is_some() {
            self.agent_clear_overlays(Some(client), None, None);
        }
        if self
            .niri
            .agent
            .direct
            .as_ref()
            .is_some_and(|d| d.owner.ptr_eq(client))
        {
            self.niri.agent.release_pointer();
        }
        if self.niri.agent.drag_owner.ptr_eq(client) {
            self.agent_leave();
        }
        let keys = self.niri.agent.keys.as_ref();
        if keys.is_some_and(|k| k.owner.ptr_eq(client)) {
            self.agent_release_keys();
        }
    }

    // The IPC task may still have queued work after a broker dies. Check
    // the peer as late as possible, in the same dispatch as the input. A
    // write half-close is fine (one-shot IPC); a full hangup is not.
    pub(crate) fn agent_connected(client: &Weak<UnixStream>) -> bool {
        let Some(stream) = client.upgrade() else {
            return false;
        };
        let mut fd = libc::pollfd {
            fd: stream.as_raw_fd(),
            events: 0,
            revents: 0,
        };
        // SAFETY: fd is a single writable pollfd; stream keeps the socket alive.
        unsafe { libc::poll(&mut fd, 1, 0) == 0 }
    }

    /// Delivers one batch of events atomically with respect to other compositor work.
    pub fn agent_input(
        &mut self,
        client: Weak<UnixStream>,
        id: Option<u64>,
        app_ids: Option<Vec<String>>,
        owner: Option<u64>,
        expires_ms: Option<u64>,
        human_idle_ms: u64,
        gesture: Option<u64>,
        events: &[AgentEvent],
    ) -> Result<bool, String> {
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return Err("locked".into());
        }

        if !Self::agent_connected(&client) {
            return Err("agent_disconnected".into());
        }
        // A dead broker may have left a grab behind. Do not allow another
        // connection to inherit it even if the two idle callbacks race.
        let agent = &self.niri.agent;
        if !agent.held_buttons.is_empty() && !agent.drag_owner.ptr_eq(&client) {
            if Self::agent_connected(&agent.drag_owner) {
                return Err("busy".into());
            }
            self.agent_leave();
        }

        // Cleanup must work even when the window it was meant for is gone.
        if matches!(events, [AgentEvent::Leave]) {
            self.agent_leave();
            return Ok(false);
        }

        if !expires_ms.is_none_or(before_expiry) {
            return Err("expired".into());
        }

        // Without an explicit window, pointer events go to whatever is under the point.
        let mut global_focus = None;
        let target = if id.is_none() {
            let point = events.iter().find_map(|e| match e {
                AgentEvent::Motion { x, y } => Some(Point::<f64, Logical>::from((*x, *y))),
                _ => None,
            });
            match point {
                Some(point) => {
                    let under = self.niri.contents_under(point);
                    let Some((window, _)) = &under.window else {
                        return Err("no_window_at_point".into());
                    };
                    let id = self
                        .niri
                        .layout
                        .windows()
                        .find(|(_, m)| &m.window == window)
                        .map(|(_, m)| m.id().get());
                    global_focus = Some(under.surface);
                    self.agent_target(id)
                }
                None => self.agent_target(None),
            }
        } else {
            self.agent_target(id)
        };
        let Some(target) = target else {
            return Err("stale_window".into());
        };

        if let Some(allowed) = &app_ids {
            let app_id = target.app_id.as_deref().unwrap_or("");
            if !allowed.iter().any(|a| a == app_id) {
                return Err("out_of_scope".into());
            }
        }
        self.niri.agent.guard_action(target.id, gesture)?;
        if let Some(owner) = owner {
            self.niri.agent.target_grant(owner, target.id, true)?;
        }
        if self
            .niri
            .agent
            .typing
            .get(&target.id)
            .is_some_and(|at| at.elapsed() < Duration::from_millis(human_idle_ms))
        {
            return Err("human_active".into());
        }

        let seat = self.niri.agent.seat.clone();
        let pointer = seat.get_pointer().unwrap();
        let keyboard = seat.get_keyboard().unwrap();
        let click = events
            .iter()
            .any(|e| matches!(e, AgentEvent::Button { pressed: true, .. }));
        // Validate both apps before the press and again before each destination
        // motion and the release. A plain click grab must never be dragged into
        // a different client if the source did not initiate wl_data_device DnD.
        let cross = matches!(events.first(), Some(AgentEvent::DragPeer(_)));
        if let Some(AgentEvent::DragPeer(peer)) = events.first() {
            let other = self.agent_target(Some(*peer)).ok_or("stale_window")?;
            if app_ids
                .as_ref()
                .is_some_and(|apps| !apps.iter().any(|a| Some(a) == other.app_id.as_ref()))
            {
                return Err("out_of_scope".into());
            }
            if let Some(owner) = owner {
                self.niri.agent.target_grant(owner, *peer, true)?;
            }
            if !click && (!self.niri.agent.dnd || !self.niri.agent.drag_owner.ptr_eq(&client)) {
                return Err("drag_not_started".into());
            }
        }
        for event in events {
            if let AgentEvent::RequireRevision(serial) = event {
                if self
                    .niri
                    .agent
                    .observed
                    .get(&target.surface)
                    .is_none_or(|r| r.serial != *serial)
                {
                    return Err("stale_mark".into());
                }
            }
        }

        // Probe each capability independently. A seat global alone does not
        // imply the toolkit created a pointer, keyboard, or data device on it.
        let peer = target.surface.client().ok_or("stale_window")?;
        let has_pointer = events.iter().any(|e| {
            matches!(
                e,
                AgentEvent::Motion { .. } | AgentEvent::Button { .. } | AgentEvent::Axis { .. }
            )
        });
        let has_keys = events
            .iter()
            .any(|e| matches!(e, AgentEvent::Key { .. } | AgentEvent::PreparePaste));
        let mut direct_pointers = Vec::new();
        let mut direct_keys = Vec::new();
        let physical = &self.niri.seat;
        if has_pointer && pointer.client_pointers(&peer).next().is_none() {
            let real = physical.get_pointer().unwrap();
            direct_pointers.extend(real.client_pointers(&peer));
            if direct_pointers.is_empty() {
                return Err("no_pointer".into());
            }
            if cross {
                return Err("unsupported_drag".into());
            }
            if real
                .current_focus()
                .is_some_and(|s| s.id().same_client_as(&target.surface.id()))
            {
                return Err("human_active".into());
            }
        }
        if has_keys && keyboard.client_keyboards(&peer).next().is_none() {
            direct_keys.extend(physical.get_keyboard().unwrap().client_keyboards(&peer));
            if direct_keys.is_empty() {
                return Err("no_keyboard".into());
            }
        }
        let fallback = !direct_keys.is_empty() || !direct_pointers.is_empty();
        let real_keys = physical.get_keyboard().unwrap();
        if fallback && real_keys.client_of_object_has_focus(&target.surface.id()) {
            // Only a complete keyboard batch can be bracketed by leave/enter.
            // Never route into the human's own root, a grab, or a popup.
            let separate = real_keys.current_focus().is_some_and(|s| {
                s != target.surface && self.niri.layout.find_window_and_output(&s).is_some()
            });
            if !separate
                || real_keys.is_grabbed()
                || self.niri.agent.popup.is_some()
                || events.iter().any(|e| {
                    !matches!(
                        e,
                        AgentEvent::Key { .. }
                            | AgentEvent::PreparePaste
                            | AgentEvent::Symbols(_)
                            | AgentEvent::RequireRevision(_)
                    )
                })
            {
                return Err("human_active".into());
            }
        }
        if has_pointer {
            let agent = &mut self.niri.agent;
            if !agent.held_buttons.is_empty()
                && agent
                    .direct
                    .as_ref()
                    .map(|d| d.devices.as_slice())
                    .unwrap_or_default()
                    != direct_pointers
            {
                return Err("drag_not_started".into());
            }
            if direct_pointers.is_empty() {
                agent.release_pointer();
            } else if !events
                .iter()
                .any(|e| matches!(e, AgentEvent::Motion { .. }))
                && agent
                    .direct
                    .as_ref()
                    .is_none_or(|d| d.devices != direct_pointers || !d.owner.ptr_eq(&client))
            {
                return Err("drag_not_started".into());
            }
        }
        let mut lease: Option<DirectKeys> = None;
        if !direct_keys.is_empty() {
            match self.niri.agent.keys.take() {
                Some(KeptKeys { lease: kept, .. })
                    if kept.surface == target.surface && kept.devices == direct_keys =>
                {
                    let map = keymap(self, &keyboard);
                    for device in &kept.devices {
                        map.send(device).map_err(|_| "bad_keymap")?;
                    }
                    kept.modifiers(&keyboard, SERIAL_COUNTER.next_serial());
                    direct_keys.clear();
                    lease = Some(kept);
                }
                other => {
                    self.niri.agent.keys = other;
                    self.agent_release_keys();
                }
            }
        }
        // A human's keyboard is on the window before they click in it. Bring it along, or the
        // first key would only arrive with a change of focus and close what the click opened.
        let mut click_keys = Vec::new();
        let kept = self.niri.agent.keys.as_ref();
        if !direct_pointers.is_empty()
            && !has_keys
            && kept.is_none_or(|k| k.lease.surface != target.surface)
            && keyboard.client_keyboards(&peer).next().is_none()
            && !real_keys.client_of_object_has_focus(&target.surface.id())
        {
            click_keys.extend(real_keys.client_keyboards(&peer));
        }

        // Both the target and the client losing agent focus may change.
        let agent = &mut self.niri.agent;
        if events.iter().any(|e| matches!(e, AgentEvent::Focus)) {
            agent.invalidate_layout();
        }
        if let Some(previous) = agent.last_input.replace(target.surface.clone()) {
            agent.invalidate_client(&previous);
        }
        agent.invalidate_client(&target.surface);
        self.niri.agent.input_pending.retain(|s, _| s.is_alive());
        self.niri.agent.input_pending.insert(
            target.surface.clone(),
            PendingInput {
                click,
                first_capture: None,
            },
        );
        if let Some(peer) = target.surface.client() {
            let agent = &mut self.niri.agent;
            let changed = agent.recipient.as_ref().is_none_or(|old| {
                !old.owns(&client, owner)
                    || owner.is_none()
                    || old.client != peer.id()
                    || old.app != target.app_id
                    || old.apps != app_ids
            });
            agent.recipient = owner
                .zip(expires_ms)
                .map(|(owner, expires_ms)| SelectionScope {
                    broker: client.clone(),
                    owner,
                    expires_ms,
                    client: peer.id(),
                    app: target.app_id.clone(),
                    apps: app_ids,
                });
            self.agent_fence(peer, changed);
        }
        if self
            .niri
            .agent
            .popup
            .as_ref()
            .is_some_and(|g| g.grab.has_ended() || g.root != target.surface)
        {
            self.agent_finish_popup();
        }

        for event in events {
            let time = get_monotonic_time().as_millis() as u32;
            let serial = SERIAL_COUNTER.next_serial();
            match event {
                AgentEvent::DragPeer(_) | AgentEvent::RequireRevision(_) => (),
                AgentEvent::Focus => {
                    // This is the only explicit foreground operation. Keep
                    // scope validation, lock check, and focus in one dispatch.
                    self.niri.advance_animations();
                    self.do_action(
                        niri_ipc::Action::FocusWindow { id: target.id }.into(),
                        false,
                    );
                    keyboard.set_focus(self, Some(target.surface.clone()), serial);
                }
                AgentEvent::Motion { x, y } => {
                    let mut location = Point::<f64, Logical>::from((*x, *y));
                    let focus = if global_focus.is_some() {
                        self.niri.contents_under(location).surface
                    } else {
                        let Some((_, mapped)) = self
                            .niri
                            .layout
                            .windows()
                            .find(|(_, m)| m.id().get() == target.id)
                        else {
                            return Err("stale_window".into());
                        };
                        // Window-relative to buffer-relative.
                        location += mapped.window.geometry().loc.to_f64();
                        mapped
                            .window
                            .surface_under(location, WindowSurfaceType::ALL)
                            .map(|(surface, loc)| (surface, loc.to_f64()))
                    };
                    if focus
                        .as_ref()
                        .is_some_and(|(s, _)| !s.id().same_client_as(&target.surface.id()))
                    {
                        return Err("outside_window".into());
                    }
                    if !direct_pointers.is_empty() {
                        self.niri.agent.direct_motion(
                            &direct_pointers,
                            &client,
                            focus,
                            location,
                            serial,
                            time,
                        )?;
                        continue;
                    }
                    if focus.is_none() && (cross || !pointer.is_grabbed()) {
                        return Err("outside_window".into());
                    }
                    pointer.motion(
                        self,
                        focus,
                        &MotionEvent {
                            location,
                            serial,
                            time,
                        },
                    );
                    pointer.frame(self);
                }
                AgentEvent::Button { button, pressed } => {
                    // Smithay owner-events grabs allow the whole client. A press
                    // back on the toplevel should also dismiss the transients.
                    if *pressed
                        && self.niri.agent.popup.is_some()
                        && pointer.current_focus().as_ref() == Some(&target.surface)
                    {
                        self.agent_finish_popup();
                    }
                    if *pressed
                        && self.niri.agent.popup.is_none()
                        && keyboard.current_focus().as_ref() != Some(&target.surface)
                    {
                        keyboard.set_focus(self, Some(target.surface.clone()), serial);
                    }
                    if *pressed && !click_keys.is_empty() {
                        self.agent_release_keys();
                        lease = Some(DirectKeys::enter(
                            self,
                            std::mem::take(&mut click_keys),
                            target.surface.clone(),
                        )?);
                    }
                    self.niri.agent.held_buttons.retain(|b| b != button);
                    if *pressed {
                        self.niri.agent.drop_accepted = false;
                        self.niri.agent.held_buttons.push(*button);
                        self.niri.agent.drag_owner = client.clone();
                    }
                    let state = if *pressed {
                        ButtonState::Pressed
                    } else {
                        ButtonState::Released
                    };
                    if let Some(d) = &self.niri.agent.direct {
                        d.button(serial, time, *button, state);
                        continue;
                    }
                    pointer.button(
                        self,
                        &ButtonEvent {
                            button: *button,
                            state,
                            serial,
                            time,
                        },
                    );
                    pointer.frame(self);
                }
                AgentEvent::Axis { dx, dy } => {
                    if let Some(d) = &self.niri.agent.direct {
                        d.axis(time, *dx, *dy);
                        continue;
                    }
                    let mut frame = AxisFrame::new(time).source(AxisSource::Wheel);
                    for (axis, v) in [(Axis::Horizontal, *dx), (Axis::Vertical, *dy)] {
                        if v != 0. {
                            frame = frame.value(axis, v * 15.).v120(axis, (v * 120.) as i32);
                        }
                    }
                    pointer.axis(self, frame);
                    pointer.frame(self);
                }
                AgentEvent::Symbols(symbols) => {
                    if self.niri.agent.symbols != *symbols {
                        if symbols.chars().count() > 44 {
                            return Err("too_many_symbols".into());
                        }
                        let mut map = String::from(
                            r#"xkb_keymap {
                            xkb_keycodes { include "evdev+aliases(qwerty)" };
                            xkb_types { include "complete" };
                            xkb_compatibility { include "complete" };
                            xkb_symbols { include "pc+us+inet(evdev)"
                        "#,
                        );
                        for (i, ch) in symbols.chars().enumerate() {
                            map.push_str(&format!(
                                "replace key <I{}> {{ [ U{:04X} ] }}; ",
                                147 + i,
                                ch as u32
                            ));
                        }
                        map.push_str("}; };");
                        keyboard
                            .set_keymap_from_string(self, map)
                            .map_err(|_| "bad_keymap")?;
                        self.niri.agent.symbols.clone_from(symbols);
                        if let Some(d) = &lease {
                            let map = keymap(self, &keyboard);
                            for device in &d.devices {
                                map.send(device).map_err(|_| "bad_keymap")?;
                            }
                        }
                    }
                }
                AgentEvent::PreparePaste | AgentEvent::Key { .. } => {
                    // A grabbed popup owns keyboard navigation until it closes.
                    if self.niri.agent.popup.is_none()
                        && keyboard.current_focus().as_ref() != Some(&target.surface)
                    {
                        keyboard.set_focus(self, Some(target.surface.clone()), serial);
                    }
                    if !direct_keys.is_empty() {
                        lease = Some(DirectKeys::enter(
                            self,
                            std::mem::take(&mut direct_keys),
                            keyboard
                                .current_focus()
                                .filter(|s| s.id().same_client_as(&target.surface.id()))
                                .ok_or("stale_window")?,
                        )?);
                    }
                    let AgentEvent::Key { code, pressed } = event else {
                        continue;
                    };
                    let state = if *pressed {
                        KeyState::Pressed
                    } else {
                        KeyState::Released
                    };
                    let serial = SERIAL_COUNTER.next_serial();
                    let prior = lease.as_ref().map(|_| keyboard.modifier_state());
                    keyboard.input::<(), _>(
                        self,
                        (*code + 8).into(),
                        state,
                        serial,
                        time,
                        |_, _, _| FilterResult::Forward,
                    );
                    if let Some(d) = &lease {
                        for device in &d.devices {
                            device.key(serial.into(), time, *code, state.into());
                        }
                        if prior != Some(keyboard.modifier_state()) {
                            d.modifiers(&keyboard, serial);
                        }
                    }
                }
                AgentEvent::Leave => self.agent_leave(),
            }
        }
        if self.niri.agent.held_buttons.is_empty() {
            self.niri.agent.drag_owner = Weak::new();
            if cross && !self.niri.agent.drop_accepted {
                return Err("drop_rejected".into());
            }
        }
        if let Some(lease) = lease.filter(|l| l.resume.is_none()) {
            self.agent_keep_keys(KeptKeys {
                lease,
                used: Instant::now(),
                owner: client.clone(),
                grant: owner,
                expires_ms,
            });
        } else if let Some(kept) = &mut self.niri.agent.keys {
            if kept.lease.surface == target.surface {
                kept.used = Instant::now();
            }
        }
        // Wake a throttled client with the input already queued. Otherwise a
        // toolkit may run an empty paint cycle and sleep until the next vblank.
        self.agent_keep_active(target.id);
        // Otherwise the events wait for any redraw queued in this event loop iteration.
        let _ = self.niri.display_handle.flush_clients();
        Ok(fallback)
    }

    fn agent_keep_keys(&mut self, keys: KeptKeys) {
        const KEEP: Duration = Duration::from_secs(20);
        self.niri.agent.keys = Some(keys);
        if std::mem::replace(&mut self.niri.agent.keys_timer, true) {
            return;
        }
        // An application in the background must not believe for ever that it is in use.
        self.niri
            .event_loop
            .insert_source(Timer::from_duration(KEEP), |_, _, state| {
                if let Some(keys) = &state.niri.agent.keys {
                    let left = KEEP.saturating_sub(keys.used.elapsed());
                    if !left.is_zero() {
                        return TimeoutAction::ToDuration(left);
                    }
                    state.agent_release_keys();
                    let _ = state.niri.display_handle.flush_clients();
                }
                state.niri.agent.keys_timer = false;
                TimeoutAction::Drop
            })
            .unwrap();
    }

    fn agent_release_keys(&mut self) {
        if let Some(KeptKeys { mut lease, .. }) = self.niri.agent.keys.take() {
            // The human can have changed their layout meanwhile.
            let physical = self.niri.seat.get_keyboard().unwrap();
            lease.restore = keymap(self, &physical);
        }
    }

    /// The human's keyboard is about to move. Within the same client it can only be in one place.
    pub fn agent_yield_keys(&mut self, next: Option<&WlSurface>) {
        let keys = self.niri.agent.keys.as_ref();
        if keys
            .zip(next)
            .is_some_and(|(k, next)| k.lease.surface.id().same_client_as(&next.id()))
        {
            self.agent_release_keys();
        }
    }

    fn agent_acknowledge(&mut self, ack: InputAck) {
        for waiter in self
            .niri
            .agent
            .input_waiters
            .extract_if(.., |w| w.ack == ack)
        {
            (waiter.finish)();
        }
    }

    pub fn agent_popup_destroyed(&mut self, surface: &WlSurface) {
        self.niri.agent.invalidate_client(surface);
        self.agent_acknowledge(InputAck::PopupClosed(surface.clone()));
    }

    /// Wayland copy is asynchronous. Let the client publish its selection
    /// before the next command can move agent focus away. Ctrl+C can also
    /// mean interrupt, so an application that never copies must not block IPC.
    pub fn agent_after_input(&mut self, events: &[AgentEvent], finish: impl FnOnce() + 'static) {
        let mut ctrl = false;
        let mut shift = false;
        let copy = events.iter().any(|event| {
            if let AgentEvent::Key { code, pressed } = event {
                match *code {
                    29 | 97 => ctrl = *pressed,                       // left/right Ctrl
                    42 | 54 => shift = *pressed,                      // left/right Shift
                    111 if shift && *pressed => return true,          // Shift+Delete (cut)
                    45 | 46 | 110 if ctrl && *pressed => return true, // X, C, Insert
                    _ => (),
                }
            }
            false
        });
        let agent = &mut self.niri.agent;
        let (ack, timeout) = if copy {
            let Some(client) = agent
                .seat
                .get_keyboard()
                .unwrap()
                .current_focus()
                .and_then(|s| s.client())
            else {
                return finish();
            };
            (InputAck::Selection(client.id()), 50)
        } else if let Some(popup) = &agent.popup {
            // GTK can animate activation after Return. A second click
            // while that popup still owns the grab dismisses the old
            // menu instead of opening the next one. Wait only for this
            // popup, with a bound for menus that intentionally stay open.
            if !matches!(
                events,
                [
                    AgentEvent::Key {
                        code: 1 | 28 | 96,
                        pressed: true
                    },
                    AgentEvent::Key { pressed: false, .. }
                ]
            ) {
                return finish();
            }
            let Some(surface) = popup.grab.current_grab().filter(|s| *s != popup.root) else {
                return finish();
            };
            (InputAck::PopupClosed(surface), 180)
        } else {
            return finish();
        };
        let token = agent.next_waiter;
        agent.next_waiter += 1;
        agent.input_waiters.push(InputWaiter {
            token,
            ack,
            finish: Box::new(finish),
        });
        self.niri
            .event_loop
            .insert_source(
                Timer::from_duration(Duration::from_millis(timeout)),
                move |_, _, state| {
                    let waiters = &mut state.niri.agent.input_waiters;
                    if let Some(i) = waiters.iter().position(|w| w.token == token) {
                        (waiters.swap_remove(i).finish)();
                    }
                    TimeoutAction::Drop
                },
            )
            .unwrap();
    }

    /// Releases held buttons, then drops pointer and keyboard focus.
    fn agent_leave(&mut self) {
        self.agent_release_keys();
        self.niri.agent.release_pointer();
        self.niri.agent.invalidate_layout();
        self.niri.agent.drag_owner = Weak::new();
        let seat = self.niri.agent.seat.clone();
        let pointer = seat.get_pointer().unwrap();
        let time = get_monotonic_time().as_millis() as u32;
        let state = ButtonState::Released;
        // Cancel before releasing. A release over an accepted offer commits
        // the drop even if cleanup was triggered by revoke, lock or EOF.
        if self.niri.agent.dnd {
            let location = pointer.current_location();
            pointer.motion(
                self,
                None,
                &MotionEvent {
                    location,
                    serial: SERIAL_COUNTER.next_serial(),
                    time,
                },
            );
        }
        for button in std::mem::take(&mut self.niri.agent.held_buttons) {
            let serial = SERIAL_COUNTER.next_serial();
            pointer.button(
                self,
                &ButtonEvent {
                    button,
                    state,
                    serial,
                    time,
                },
            );
        }
        let serial = SERIAL_COUNTER.next_serial();
        let location = pointer.current_location();
        pointer.motion(
            self,
            None,
            &MotionEvent {
                location,
                serial,
                time,
            },
        );
        pointer.frame(self);
        self.niri.agent.dnd = false;
        seat.get_keyboard().unwrap().set_focus(self, None, serial);
    }

    fn agent_keep_active(&mut self, id: u64) {
        self.niri
            .agent
            .active
            .insert(id, Instant::now() + ACTIVE_FOR);
        self.agent_send_frame(Some(id));
        if self.niri.agent.ticking {
            return;
        }
        self.niri.agent.ticking = true;
        let timer = Timer::from_duration(TICK);
        self.niri
            .event_loop
            .insert_source(timer, |_, _, state| {
                state
                    .niri
                    .agent
                    .active
                    .retain(|_, until| Instant::now() < *until);
                if state.niri.agent.active.is_empty() {
                    state.niri.agent.ticking = false;
                    return TimeoutAction::Drop;
                }
                // Walk the layout once per tick, independent of how many
                // hidden windows the broker is following concurrently.
                state.agent_send_frame(None);
                TimeoutAction::ToDuration(TICK)
            })
            .unwrap();
    }

    fn agent_send_frame(&mut self, force: Option<u64>) {
        let time = get_monotonic_time();
        let agent = &self.niri.agent;
        self.niri.layout.with_windows_mut(|mapped, output| {
            let id = mapped.id().get();
            if force.map_or_else(
                || {
                    agent.active.contains_key(&id)
                        && !agent.coalescing(mapped.toplevel().wl_surface())
                },
                |target| target == id,
            ) {
                if let Some(output) = output {
                    mapped.send_frame(output, time, Some(Duration::ZERO), |_, _| None);
                }
            }
        });
    }

    /// Wait only for this surface, or any surface for an output observer.
    pub fn agent_frame(
        &mut self,
        id: Option<u64>,
        owner: Option<u64>,
        passive: bool,
        wait_ms: u64,
        if_needed: bool,
        answer: impl FnOnce(Result<(), String>) + 'static,
    ) {
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return answer(Err("locked".into()));
        }
        let surface = if let Some(id) = id {
            let Some(target) = self.agent_target(Some(id)) else {
                return answer(Err("stale_window".into()));
            };
            if let Some(owner) = owner {
                if let Err(err) = self.niri.agent.target_grant(owner, id, true) {
                    return answer(Err(err));
                }
            }
            if passive {
                Some(target.surface)
            } else if let Some(surface) = self.agent_needs_commit(id, !if_needed) {
                Some(surface)
            } else {
                return answer(Ok(()));
            }
        } else {
            None
        };
        if wait_ms == 0 {
            return answer(Ok(()));
        }
        // Wake observers ahead of the redraw, like captures. No extra
        // channel or trip around the event loop for commit notifications.
        self.agent_on_commit(surface, wait_ms.min(250), Box::new(move |_| answer(Ok(()))));
    }

    /// Pace annotated streams even when the underlying client is completely still.
    /// Advance from the previous deadline, so encoding never adds to the period.
    pub fn agent_pulse(&mut self, id: Option<u64>, output: Option<&str>, path: &str) -> Instant {
        let niri = &mut self.niri;
        let output = if let Some(id) = id {
            niri.layout
                .windows()
                .find(|(_, w)| w.id().get() == id)
                .and_then(|(m, _)| m.map(|m| m.output()))
        } else if let Some(name) = output {
            niri.layout.outputs().find(|o| o.name() == name)
        } else {
            niri.layout.active_output()
        };
        let interval = output
            .and_then(|o| niri.output_state.get(o))
            .and_then(|o| o.frame_clock.refresh_interval())
            .unwrap_or(Duration::from_nanos(16_666_667));
        let now = Instant::now();
        let Some(slot) = niri.agent.captures.get_mut(path) else {
            return now;
        };
        // Preserve the phase across an occasional late request. A long gap
        // means we are beginning a new stream on an already retained frame.
        slot.pulse = if now.saturating_duration_since(slot.pulse) > interval * 2 {
            now + interval
        } else {
            slot.pulse + interval
        };
        slot.pulse
    }

    /// Runs a capture as soon as the target's contents are current.
    pub fn agent_when_current(
        &mut self,
        id: Option<u64>,
        next_frame: bool,
        pulse: Option<Instant>,
        capture: impl FnOnce(&mut State) + 'static,
    ) {
        if let Some(deadline) = pulse {
            if let Some(id) = id {
                self.agent_needs_commit(id, true);
            }
            let mut capture = Some(capture);
            self.niri
                .event_loop
                .insert_source(Timer::from_deadline(deadline), move |_, _, state| {
                    capture.take().unwrap()(state);
                    TimeoutAction::Drop
                })
                .unwrap();
            return;
        }
        match id.and_then(|id| self.agent_needs_commit(id, next_frame)) {
            Some(surface) => {
                if let Some(pending) = self.niri.agent.input_pending.get_mut(&surface) {
                    pending.first_capture.get_or_insert_with(Instant::now);
                }
                self.agent_on_commit(Some(surface), INPUT_REDRAW_MS, Box::new(capture));
            }
            None => capture(self),
        }
    }

    /// Prepares a window capture. Returns the surface to wait for when the window's current contents
    /// may be stale: it is hidden (so it was not being asked to draw), or it has not yet drawn
    /// anything since the last agent input.
    fn agent_needs_commit(&mut self, id: u64, next_frame: bool) -> Option<WlSurface> {
        // AgentCapture also calls this directly. Let its synchronous
        // lock check reject the request without ever waking the client.
        if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked) {
            return None;
        }
        let target = self.agent_target(Some(id))?;
        let visible = self.niri.layout.windows().any(|(monitor, m)| {
            m.id().get() == id
                && monitor.is_some_and(|mon| {
                    mon.active_workspace_ref()
                        .windows()
                        .any(|m| m.id().get() == id)
                })
        });
        // An input that never repaints should not stall every subsequent
        // read. Keep pixel guards disabled until a real commit, and always
        // honor explicit next-frame requests and a newly suspended client.
        let pending = self
            .niri
            .agent
            .input_pending
            .get(&target.surface)
            .is_some_and(|p| {
                p.first_capture
                    .is_none_or(|t| t.elapsed() < Duration::from_millis(INPUT_REDRAW_MS))
            });
        // Hidden windows already receiving frame callbacks have an up-to-date
        // buffer just like a visible window. Still wait on pending input/stream.
        let active = self
            .niri
            .agent
            .active
            .get(&id)
            .is_some_and(|until| *until > Instant::now());
        if (visible || active) && !pending && !next_frame {
            // A sequence of reads keeps its hidden client drawing. Letting
            // the deadline lapse between reads costs a whole missed frame.
            if active {
                self.niri
                    .agent
                    .active
                    .insert(id, Instant::now() + ACTIVE_FOR);
            }
            return None;
        }

        self.agent_keep_active(id);
        Some(target.surface)
    }

    /// Calls `run` upon the next commit, or after `wait_ms` without one.
    fn agent_on_commit(
        &mut self,
        surface: Option<WlSurface>,
        wait_ms: u64,
        run: Box<dyn FnOnce(&mut State)>,
    ) {
        let agent = &mut self.niri.agent;
        let token = agent.next_waiter;
        agent.next_waiter += 1;
        agent.commit_waiters.push(CommitWaiter {
            token,
            surface,
            run,
        });
        let timer = Timer::from_duration(Duration::from_millis(wait_ms));
        self.niri
            .event_loop
            .insert_source(timer, move |_, _, state| {
                let waiters = &mut state.niri.agent.commit_waiters;
                if let Some(i) = waiters.iter().position(|w| w.token == token) {
                    let waiter = waiters.swap_remove(i);
                    (waiter.run)(state);
                }
                TimeoutAction::Drop
            })
            .unwrap();
    }

    /// Renders a window or the active output as tightly packed RGBA into an existing file.
    ///
    /// The scene is evaluated anew every time, but only regions that differ from the previous
    /// capture into the same file are drawn, read back and written. `reset` forgets that history;
    /// callers must set it whenever the file may not hold the previous capture.
    pub fn agent_capture(
        &mut self,
        id: Option<u64>,
        output_name: Option<&str>,
        path: &str,
        reset: bool,
        include_overlay: bool,
        next_frame: bool,
        app_ids: Option<&[String]>,
    ) -> anyhow::Result<AgentCaptured> {
        ensure!(
            matches!(self.niri.lock_state, crate::niri::LockState::Unlocked),
            "locked"
        );
        ensure!(id.is_none() || output_name.is_none(), "conflicting_targets");
        if let Some(apps) = app_ids {
            let target = self
                .agent_target(Some(id.context("missing_window")?))
                .context("stale_window")?;
            ensure!(
                target.app_id.is_some_and(|app| apps.contains(&app)),
                "out_of_scope"
            );
        }

        let niri = &mut self.niri;
        // Taken out, so that any failure below also forgets the history.
        let target = if include_overlay {
            RenderTarget::AnnotatedCapture
        } else {
            RenderTarget::ScreenCapture
        };
        let mut slot = niri.agent.captures.remove(path);
        if reset {
            if let Some(slot) = &mut slot {
                slot.forget();
            }
        }
        let mut differ_slot = niri.agent.differ.take();
        let differ = &mut differ_slot;
        if niri.agent.captures.len() >= MAX_CAPTURES {
            // A new recorder or burst of targets should displace one
            // inactive history, not force full readbacks on every window.
            if let Some(oldest) = niri
                .agent
                .captures
                .iter()
                .min_by_key(|(_, slot)| slot.pulse)
                .map(|(key, _)| key.clone())
            {
                niri.agent.captures.remove(&oldest);
            }
        }
        let result = self.backend.with_primary_renderer(|renderer| {
            if let Some(id) = id {
                let (monitor, mapped) = niri
                    .layout
                    .windows()
                    .find(|(_, m)| m.id().get() == id)
                    .context("stale_window")?;
                let scale = monitor.map_or(1., |m| m.output().current_scale().fractional_scale());
                let scale = Scale::from(scale);
                let size = mapped
                    .window
                    .geometry()
                    .size
                    .to_f64()
                    .to_physical_precise_round(scale);
                let mut elements = Vec::new();
                // Window geometry at (0, 0): pixel / scale == window-relative input coordinate.
                mapped.render(
                    renderer,
                    Point::from((0., 0.)),
                    scale,
                    1.,
                    target,
                    &mut |elem| elements.push(elem),
                );
                // Use the ordinary capture render list so privacy rules, subsurfaces
                // and popups are respected. Only a 1:1, untransformed surface can
                // bypass composition. Do not retain client textures after the read.
                let direct = match elements.as_slice() {
                    [LayoutElementRenderElement::Wayland(e)]
                        if e.geometry(scale) == Rectangle::from_size(size)
                            && e.alpha() == 1.
                            && e.transform() == Transform::Normal
                            && e.src() == Rectangle::from_size(size.to_logical(1).to_buffer(1, Transform::Normal).to_f64()) =>
                    {
                        match e.texture() {
                            WaylandSurfaceTexture::Texture(tex)
                                if !tex.is_y_inverted()
                                    && tex.size() == size.to_logical(1).to_buffer(1, Transform::Normal) =>
                            {
                                Some((e, tex))
                            }
                            _ => None,
                        }
                    }
                    _ => None,
                };
                if let Some((e, tex)) = direct {
                    let mut frame = capture_slot(slot, Some(id), size, scale, path)?;
                    let age = usize::from(frame.texture.is_none() && frame.valid);
                    frame.texture = None;
                    let (rects, _) = frame.tracker.damage_output(age, &elements)?;
                    let damage = rects
                        .and_then(|r| r.iter().copied().reduce(|a, b| a.merge(b)))
                        .unwrap_or_default();
                    if damage.is_empty() {
                        return Ok((frame, damage));
                    }
                    if matches!(e.underlying_storage(renderer), Some(UnderlyingStorage::Wayland(buf))
                        if copy_shm(buf, &frame, damage))
                    {
                        frame.history = None;
                        return Ok((frame, damage));
                    }
                    if tex.format().is_some() {
                        if let Ok(changed) = read_changes(renderer, differ, &mut frame, tex, damage) {
                            return Ok((frame, changed));
                        }
                    }
                    // Some imported images are sampleable but not framebuffer attachments.
                    return update_capture(renderer, differ, Some(frame), Some(id), size, scale, &elements, path);
                }
                update_capture(renderer, differ, slot, Some(id), size, scale, &elements, path)
            } else {
                let output = match output_name {
                    Some(name) => niri.layout.outputs().find(|o| o.name() == name),
                    None => niri.layout.active_output(),
                }.context("no output")?.clone();
                niri.update_render_elements(Some(&output));
                let size = output
                    .current_transform()
                    .transform_size(output.current_mode().unwrap().size);
                let scale = Scale::from(output.current_scale().fractional_scale());
                let elements = niri.render(renderer, &output, true, target);
                update_capture(renderer, differ, slot, None, size, scale, &elements, path)
            }
        });
        niri.agent.differ = differ_slot;
        let (mut slot, damage) = result.ok_or_else(|| anyhow!("no renderer"))??;
        slot.valid = true;
        if !next_frame {
            // The first sample anchors this stream, even if a recent
            // screenshot used the same target and shared memory slot.
            slot.pulse = Instant::now();
        }
        let captured = AgentCaptured {
            width: slot.size.w as u32,
            logical_width: (f64::from(slot.size.w) / slot.scale.x).round() as u32,
            height: slot.size.h as u32,
            damage_y: damage.loc.y as u32,
            damage_height: damage.size.h as u32,
            guarded: false,
            revision: None,
        };
        niri.agent.captures.insert(path.to_owned(), slot);
        Ok(captured)
    }
}

/// Reuse the sealed mapping and damage history only for an identical target.
fn capture_slot(
    slot: Option<CaptureSlot>,
    window: Option<u64>,
    size: Size<i32, Physical>,
    scale: Scale<f64>,
    path: &str,
) -> anyhow::Result<CaptureSlot> {
    let slot = match slot {
        Some(slot) if slot.window == window && slot.size == size && slot.scale == scale => slot,
        slot => {
            // The pages of a file that is still the same one need not be mapped and faulted again.
            let same = std::fs::metadata(path).ok().map(|m| file_id(&m));
            let pixels = match slot.map(|s| s.pixels) {
                Some(pixels) if Some(pixels.file) == same => pixels,
                _ => SealedMap::new(path)?,
            };
            CaptureSlot {
                window,
                size,
                scale,
                texture: None,
                valid: false,
                pulse: Instant::now(),
                tracker: OutputDamageTracker::new(size, scale, Transform::Normal),
                history: None,
                skip: 0,
                pixels,
            }
        }
    };
    ensure!(
        size.w as usize * size.h as usize * 4 <= slot.pixels.len,
        "frame_too_large"
    );

    Ok(slot)
}

/// Brings the file at `path` up to date with `elements` (front to back) and returns the changed region.
#[allow(clippy::too_many_arguments)]
fn update_capture<E: RenderElement<GlesRenderer>>(
    renderer: &mut GlesRenderer,
    differ: &mut Option<Differ>,
    slot: Option<CaptureSlot>,
    window: Option<u64>,
    size: Size<i32, Physical>,
    scale: Scale<f64>,
    elements: &[E],
    path: &str,
) -> anyhow::Result<(CaptureSlot, Rectangle<i32, Physical>)> {
    let mut slot = capture_slot(slot, window, size, scale, path)?;
    let age = usize::from(slot.texture.is_some());
    if slot.texture.is_none() {
        slot.texture = Some(renderer.create_buffer(
            Fourcc::Abgr8888,
            size.to_logical(1).to_buffer(1, Transform::Normal),
        )?);
    }
    let mut target = renderer.bind(slot.texture.as_mut().unwrap())?;
    let damage = slot
        .tracker
        .render_output(renderer, &mut target, age, elements, Color32F::TRANSPARENT)
        .map_err(|err| anyhow!("error rendering: {err:?}"))?
        .damage
        .and_then(|rects| rects.iter().copied().reduce(|a, b| a.merge(b)))
        .unwrap_or_default();
    drop(target);
    if damage.is_empty() {
        return Ok((slot, damage));
    }
    let texture = slot.texture.clone().unwrap();
    let changed = read_changes(renderer, differ, &mut slot, &texture, damage)?;
    Ok((slot, changed))
}

impl CaptureSlot {
    /// The file may no longer hold what was written to it: write every pixel next time.
    fn forget(&mut self) {
        self.window = None;
        self.size = Size::default();
    }
}

/// Side of the square tiles that are compared.
const TILE: i32 = 16;
/// Changed tiles that fit the result buffer. With more, the whole region is read back instead.
const MAX_TILES: usize = 384;
/// Tiles fetched along with the count. More need a second round trip.
const FIRST_TILES: usize = 16;
const TILE_BYTES: usize = (TILE * TILE * 4) as usize;
const DIFF_HEADER: usize = 16 + MAX_TILES * 4;
/// Regions of up to this many pixels are as fast to read as to compare.
const SMALL_REGION: i32 = 128 * 128;

/// Finds changed tiles on the GPU and packs them together.
///
/// Many clients report their whole buffer as damaged on every frame (Mesa does so for any EGL client
/// on drivers without buffer age), while only a small part of it really changed. Comparing on the
/// GPU avoids transferring and encoding all the rest.
struct Differ {
    context: ContextId<GlesTexture>,
    program: u32,
    base: i32,
    reset: i32,
    sampler: u32,
    buffer: u32,
    // One RGBA8 buffer per slot. The weak owner lets us collect evicted
    // buffers only while the context that allocated them is current.
    histories: Vec<(Weak<u32>, u32)>,
}

const DIFF_SHADER: &str = r#"#version 310 es
precision highp float;
precision highp int;
precision highp sampler2D;
// A 64-lane group compares a 16x16 tile. Each lane keeps four
// vertically separated samples so adjacent lanes read adjacent pixels.
layout(local_size_x = 16, local_size_y = 4) in;
layout(binding = 0) uniform sampler2D now;
layout(std430, binding = 1) buffer Previous { uint pixels[]; };
uniform bool reset;
layout(std430, binding = 0) buffer Result { uint count; uint pad[3]; uint tile[384]; uint data[]; };
uniform ivec2 base;
shared uint changed;
shared uint slot;
void main() {
    ivec2 at = (ivec2(gl_WorkGroupID.xy) + base) * 16 + ivec2(gl_LocalInvocationID.xy);
    ivec2 size = textureSize(now, 0);
    uvec4 colors = uvec4(0u);
    bool dirty = false;
    for (int i = 0; i < 4; i++, at.y += 4) {
        if (all(lessThan(at, size))) {
            int p = at.y * size.x + at.x;
            colors[i] = packUnorm4x8(texelFetch(now, at, 0));
            if (p < pixels.length() && (reset || pixels[p] != colors[i])) {
                pixels[p] = colors[i];
                dirty = true;
            }
        }
    }
    if (reset) return;
    if (gl_LocalInvocationIndex == 0u) { changed = 0u; slot = 384u; }
    barrier();
    if (dirty) atomicOr(changed, 1u);
    barrier();
    if (gl_LocalInvocationIndex == 0u && changed != 0u) {
        slot = atomicAdd(count, 1u);
        if (slot < 384u) {
            uvec2 id = gl_WorkGroupID.xy + uvec2(base);
            tile[slot] = id.x | id.y << 16;
        }
    }
    barrier();
    if (slot < 384u) {
        for (uint i = 0u; i < 4u; i++)
            data[slot * 256u + i * 64u + gl_LocalInvocationIndex] = colors[i];
    }
}
"#;

impl Differ {
    fn new(renderer: &mut GlesRenderer) -> anyhow::Result<Self> {
        let context = renderer.context_id();
        // SAFETY: plain object creation; the objects live as long as the context.
        let (program, base, reset, sampler, buffer) = renderer.with_context(|gl| unsafe {
            let shader = gl.CreateShader(ffi::COMPUTE_SHADER);
            let len = DIFF_SHADER.len() as i32;
            gl.ShaderSource(shader, 1, &DIFF_SHADER.as_ptr().cast(), &len);
            gl.CompileShader(shader);
            let program = gl.CreateProgram();
            gl.AttachShader(program, shader);
            gl.LinkProgram(program);
            gl.DeleteShader(shader);
            let mut linked = 0;
            gl.GetProgramiv(program, ffi::LINK_STATUS, &mut linked);
            if linked == 0 {
                gl.DeleteProgram(program);
                return Err(anyhow!("compute shaders are not available"));
            }
            let base = gl.GetUniformLocation(program, c"base".as_ptr());
            let reset = gl.GetUniformLocation(program, c"reset".as_ptr());
            // A sampler overrides filtering without mutating imported client textures.
            let mut sampler = 0;
            gl.GenSamplers(1, &mut sampler);
            gl.SamplerParameteri(sampler, ffi::TEXTURE_MIN_FILTER, ffi::NEAREST as i32);
            gl.SamplerParameteri(sampler, ffi::TEXTURE_MAG_FILTER, ffi::NEAREST as i32);
            let mut buffer = 0;
            gl.GenBuffers(1, &mut buffer);
            gl.BindBuffer(ffi::SHADER_STORAGE_BUFFER, buffer);
            let size = (DIFF_HEADER + MAX_TILES * TILE_BYTES) as isize;
            let usage = ffi::DYNAMIC_READ;
            gl.BufferData(ffi::SHADER_STORAGE_BUFFER, size, std::ptr::null(), usage);
            gl.BindBuffer(ffi::SHADER_STORAGE_BUFFER, 0);
            if gl.GetError() != ffi::NO_ERROR {
                gl.DeleteProgram(program);
                gl.DeleteSamplers(1, &sampler);
                gl.DeleteBuffers(1, &buffer);
                return Err(anyhow!("cannot set up comparison shader"));
            }
            Ok((program, base, reset, sampler, buffer))
        })??;
        Ok(Self {
            context,
            program,
            base,
            reset,
            sampler,
            buffer,
            histories: Vec::new(),
        })
    }

    fn history(
        &mut self,
        renderer: &mut GlesRenderer,
        size: Size<i32, Physical>,
    ) -> anyhow::Result<Rc<u32>> {
        // SAFETY: all these names belong to this context. No live slot can
        // still reference a buffer whose last strong reference is gone.
        let name = renderer.with_context(|gl| unsafe {
            self.histories.retain(|(owner, name)| {
                if owner.strong_count() > 0 {
                    return true;
                }
                gl.DeleteBuffers(1, name);
                false
            });
            let mut name = 0;
            gl.GenBuffers(1, &mut name);
            let target = ffi::SHADER_STORAGE_BUFFER;
            gl.BindBuffer(target, name);
            let bytes = size.w as isize * size.h as isize * 4;
            gl.BufferData(target, bytes, std::ptr::null(), ffi::DYNAMIC_COPY);
            gl.BindBuffer(target, 0);
            if gl.GetError() != ffi::NO_ERROR {
                gl.DeleteBuffers(1, &name);
                return Err(anyhow!("cannot allocate comparison history"));
            }
            Ok(name)
        })??;
        let buffer = Rc::new(name);
        self.histories.push((Rc::downgrade(&buffer), name));
        Ok(buffer)
    }
}

/// Copies what changed within `damage` of `texture` to the mapped file.
fn read_changes(
    renderer: &mut GlesRenderer,
    differ: &mut Option<Differ>,
    slot: &mut CaptureSlot,
    texture: &GlesTexture,
    damage: Rectangle<i32, Physical>,
) -> anyhow::Result<Rectangle<i32, Physical>> {
    // Avoid allocating an entire history just for a small region. Once
    // allocated, keep it current even across tiny cursor/caret changes.
    let previous = slot.history.take();
    if slot.skip > 0 || (previous.is_none() && damage.size.w * damage.size.h <= SMALL_REGION) {
        slot.skip = slot.skip.saturating_sub(1);
        read_pixels(renderer, slot, texture, damage)?;
        return Ok(damage);
    }
    let context = renderer.context_id();
    if differ.as_ref().is_none_or(|d| d.context != context) {
        *differ = Differ::new(renderer).ok();
    }
    if let Some(differ) = differ {
        let previous = previous.filter(|buffer| {
            let owner = Rc::downgrade(buffer);
            differ.histories.iter().any(|(weak, _)| weak.ptr_eq(&owner))
        });
        let reset = previous.is_none();
        if let Some(history) = previous.or_else(|| differ.history(renderer, slot.size).ok()) {
            match copy_changed_tiles(renderer, differ, slot, texture, *history, reset, damage) {
                Ok(Some(changed)) => {
                    slot.history = Some(history);
                    return Ok(changed);
                }
                // Reset and tile overflow both complete every history
                // write. Only the packed transfer is incomplete. Read the
                // damage directly once, then resume comparison immediately.
                Ok(None) => slot.history = Some(history),
                Err(_) => slot.skip = 8,
            }
        }
    }
    read_pixels(renderer, slot, texture, damage)?;
    Ok(damage)
}

/// Compares and updates history in one dispatch. Each invocation owns four pixels. Returns the rows and
/// columns they span, or `None` if there are too many of them.
fn copy_changed_tiles(
    renderer: &mut GlesRenderer,
    differ: &Differ,
    slot: &CaptureSlot,
    now: &GlesTexture,
    history: u32,
    reset: bool,
    damage: Rectangle<i32, Physical>,
) -> anyhow::Result<Option<Rectangle<i32, Physical>>> {
    let bounds = Rectangle::from_size(slot.size);
    ensure!(bounds.contains_rect(damage), "damage outside frame");
    let damage = if reset { bounds } else { damage };
    let (x0, y0) = (damage.loc.x / TILE, damage.loc.y / TILE);
    let columns = (damage.loc.x + damage.size.w + TILE - 1) / TILE - x0;
    let rows = (damage.loc.y + damage.size.h + TILE - 1) / TILE - y0;
    let (width, height) = (slot.size.w as usize, slot.size.h as usize);
    let tile_size = TILE as usize;

    // SAFETY: the buffer holds MAX_TILES tiles, and each is clipped to the frame, which fits in the
    // mapped file. Buffer mappings are checked, and only read within the mapped range.
    renderer.with_context(|gl| unsafe {
        gl.GetError(); // clear errors
        gl.UseProgram(differ.program);
        gl.Uniform2i(differ.base, x0, y0);
        gl.Uniform1i(differ.reset, i32::from(reset));
        gl.ActiveTexture(ffi::TEXTURE0);
        gl.BindTexture(ffi::TEXTURE_2D, now.tex_id());
        gl.BindSampler(0, differ.sampler);
        let target = ffi::SHADER_STORAGE_BUFFER;
        gl.BindBufferBase(target, 1, history);
        gl.BindBuffer(target, differ.buffer);
        gl.BufferSubData(target, 0, 4, (&0u32 as *const u32).cast());
        gl.BindBufferBase(target, 0, differ.buffer);
        gl.DispatchCompute(columns as u32, rows as u32, 1);
        gl.MemoryBarrier(ffi::BUFFER_UPDATE_BARRIER_BIT | ffi::SHADER_STORAGE_BARRIER_BIT);
        gl.BindSampler(0, 0);
        gl.BindTexture(ffi::TEXTURE_2D, 0);
        gl.UseProgram(0);
        gl.BindBufferBase(target, 1, 0);
        gl.BindBufferBase(target, 0, 0);
        if reset {
            ensure!(
                gl.GetError() == ffi::NO_ERROR,
                "initializing comparison history"
            );
            return Ok(None);
        }
        gl.BindBuffer(target, differ.buffer);

        // The first and last row and column that changed, end exclusive.
        let mut span = (width, height, 0, 0);
        let mut copy = |tiles: *const u32, data: *const u8, n: usize| {
            for i in 0..n {
                let id = tiles.add(i).read_unaligned();
                let (x, y) = (
                    (id & 0xffff) as usize * tile_size,
                    (id >> 16) as usize * tile_size,
                );
                if x >= width || y >= height {
                    continue;
                }
                let (w, h) = (tile_size.min(width - x), tile_size.min(height - y));
                for row in 0..h {
                    std::ptr::copy_nonoverlapping(
                        data.add(i * TILE_BYTES + row * tile_size * 4),
                        slot.pixels
                            .ptr
                            .cast::<u8>()
                            .add(((y + row) * width + x) * 4),
                        w * 4,
                    );
                }
                span = (
                    span.0.min(x),
                    span.1.min(y),
                    span.2.max(x + w),
                    span.3.max(y + h),
                );
            }
        };
        let mut count = None;
        let first = (DIFF_HEADER + FIRST_TILES * TILE_BYTES) as isize;
        let head = gl
            .MapBufferRange(target, 0, first, ffi::MAP_READ_BIT)
            .cast::<u8>();
        // Kept for the second part, since the first is unmapped by then.
        let mut ids = [0u32; MAX_TILES];
        if !head.is_null() {
            let n = head.cast::<u32>().read() as usize;
            if n <= MAX_TILES {
                let source = head.add(16).cast::<u32>();
                std::ptr::copy_nonoverlapping(source, ids.as_mut_ptr(), n);
                copy(ids.as_ptr(), head.add(DIFF_HEADER), n.min(FIRST_TILES));
            }
            count = Some(n);
            if gl.UnmapBuffer(target) == ffi::FALSE {
                count = None;
            }
        }
        if let Some(n @ FIRST_TILES..=MAX_TILES) = count {
            let more = n - FIRST_TILES;
            if more > 0 {
                let len = (more * TILE_BYTES) as isize;
                let rest = gl.MapBufferRange(target, first, len, ffi::MAP_READ_BIT);
                if rest.is_null() {
                    count = None;
                } else {
                    copy(ids.as_ptr().add(FIRST_TILES), rest.cast(), more);
                    if gl.UnmapBuffer(target) == ffi::FALSE {
                        count = None;
                    }
                }
            }
        }
        gl.BindBuffer(target, 0);
        let error = gl.GetError();
        ensure!(
            error == ffi::NO_ERROR,
            "comparing frames: GL error {error:#x}"
        );
        let count = count.context("cannot map the comparison result")?;
        if count > MAX_TILES {
            return Ok(None);
        }
        let (x0, y0, x1, y1) = span;
        Ok(Some(if count == 0 {
            Rectangle::default()
        } else {
            Rectangle::new(
                Point::from((x0 as i32, y0 as i32)),
                Size::from(((x1 - x0) as i32, (y1 - y0) as i32)),
            )
        }))
    })?
}

/// Read a retained wl_shm surface while Smithay holds its buffer. Keep raw
/// pointers here: a client mapping is not an immutable Rust byte slice.
fn copy_shm(
    buffer: &smithay::reexports::wayland_server::protocol::wl_buffer::WlBuffer,
    slot: &CaptureSlot,
    region: Rectangle<i32, Physical>,
) -> bool {
    use smithay::reexports::wayland_server::protocol::wl_shm::Format;
    use smithay::wayland::shm::with_buffer_contents;
    if !Rectangle::from_size(slot.size).contains_rect(region) {
        return false;
    }
    with_buffer_contents(buffer, |ptr, len, data| {
        let w = slot.size.w as usize;
        let h = slot.size.h as usize;
        let alpha = match data.format {
            Format::Argb8888 => 0,
            Format::Xrgb8888 => 0xff000000,
            _ => return false,
        };
        if data.width != slot.size.w
            || data.height != slot.size.h
            || data.stride < slot.size.w * 4
            || data.offset < 0
            || data.offset as usize + (h - 1) * data.stride as usize + w * 4 > len
        {
            return false;
        }
        // SAFETY: the source rows fit in the pool and the destination region
        // in the size-checked mapping. The pool offset need not be aligned.
        unsafe {
            for y in region.loc.y as usize..(region.loc.y + region.size.h) as usize {
                let src = ptr
                    .add(data.offset as usize + y * data.stride as usize)
                    .cast::<u32>();
                let dst = slot.pixels.ptr.cast::<u32>().add(y * w);
                for x in region.loc.x as usize..(region.loc.x + region.size.w) as usize {
                    let p = src.add(x).read_unaligned();
                    dst.add(x)
                        .write((p & 0xff00ff00) | ((p & 0xff) << 16) | ((p >> 16) & 0xff) | alpha);
                }
            }
        }
        true
    })
    .unwrap_or(false)
}

/// Reads one region of the slot's texture straight to its place in the mapped file. Going through a
/// pixel buffer object, as smithay's `ExportMem` does, copies everything twice more.
fn read_pixels(
    renderer: &mut GlesRenderer,
    slot: &CaptureSlot,
    texture: &GlesTexture,
    region: Rectangle<i32, Physical>,
) -> anyhow::Result<()> {
    let bounds = Rectangle::from_size(slot.size);
    ensure!(bounds.contains_rect(region), "damage outside frame");
    let offset = (region.loc.y as usize * slot.size.w as usize + region.loc.x as usize) * 4;
    // SAFETY: the region lies within the frame, which the caller checked to fit in the mapping.
    let error = renderer.with_context(|gl| unsafe {
        let mut fbo = 0;
        gl.GetError(); // clear errors
        gl.GenFramebuffers(1, &mut fbo);
        gl.BindFramebuffer(ffi::READ_FRAMEBUFFER, fbo);
        gl.FramebufferTexture2D(
            ffi::READ_FRAMEBUFFER,
            ffi::COLOR_ATTACHMENT0,
            ffi::TEXTURE_2D,
            texture.tex_id(),
            0,
        );
        gl.ReadBuffer(ffi::COLOR_ATTACHMENT0);
        gl.PixelStorei(ffi::PACK_ROW_LENGTH, slot.size.w);
        gl.ReadPixels(
            region.loc.x,
            region.loc.y,
            region.size.w,
            region.size.h,
            ffi::RGBA,
            ffi::UNSIGNED_BYTE,
            slot.pixels.ptr.byte_add(offset),
        );
        gl.PixelStorei(ffi::PACK_ROW_LENGTH, 0);
        gl.BindFramebuffer(ffi::READ_FRAMEBUFFER, 0);
        gl.DeleteFramebuffers(1, &fbo);
        gl.GetError()
    })?;
    ensure!(
        error == ffi::NO_ERROR,
        "reading pixels: GL error {error:#x}"
    );
    Ok(())
}

/// Implements the device interface of a selection protocol so that `SetSelection` is refused while
/// the client is fenced; everything else goes to smithay.
macro_rules! fenced_device {
    ($device:ty, $request:path, $data:ty, $delegate:ty) => {
        impl Dispatch<$device, $data> for State {
            fn request(
                state: &mut Self,
                client: &Client,
                resource: &$device,
                request: <$device as Resource>::Request,
                data: &$data,
                dh: &DisplayHandle,
                data_init: &mut DataInit<'_, Self>,
            ) {
                if let $request { source, .. } = &request {
                    if state.niri.agent.is_selection_fenced(client) {
                        // Cancelling a primary selection also deselects the text in GTK.
                        // Leave that source private to the client.
                        let _ = source;
                        return;
                    }
                }
                <$delegate as Dispatch<$device, $data, Self>>::request(
                    state, client, resource, request, data, dh, data_init,
                );
            }

            fn destroyed(state: &mut Self, client: ClientId, resource: &$device, data: &$data) {
                <$delegate as Dispatch<$device, $data, Self>>::destroyed(
                    state, client, resource, data,
                );
            }
        }
    };
}

/// `smithay::delegate_data_device!` and `delegate_primary_selection!`, but fenced.
mod selection {
    use smithay::input::dnd::Source;
    use smithay::reexports::wayland_protocols::wp::primary_selection::zv1::server::{
        zwp_primary_selection_device_manager_v1::ZwpPrimarySelectionDeviceManagerV1,
        zwp_primary_selection_device_v1::{self, ZwpPrimarySelectionDeviceV1},
        zwp_primary_selection_source_v1::ZwpPrimarySelectionSourceV1,
    };
    use smithay::reexports::wayland_server::backend::ClientId;
    use smithay::reexports::wayland_server::protocol::wl_data_device::{self, WlDataDevice};
    use smithay::reexports::wayland_server::protocol::wl_data_device_manager::WlDataDeviceManager;
    use smithay::reexports::wayland_server::protocol::wl_data_offer::{self, WlDataOffer};
    use smithay::reexports::wayland_server::protocol::wl_data_source::WlDataSource;
    use smithay::reexports::wayland_server::{
        delegate_dispatch, delegate_global_dispatch, Client, DataInit, Dispatch, DisplayHandle,
        Resource,
    };
    use smithay::wayland::selection::data_device::{
        DataDeviceState, DataDeviceUserData, DataSourceUserData,
    };
    use smithay::wayland::selection::primary_selection::{
        PrimaryDeviceManagerGlobalData, PrimaryDeviceUserData, PrimarySelectionState,
        PrimarySourceUserData,
    };

    use crate::niri::State;

    // Never set ordinary Smithay clipboard focus on the agent seat. Its
    // automatic offers would bypass scope checks. GTK may read the default
    // seat, so issue the same guarded offer on both devices instead.
    struct AgentOffer(WlDataSource, u64);

    impl super::AgentState {
        fn reader(&self, client: &Client) -> Option<u64> {
            let target = self.recipient.as_ref()?;
            let origin = self.origin.as_ref()?;
            if !target.live()
                || !origin.live()
                || target.client != client.id()
                || !self.is_selection_fenced(client)
            {
                return None;
            }
            (origin.owns(&target.broker, Some(target.owner))
                || target
                    .apps
                    .as_ref()
                    .is_none_or(|apps| origin.app.as_ref().is_some_and(|app| apps.contains(app))))
            .then_some(target.owner)
        }
    }

    impl State {
        // A data-control client (e.g. wl-paste --seat niri-agent) reads
        // via Smithay's compositor selection. The unique Arc is an opaque
        // identity, never clipboard bytes. An old offer cannot read a new source.
        pub(crate) fn agent_send_selection(
            &self,
            ticket: &std::sync::Arc<[u8]>,
            mime: &str,
            fd: std::os::fd::OwnedFd,
        ) {
            let agent = &self.niri.agent;
            if std::sync::Arc::ptr_eq(ticket, &agent.ticket)
                && agent.origin.as_ref().is_some_and(|s| s.live())
                && matches!(self.niri.lock_state, crate::niri::LockState::Unlocked)
            {
                if let Some(source) = agent.copied.as_ref().filter(|s| s.is_alive()) {
                    if source
                        .metadata()
                        .is_some_and(|m| m.mime_types.iter().any(|t| t == mime))
                    {
                        Source::send(source, mime, fd);
                    }
                }
            }
        }

        pub(crate) fn agent_selection_focus(&self, client: Option<Client>) {
            let dh = &self.niri.display_handle;
            let agent = &self.niri.agent;
            let (Some(client), Some(source)) = (client, &agent.copied) else {
                return;
            };
            let Some(owner) = agent.reader(&client) else {
                return;
            };
            if !matches!(self.niri.lock_state, crate::niri::LockState::Unlocked)
                || !source.is_alive()
                || source.client().as_ref() == Some(&client)
            {
                return;
            }
            let Some(metadata) = source.metadata() else {
                return;
            };
            for id in agent.devices.keys() {
                if dh.get_client(id.clone()).ok().as_ref() != Some(&client) {
                    continue;
                }
                let Ok(device) = WlDataDevice::from_id(dh, id.clone()) else {
                    continue;
                };
                let Ok(offer) = client.create_resource::<WlDataOffer, _, State>(
                    dh,
                    device.version(),
                    AgentOffer(source.clone(), owner),
                ) else {
                    continue;
                };
                device.data_offer(&offer);
                for mime in &metadata.mime_types {
                    offer.offer(mime.clone());
                }
                device.selection(Some(&offer));
            }
        }
    }

    impl Dispatch<WlDataOffer, AgentOffer> for State {
        fn request(
            state: &mut Self,
            client: &Client,
            resource: &WlDataOffer,
            request: wl_data_offer::Request,
            offer: &AgentOffer,
            _: &DisplayHandle,
            _: &mut DataInit<'_, Self>,
        ) {
            let wl_data_offer::Request::Receive { mime_type, fd } = request else {
                return;
            };
            let agent = &state.niri.agent;
            if !matches!(state.niri.lock_state, crate::niri::LockState::Unlocked)
                || agent.reader(client) != Some(offer.1)
                || agent.copied.as_ref() != Some(&offer.0)
                || !offer.0.is_alive()
                || !offer
                    .0
                    .metadata()
                    .is_some_and(|meta| meta.mime_types.contains(&mime_type))
                || !agent
                    .seat
                    .get_keyboard()
                    .unwrap()
                    .client_of_object_has_focus(&resource.id())
            {
                return;
            }
            // The source may have no agent data device. Forward the fd
            // only after revalidating its identity, MIME, scope and focus.
            Source::send(&offer.0, &mime_type, fd);
        }
    }

    delegate_global_dispatch!(State: [WlDataDeviceManager: ()] => DataDeviceState);
    impl Dispatch<WlDataDeviceManager, ()> for State {
        fn request(
            state: &mut Self,
            client: &Client,
            resource: &WlDataDeviceManager,
            request: <WlDataDeviceManager as Resource>::Request,
            data: &(),
            dh: &DisplayHandle,
            init: &mut DataInit<'_, Self>,
        ) {
            use smithay::reexports::wayland_server::protocol::wl_data_device_manager::Request;
            if let Request::GetDataDevice { seat, .. } = &request {
                let agent = smithay::input::Seat::<State>::from_resource(seat)
                    .is_some_and(|s| s == state.niri.agent.seat);
                // The backend has registered this request's new object, but
                // New<T> doesn't expose its ID. All earlier binds are known.
                let _ = dh.backend_handle().with_all_objects_for(client.id(), |id| {
                    if id.interface().name == WlDataDevice::interface().name {
                        state.niri.agent.devices.entry(id).or_insert(agent);
                    }
                });
            }
            <DataDeviceState as Dispatch<_, _, Self>>::request(
                state, client, resource, request, data, dh, init,
            );
        }
    }
    delegate_dispatch!(State: [WlDataSource: DataSourceUserData] => DataDeviceState);
    impl Dispatch<WlDataDevice, DataDeviceUserData> for State {
        fn request(
            state: &mut Self,
            client: &Client,
            resource: &WlDataDevice,
            request: wl_data_device::Request,
            data: &DataDeviceUserData,
            dh: &DisplayHandle,
            init: &mut DataInit<'_, Self>,
        ) {
            if let wl_data_device::Request::SetSelection { source, .. } = &request {
                if !state.niri.agent.is_selection_fenced(client) {
                    if state.niri.agent.devices.get(&resource.id()) == Some(&true) {
                        return;
                    }
                    return <DataDeviceState as Dispatch<_, _, Self>>::request(
                        state, client, resource, request, data, dh, init,
                    );
                }
                // Never delegate a fenced set_selection to the physical seat.
                // Keep the source resource itself, even when there is no
                // agent wl_data_device. MIME offers are created above.
                if !state
                    .niri
                    .agent
                    .seat
                    .get_keyboard()
                    .unwrap()
                    .client_of_object_has_focus(&resource.id())
                {
                    return;
                }
                let Some(writer) = state
                    .niri
                    .agent
                    .recipient
                    .as_ref()
                    .filter(|s| s.client == client.id() && s.live())
                else {
                    return;
                };
                state.niri.agent.origin = source.as_ref().map(|_| writer.clone());
                if let Some(old) = state.niri.agent.copied.take() {
                    if old.is_alive() && Some(&old) != source.as_ref() {
                        old.cancelled();
                    }
                }
                state.niri.agent.copied = source.clone();
                let agent = &mut state.niri.agent;
                if let Some(meta) = source.as_ref().and_then(|s| s.metadata()) {
                    agent.ticket = std::sync::Arc::from([0u8]);
                    smithay::wayland::selection::data_device::set_data_device_selection(
                        dh,
                        &agent.seat,
                        meta.mime_types,
                        agent.ticket.clone(),
                    );
                } else {
                    smithay::wayland::selection::data_device::clear_data_device_selection(
                        dh,
                        &agent.seat,
                    );
                }
                // A toolkit may clear its previous selection before it
                // publishes the new source. Keep focus until the latter.
                if !state
                    .niri
                    .agent
                    .copied
                    .as_ref()
                    .is_some_and(|s| s.is_alive())
                {
                    return;
                }
                state.agent_acknowledge(super::InputAck::Selection(client.id()));
                return;
            }
            <DataDeviceState as Dispatch<_, _, Self>>::request(
                state, client, resource, request, data, dh, init,
            );
        }

        fn destroyed(
            state: &mut Self,
            client: ClientId,
            resource: &WlDataDevice,
            data: &DataDeviceUserData,
        ) {
            state.niri.agent.devices.remove(&resource.id());
            <DataDeviceState as Dispatch<_, _, Self>>::destroyed(state, client, resource, data);
        }
    }

    delegate_global_dispatch!(
        State: [ZwpPrimarySelectionDeviceManagerV1: PrimaryDeviceManagerGlobalData]
            => PrimarySelectionState
    );
    delegate_dispatch!(State: [ZwpPrimarySelectionDeviceManagerV1: ()] => PrimarySelectionState);
    delegate_dispatch!(
        State: [ZwpPrimarySelectionSourceV1: PrimarySourceUserData] => PrimarySelectionState
    );
    fenced_device!(
        ZwpPrimarySelectionDeviceV1,
        zwp_primary_selection_device_v1::Request::SetSelection,
        PrimaryDeviceUserData,
        PrimarySelectionState
    );
}
