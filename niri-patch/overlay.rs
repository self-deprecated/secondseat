//! Window-local display annotations. These are render elements only. No surfaces,
//! seat state, frame callbacks to clients or input regions are created here.

use std::cell::Cell;
use std::f64::consts::{FRAC_PI_2, PI, TAU};
use std::io::Write;
use std::os::unix::net::UnixStream;
use std::rc::Weak;
use std::time::{Duration, Instant};

use niri_ipc::{AgentMark, AgentOverlay};
use pangocairo::cairo::{self, Context, ImageSurface, LinearGradient, RecordingSurface};
use pangocairo::pango::{self, FontDescription};
use smithay::backend::allocator::Fourcc;
use smithay::backend::renderer::element::Kind;
use smithay::backend::renderer::gles::{GlesRenderer, GlesTexture};
use smithay::reexports::calloop::timer::{TimeoutAction, Timer};
use smithay::utils::{Logical, Point, Rectangle, Scale, Size, Transform};

use crate::layout::{LayoutElement as _, LayoutElementRenderElement};
use crate::niri::{LockState, State};
use crate::render_helpers::primary_gpu_texture::PrimaryGpuTextureRenderElement;
use crate::render_helpers::renderer::NiriRenderer;
use crate::render_helpers::texture::{TextureBuffer, TextureRenderElement};
use crate::utils::with_toplevel_role;

type Pos = [f64; 2];
type Rect = [f64; 4];
type Rgb = [u8; 3];
type WindowSize = Size<i32, Logical>;
const ACCENT: Rgb = [137, 112, 255];
const RIM: Rgb = [83, 73, 123];
const MINT: Rgb = [95, 243, 193];
const AMBER: Rgb = [255, 190, 81];
const ROSE: Rgb = [255, 119, 152];
const RIPPLE_MS: f64 = 510.;
const MAX_TAGS: usize = 16;

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Plane {
    Consent,
    Status,
    Marks,
    Cursor,
    Note,
    Highlight,
    Spotlight,
}

#[derive(Default, Debug)]
pub struct Scene {
    // Point-out replaces the three unnamed guidance layers atomically.
    layers: Vec<Layer>,
    cleared: bool,
    view: Option<Rect>,
}

#[derive(Debug)]
struct Layer {
    client: Weak<UnixStream>,
    owner: Option<u64>,
    tag: Option<String>,
    start: Instant,
    expires: Instant,
    art: Art,
    cached: Option<Sprite>,
}

#[derive(Clone, Copy, PartialEq, Debug)]
enum Pause {
    // An explicit paused label keeps its own text.
    Label,
    Human,
}

#[derive(Debug)]
enum Art {
    Marks(Vec<(Rect, bool)>),
    Consent {
        bounds: Rect,
        tint: Rgb,
        prompt: String,
        reply: Decision,
        shown: Option<Instant>,
        buttons: Cell<[Rect; 2]>,
        pointer: Option<Pos>,
    },
    Status {
        text: String,
        tint: Rgb,
        period: f64,
        pause_on_takeover: bool,
        automatic: bool,
        paused: Option<Pause>,
        waiting: bool,
        buttons: Option<Cell<[Rect; 2]>>,
        pointer: Option<Pos>,
    },
    Spotlight {
        bounds: Rect,
        color: Rgb,
        note: Option<String>,
        guided: bool,
    },
    Cursor {
        from: Pos,
        to: Pos,
        duration: f64,
        ripple: bool,
        trail: bool,
        precision: bool,
        scroll: Option<Pos>,
        aperture: Option<Rect>,
        label: Option<String>,
    },
    Box {
        bounds: Rect,
        color: Rgb,
        label: Option<String>,
    },
    Note {
        at: Pos,
        avoid: Pos,
        neighbors: Vec<Rect>,
        number: Option<usize>,
        text: String,
    },
}

// Only the dedicated IPC channel that requested a card receives its answer.
// Removing the layer for any other reason (including lock or unmap) cancels it.
#[derive(Debug)]
struct Decision(Option<Weak<UnixStream>>);

impl Decision {
    fn answer(&mut self, answer: &[u8]) {
        if let Some(stream) = self.0.take().and_then(|s| s.upgrade()) {
            let _ = (&*stream).write_all(answer);
        }
    }
}

impl Drop for Decision {
    fn drop(&mut self) {
        self.answer(b"cancelled\n");
    }
}

impl Art {
    fn plane(&self) -> Plane {
        match self {
            Self::Marks(_) => Plane::Marks,
            Self::Consent { .. } => Plane::Consent,
            Self::Cursor { .. } => Plane::Cursor,
            Self::Status { .. } => Plane::Status,
            Self::Note { .. } => Plane::Note,
            Self::Box { .. } => Plane::Highlight,
            Self::Spotlight { .. } => Plane::Spotlight,
        }
    }

    fn animating(&self, ms: f64) -> bool {
        match self {
            Self::Cursor {
                duration, ripple, ..
            } => ms < duration + if *ripple { RIPPLE_MS } else { 0. },
            Self::Status { period, .. } => *period > 0.,
            _ => false,
        }
    }
}

fn glide(from: Pos, to: Pos, ms: f64, duration: f64, size: Pos, straight: bool) -> Pos {
    let t = if duration == 0. {
        1.
    } else {
        (ms / duration).clamp(0., 1.)
    };
    let f = t * t * (3. - 2. * t);
    // A quadratic arc stays in the window if its control point does.
    // The pressed part of a drag follows the actual straight input path.
    let dx = to[0] - from[0];
    let dy = to[1] - from[1];
    let bend = if straight {
        0.
    } else {
        (80. / dx.hypot(dy)).min(0.19)
    };
    std::array::from_fn(|i| {
        let middle = (from[i] + to[i]) * 0.5;
        let control = (middle + [dy, -dx][i] * bend).clamp(0., size[i]);
        from[i] + (to[i] - from[i]) * f + 2. * f * (1. - f) * (control - middle)
    })
}

// The exact semantic hotspot can fade once the outline identifies the
// control. Keep the arrow body just outside the text. Subsequent gestures
// start at this rendered tip, even if they interrupt a glide in progress.
fn pointer_tip(to: Pos, size: Pos, precision: bool) -> Pos {
    if !precision {
        return to;
    }
    std::array::from_fn(|i| to[i] + if to[i] + 46. >= size[i] { -14. } else { 14. })
}

impl Layer {
    fn elapsed(&self, now: Instant) -> f64 {
        now.saturating_duration_since(self.start).as_secs_f64() * 1000.
    }
}

fn inside_pill([x, y, w, h]: Rect, [px, py]: Pos) -> bool {
    if h <= 0. || w < h {
        return false;
    }
    let r = h / 2.;
    let dx = px - px.clamp(x + r, x + w - r);
    let dy = py - y - r;
    dx * dx + dy * dy < r * r
}

impl State {
    pub fn agent_prompt_focused(&self) -> bool {
        let niri = &self.niri;
        if !matches!(niri.lock_state, LockState::Unlocked) || niri.agent.overlay_timer.is_none() {
            return false;
        }
        let Some(mapped) = niri.layout.focus() else {
            return false;
        };
        if !mapped
            .agent_scene
            .borrow()
            .layers
            .iter()
            .any(|l| matches!(l.art, Art::Consent { .. }))
        {
            return false;
        }
        let keyboard = niri.seat.get_keyboard().unwrap();
        !keyboard.is_grabbed()
            && keyboard.current_focus().as_ref() == Some(mapped.toplevel().wl_surface())
    }

    // On installation and seat0 libinput events, hit-test the current visible
    // window, including the output offset and the XDG geometry offset.
    pub fn agent_prompt_pointer(&mut self, press: bool) -> bool {
        let niri = &self.niri;
        if !matches!(niri.lock_state, LockState::Unlocked) || niri.agent.overlay_timer.is_none() {
            return false;
        }
        let pointer = niri.seat.get_pointer().unwrap();
        let pos = pointer.current_location();
        let under = (|| {
            if pointer.is_grabbed() || niri.layout.is_overview_open() {
                return None;
            }
            let (window, crate::layout::HitType::Input { win_pos }) =
                niri.contents_under(pos).window?
            else {
                return None;
            };
            let p = niri.output_under(pos)?.1 - win_pos - window.geometry().loc.to_f64();
            Some((window, [p.x, p.y]))
        })();
        let mut changed = false;
        let mut action = None;
        for (_, mapped) in niri.layout.windows() {
            let next = under
                .as_ref()
                .and_then(|(window, pos)| (*window == mapped.window).then_some(*pos));
            let mut scene = mapped.agent_scene.borrow_mut();
            let consent = scene.confirming();
            for layer in &mut scene.layers {
                if layer.expires <= Instant::now() || layer.client.strong_count() == 0 {
                    continue;
                }
                let (buttons, point) = match &mut layer.art {
                    Art::Consent {
                        buttons, pointer, ..
                    } if consent => (buttons, pointer),
                    Art::Status {
                        buttons: Some(buttons),
                        pointer,
                        ..
                    } if !consent => (buttons, pointer),
                    _ => continue,
                };
                // Store the location before first paint. Recheck the live
                // surface and the exact painted capsules on every press.
                let hit = |p: Option<Pos>| {
                    p.and_then(|p| buttons.get().iter().position(|&b| inside_pill(b, p)))
                };
                let index = hit(next);
                if hit(*point) != index {
                    changed = true;
                    layer.cached = None;
                }
                *point = next;
                if let Some(i) = index {
                    action = Some((mapped.id().get(), layer.owner, consent, i));
                }
            }
        }
        if changed {
            self.schedule_overlays();
        }
        let Some((id, owner, consent, index)) = action else {
            return false;
        };
        if !press {
            return true;
        }
        if consent {
            if self.agent_prompt_focused() {
                self.agent_decide(index == 0, true);
            }
            return true;
        }
        let Some(owner) = owner else {
            return true;
        };
        if index == 1 {
            self.niri.agent.stop_grant(owner);
            self.agent_clear_overlays(None, None, Some(owner));
            return true;
        }
        let mut pause = false;
        if let Some((_, mapped)) = self.niri.layout.windows().find(|(_, w)| w.id().get() == id) {
            let mut scene = mapped.agent_scene.borrow_mut();
            for layer in &mut scene.layers {
                if let Art::Status {
                    paused,
                    waiting,
                    period,
                    tint,
                    text,
                    ..
                } = &mut layer.art
                {
                    pause = paused.is_none();
                    if let Some(remaining) = self.niri.agent.pause_target(owner, id, pause) {
                        if pause {
                            layer.expires = Instant::now() + remaining;
                        } else {
                            if paused.take() == Some(Pause::Label) {
                                *period = 1500.;
                                *tint = MINT;
                                *waiting = false;
                                *text = "Running".into();
                            }
                            layer.cached = None;
                        }
                    }
                }
            }
        }
        if pause {
            self.agent_takeover(id, "pause");
        }
        self.schedule_overlays();
        true
    }

    pub fn agent_decide(&mut self, allow: bool, click: bool) -> bool {
        {
            let Some(mapped) = self.niri.layout.focus() else {
                return false;
            };
            let mut scene = mapped.agent_scene.borrow_mut();
            let Some(index) = scene
                .layers
                .iter()
                .position(|l| matches!(l.art, Art::Consent { .. }))
            else {
                return false;
            };
            let layer = &mut scene.layers[index];
            if layer.expires <= Instant::now() || !Self::agent_connected(&layer.client) {
                return false;
            }
            let Art::Consent { reply, shown, .. } = &mut layer.art else {
                unreachable!()
            };
            // Swallow early presses too, so Enter cannot activate the app underneath.
            if !shown.is_some_and(|t| t.elapsed() >= Duration::from_millis(500)) {
                return true;
            }
            if click && allow {
                self.niri.agent.allow_motion = Some((mapped.id().get(), Instant::now()));
            }
            reply.answer(match (allow, click) {
                (true, true) => b"click-allow\n",
                (false, true) => b"click-deny\n",
                (true, false) => b"allow\n",
                (false, false) => b"deny\n",
            });
            scene.layers.remove(index);
            scene.cleared = true;
        }
        self.schedule_overlays();
        true
    }

    pub fn agent_overlay(
        &mut self,
        client: Weak<UnixStream>,
        params: AgentOverlay,
    ) -> Result<u32, String> {
        if !matches!(self.niri.lock_state, LockState::Unlocked) {
            return Err("locked".into());
        }
        if !Self::agent_connected(&client) {
            return Err("agent_disconnected".into());
        }
        // Filtered clears must enforce the same app scope as writes, even
        // when they came directly from the native broker.
        if let (Some(id), Some(apps)) = (params.id, &params.app_ids) {
            let allowed = self
                .niri
                .layout
                .windows()
                .find(|(_, w)| w.id().get() == id)
                .is_some_and(|(_, w)| {
                    with_toplevel_role(w.toplevel(), |r| {
                        r.app_id.as_ref().is_some_and(|a| apps.contains(a))
                    })
                });
            if !allowed {
                return Err("out_of_scope".into());
            }
        }
        let Some(mark) = params.mark else {
            return Ok(self.agent_clear_overlays(Some(&client), params.id, params.owner));
        };
        let id = params.id.ok_or("missing_window")?;
        // The pixel guard can close while the broker is computing bounds,
        // or while this message is queued. Check and publish in one turn.
        if let AgentMark::PointOut {
            revision: Some(serial),
            ..
        } = &mark
        {
            if self.agent_revision(id, None, false)? != *serial {
                return Err("stale_frame".into());
            }
        }
        let confirm = matches!(mark, AgentMark::Confirm { .. });
        self.niri.agent.guard_action(id, params.gesture)?;
        let resume = matches!(&mark, AgentMark::Status { resume: true, .. });
        if resume
            && (params.owner.is_none()
                || !matches!(&mark, AgentMark::Status { state: Some(s), .. } if s == "running"))
        {
            return Err("invalid_resume".into());
        }
        if let Some(owner) = params.owner {
            // A new paused label can restore Resume after clear or lock.
            // A program cannot silently resume a physical Pause.
            let restore =
                matches!(&mark, AgentMark::Status { state: Some(s), .. } if s == "paused");
            self.niri
                .agent
                .target_grant(owner, id, !confirm && !restore && !resume)?;
        }
        if !(1..=600_000).contains(&params.ttl_ms) {
            return Err("invalid_ttl".into());
        }
        {
            let (_, mapped) = self
                .niri
                .layout
                .windows()
                .find(|(_, w)| w.id().get() == id)
                .ok_or("stale_window")?;
            if confirm {
                let keyboard = self.niri.seat.get_keyboard().unwrap();
                if self
                    .niri
                    .layout
                    .focus()
                    .is_none_or(|m| m.id() != mapped.id())
                    || keyboard.is_grabbed()
                    || keyboard.current_focus().as_ref() != Some(mapped.toplevel().wl_surface())
                {
                    return Err("not_focused".into());
                }
            }
            if matches!(mark, AgentMark::Confirm { .. } | AgentMark::Marks { .. }) {
                if mapped
                    .agent_scene
                    .borrow()
                    .layers
                    .iter()
                    .any(|l| matches!(l.art, Art::Consent { .. }) && l.expires > Instant::now())
                {
                    return Err("busy".into());
                }
            }
            mapped.agent_scene.borrow_mut().apply(
                mapped.size(),
                client,
                params.owner,
                params.tag,
                params.ttl_ms,
                mark,
            )?;
        }
        // Only a successfully validated, installed running pill can unlock
        // this owner/window. No other request runs between apply and resume.
        if resume {
            self.niri
                .agent
                .pause_target(params.owner.unwrap(), id, false);
        }
        self.schedule_overlays();
        self.agent_prompt_pointer(false);
        Ok(1)
    }

    pub(crate) fn agent_clear_overlays(
        &mut self,
        client: Option<&Weak<UnixStream>>,
        id: Option<u64>,
        owner: Option<u64>,
    ) -> u32 {
        let mut cleared = 0;
        let mut dirty = false;
        for (_, mapped) in self.niri.layout.windows() {
            if id.is_some_and(|i| i != mapped.id().get()) {
                continue;
            }
            let mut scene = mapped.agent_scene.borrow_mut();
            let before = scene.layers.len();
            scene.layers.retain(|l| {
                let keep = client.is_some_and(|c| !c.ptr_eq(&l.client))
                    || owner.is_some_and(|o| Some(o) != l.owner);
                // Only user-requested layers contribute to the public count.
                if !keep
                    && !matches!(
                        l.art,
                        Art::Status {
                            automatic: true,
                            ..
                        }
                    )
                {
                    cleared += 1;
                }
                keep
            });
            if before != scene.layers.len() {
                scene.cleared = true;
                dirty = true;
            }
        }
        if dirty {
            self.schedule_overlays();
        }
        cleared
    }

    // One deadline for all windows. A burst of edits can share the next output
    // redraw, but a synchronous capture always sees the latest scene immediately.
    pub(crate) fn schedule_overlays(&mut self) {
        let niri = &mut self.niri;
        // Edits arriving within one turn share a single pending redraw.
        // Never postpone it indefinitely under a continuous stream of edits.
        if std::mem::replace(&mut niri.agent.overlay_queued, true) {
            return;
        }
        if let Some(token) = niri.agent.overlay_timer.take() {
            niri.event_loop.remove(token);
        }
        let timer = Timer::from_duration(Duration::from_millis(1));
        niri.agent.overlay_timer = Some(
            niri.event_loop
                .insert_source(timer, |_, _, state| {
                    let niri = &mut state.niri;
                    niri.agent.overlay_queued = false;
                    let now = Instant::now();
                    let mut next = None;
                    let mut redraw = Vec::new();
                    for (monitor, mapped) in niri.layout.windows() {
                        let mut scene = mapped.agent_scene.borrow_mut();
                        if !std::mem::take(&mut scene.cleared) && scene.layers.is_empty() {
                            continue;
                        }
                        // A hidden animation advances by monotonic time too. Only
                        // wake the user's output if this tile is actually there.
                        if let Some(mon) = monitor {
                            if (mon.overview_zoom() < 1.
                                || mon
                                    .active_workspace_ref()
                                    .windows()
                                    .any(|w| w.id() == mapped.id()))
                                && !redraw.contains(mon.output())
                            {
                                redraw.push(mon.output().clone());
                            }
                        }
                        scene
                            .layers
                            .retain(|l| now < l.expires && l.client.strong_count() > 0);
                        for l in &scene.layers {
                            let mut deadline = l.expires;
                            if l.art.animating(l.elapsed(now)) {
                                deadline = deadline.min(now + Duration::from_millis(10));
                            }
                            next = Some(deadline.min(next.unwrap_or(deadline)));
                        }
                    }
                    for output in redraw {
                        niri.queue_redraw(&output);
                    }
                    match next {
                        Some(deadline) => TimeoutAction::ToInstant(deadline),
                        None => {
                            niri.agent.overlay_timer = None;
                            TimeoutAction::Drop
                        }
                    }
                })
                .unwrap(),
        );
    }
}

impl Scene {
    pub(crate) fn cancel_consent(&mut self) {
        self.layers
            .retain(|l| !matches!(l.art, Art::Consent { .. }));
    }

    pub(crate) fn confirming(&self) -> bool {
        self.layers.iter().any(|l| {
            matches!(l.art, Art::Consent { .. })
                && l.expires > Instant::now()
                && l.client.strong_count() > 0
        })
    }

    pub(crate) fn status(&self, owner: u64) -> &'static str {
        for l in &self.layers {
            if l.owner != Some(owner) || l.expires <= Instant::now() {
                continue;
            }
            match l.art {
                Art::Consent { .. } => return "waiting",
                Art::Status {
                    paused: Some(_), ..
                } => return "paused",
                Art::Status { waiting: true, .. } => return "waiting",
                _ => (),
            }
        }
        "running"
    }

    pub(crate) fn human_takeover(&mut self, manual: bool) -> bool {
        // Remove the cursor, trail and ripple in this event, before waking
        // the broker. Keep static guidance and the human's resume button.
        let before = self.layers.len();
        self.layers.retain(|l| !matches!(l.art, Art::Cursor { .. }));
        let mut changed = self.layers.len() != before;
        for layer in &mut self.layers {
            if let Art::Status {
                pause_on_takeover,
                paused,
                ..
            } = &mut layer.art
            {
                if paused.is_none() && (manual || *pause_on_takeover || changed) {
                    *paused = Some(Pause::Human);
                    layer.start = Instant::now();
                    layer.cached = None;
                    changed = true;
                }
            }
        }
        self.cleared |= changed;
        changed
    }

    fn apply(
        &mut self,
        size: WindowSize,
        client: Weak<UnixStream>,
        owner: Option<u64>,
        tag: Option<String>,
        ttl: u64,
        mark: AgentMark,
    ) -> Result<(), String> {
        let now = Instant::now();
        let (w, h) = (f64::from(size.w), f64::from(size.h));
        let check_point = |[x, y]: Pos| {
            if (0. ..w).contains(&x) && (0. ..h).contains(&y) {
                Ok(())
            } else {
                Err("outside_window")
            }
        };
        let check_box = |[x, y, bw, bh]: Rect| {
            if !(bw > 0. && bh > 0. && x >= 0. && y >= 0. && x + bw <= w + 0.5 && y + bh <= h + 0.5)
            {
                return Err("invalid_bounds");
            }
            Ok(())
        };
        let check_text = |text: &str| {
            if text.trim().is_empty() || text.len() > 2048 || text.contains('\0') {
                Err("invalid_text")
            } else {
                Ok(())
            }
        };
        self.layers
            .retain(|l| l.expires > now && l.client.strong_count() > 0);
        if let Some(name) = &tag {
            if name.trim().is_empty() || name.len() > 64 || name.chars().any(char::is_control) {
                return Err("invalid_id".into());
            }
            let plane = match mark {
                AgentMark::Highlight { .. } => Plane::Highlight,
                AgentMark::Callout { .. } => Plane::Note,
                _ => return Err("invalid_id".into()),
            };
            // Bound texture memory and layout work independently of the TTL.
            if self
                .layers
                .iter()
                .filter(|l| {
                    l.tag.as_ref().is_some_and(|t| !t.starts_with('\0'))
                        && l.art.plane() == plane
                        && l.tag != tag
                })
                .count()
                >= MAX_TAGS
            {
                return Err("overlay_limit".into());
            }
        }
        // Validate the entire scene before replacing any existing layer.
        // Control characters are forbidden in user tags, so numbered
        // explanations have an independent, bounded namespace.
        if let AgentMark::Explain { items } = &mark {
            if !(1..=8).contains(&items.len()) {
                return Err("invalid_targets".into());
            }
            for (bounds, text) in items {
                check_box(*bounds)?;
                check_text(text)?;
            }
            self.layers
                .retain(|l| !l.tag.as_ref().is_some_and(|t| t.starts_with('\0')));
        }
        if let AgentMark::PointOut {
            bounds,
            text,
            spotlight,
            ..
        } = &mark
        {
            check_box(*bounds)?;
            check_text(text)?;
            self.layers.retain(|l| match l.art {
                Art::Spotlight { guided: true, .. } => false,
                Art::Box { .. } | Art::Note { .. } if *spotlight => l.tag.is_some(),
                _ => true,
            });
        }
        let from = self
            .layers
            .iter()
            .find_map(|l| match l.art {
                Art::Cursor {
                    from,
                    to,
                    duration,
                    precision,
                    trail,
                    ..
                } => Some(glide(
                    from,
                    pointer_tip(to, [w, h], precision),
                    l.elapsed(now),
                    duration,
                    [w, h],
                    trail,
                )),
                _ => None,
            })
            .unwrap_or([w * 0.5, h * 0.5]);
        let cursor =
            |to, animate_ms, ripple, trail, precision, label, scroll, aperture| Art::Cursor {
                from,
                to,
                duration: animate_ms as f64,
                ripple,
                trail,
                precision,
                label,
                scroll,
                aperture,
            };
        let presence = owner.is_some()
            && !matches!(mark, AgentMark::Confirm { .. } | AgentMark::Status { .. });
        let mut add = |tag: &Option<String>, art: Art| {
            let layer = Layer {
                client: client.clone(),
                owner,
                tag: tag.clone(),
                start: now,
                expires: now + Duration::from_millis(ttl),
                art,
                cached: None,
            };
            // Keep the relative layout priority stable on a text update.
            if let Some(old) = self
                .layers
                .iter_mut()
                .find(|l| l.art.plane() == layer.art.plane() && &l.tag == tag)
            {
                *old = layer;
            } else {
                self.layers.push(layer);
            }
        };
        match mark {
            AgentMark::Presence {} => (),
            AgentMark::Marks { items } => {
                if items.len() > 96 {
                    return Err("invalid_max_marks".into());
                }
                for &(bounds, _) in &items {
                    check_box(bounds)?;
                }
                add(&tag, Art::Marks(items));
            }
            AgentMark::Confirm {
                bounds,
                prompt,
                color,
            } => {
                check_box(bounds)?;
                check_text(&prompt)?;
                if w < 300. || h < 180. {
                    return Err("window_too_small".into());
                }
                add(
                    &tag,
                    Art::Consent {
                        bounds,
                        prompt,
                        tint: color.unwrap_or(ACCENT),
                        reply: Decision(Some(client.clone())),
                        shown: None,
                        buttons: Cell::default(),
                        pointer: None,
                    },
                );
            }
            AgentMark::Spotlight {
                bounds,
                color,
                note,
            } => {
                check_box(bounds)?;
                if let Some(text) = &note {
                    check_text(text)?;
                }
                add(
                    &tag,
                    Art::Spotlight {
                        bounds,
                        color: color.unwrap_or(ACCENT),
                        note,
                        guided: false,
                    },
                );
            }
            AgentMark::Status {
                text,
                state,
                color,
                pause_on_takeover,
                ..
            } => {
                check_text(&text)?;
                let (tint, period) = match state.as_deref() {
                    Some("running") => (MINT, 1500.),
                    Some("waiting") => (AMBER, 2100.),
                    Some("paused") => (ROSE, 2800.),
                    None if pause_on_takeover => (MINT, 1500.),
                    None => (MINT, 0.), // Preserve still labels for static screenshots.
                    _ => return Err("invalid_state".into()),
                };
                add(
                    &tag,
                    Art::Status {
                        text,
                        tint: color.unwrap_or(tint),
                        period,
                        pause_on_takeover,
                        automatic: false,
                        paused: (state.as_deref() == Some("paused")).then_some(Pause::Label),
                        waiting: state.as_deref() == Some("waiting"),
                        buttons: owner.map(|_| Cell::default()),
                        pointer: None,
                    },
                );
            }
            AgentMark::Cursor {
                at,
                from: entry,
                animate_ms,
                ripple,
                trail,
                scroll,
                label,
            } => {
                check_point(at)?;
                if let Some(s) = &label {
                    check_text(s)?;
                }
                let mut art = cursor(at, animate_ms, ripple, trail, false, label, scroll, None);
                if let (Some(start), Art::Cursor { from, .. }) = (entry, &mut art) {
                    check_point(start)?;
                    *from = start;
                }
                add(&tag, art);
            }
            AgentMark::Highlight {
                bounds,
                color,
                label,
            } => {
                check_box(bounds)?;
                if let Some(s) = &label {
                    check_text(s)?;
                }
                add(
                    &tag,
                    Art::Box {
                        bounds,
                        color: color.unwrap_or(ACCENT),
                        label,
                    },
                );
            }
            AgentMark::Callout { at, text } => {
                check_point(at)?;
                check_text(&text)?;
                add(
                    &tag,
                    Art::Note {
                        at,
                        avoid: [0., 0.],
                        neighbors: Vec::new(),
                        number: None,
                        text,
                    },
                );
            }
            AgentMark::Explain { items } => {
                for (i, (bounds, text)) in items.into_iter().enumerate() {
                    let [x, y, bw, bh] = bounds;
                    let step = Some(format!("\0{i}"));
                    add(
                        &step,
                        Art::Box {
                            bounds,
                            color: ACCENT,
                            label: None,
                        },
                    );
                    add(
                        &step,
                        Art::Note {
                            at: [x + bw / 2., y + bh / 2.],
                            avoid: [bw / 2., bh / 2. + 5.],
                            neighbors: Vec::new(),
                            number: Some(i + 1),
                            text,
                        },
                    );
                }
            }
            AgentMark::PointOut {
                bounds,
                neighbors,
                text,
                animate_ms,
                spotlight,
                ..
            } => {
                let [x, y, bw, bh] = bounds;
                let at = [x + bw / 2., y + bh / 2.];
                if spotlight {
                    // Anchor on an outer corner with space for the arrow body.
                    // The clipped keyline and card never tint the control.
                    let tip = [
                        if x + bw + 40. <= w {
                            x + bw + 7.
                        } else {
                            (x - 7.).max(0.)
                        },
                        if y + bh + 40. <= h {
                            y + bh + 7.
                        } else {
                            (y - 7.).max(0.)
                        },
                    ];
                    add(
                        &tag,
                        cursor(
                            tip,
                            animate_ms,
                            false,
                            false,
                            false,
                            None,
                            None,
                            Some(bounds),
                        ),
                    );
                    add(
                        &tag,
                        Art::Spotlight {
                            bounds,
                            color: ACCENT,
                            note: Some(text),
                            guided: true,
                        },
                    );
                } else {
                    add(
                        &tag,
                        cursor(at, animate_ms, false, false, true, None, None, None),
                    );
                    add(
                        &tag,
                        Art::Note {
                            at,
                            avoid: [bw / 2., bh / 2. + 5.],
                            neighbors: neighbors.into_iter().take(64).collect(),
                            number: None,
                            text,
                        },
                    );
                    add(
                        &tag,
                        Art::Box {
                            bounds,
                            color: ACCENT,
                            label: None,
                        },
                    );
                }
            }
        }
        if presence {
            // Keep the controls bound to the latest owner when another
            // grant starts working on this surface.
            self.layers.retain(|l| {
                !matches!(
                    l.art,
                    Art::Status {
                        automatic: true,
                        ..
                    }
                ) || l.owner == owner
            });
            let until = now + Duration::from_millis(ttl);
            if let Some(l) = self
                .layers
                .iter_mut()
                .find(|l| l.art.plane() == Plane::Status)
            {
                if let Art::Status {
                    automatic: true,
                    paused,
                    ..
                } = &mut l.art
                {
                    // New work resumes an automatic takeover indicator. A
                    // physical Pause blocks this request at target_grant.
                    if paused.take().is_some() {
                        l.cached = None;
                    }
                    l.expires = l.expires.max(until);
                }
            } else {
                self.layers.push(Layer {
                    client,
                    owner,
                    start: now,
                    expires: until,
                    tag: None,
                    cached: None,
                    art: Art::Status {
                        text: "Running".into(),
                        tint: MINT,
                        period: 0.,
                        pause_on_takeover: true,
                        paused: None,
                        waiting: false,
                        automatic: true,
                        buttons: Some(Cell::default()),
                        pointer: None,
                    },
                });
            }
        }
        self.layers.sort_by_key(|l| l.art.plane());
        Ok(())
    }

    // Niri already subtracts the output origin, column scroll and tile
    // animation. Only the controls follow this clip. Targets stay in window
    // coordinates, including in an annotated capture rendered at (0, 0).
    pub fn set_view(&mut self, view: Rectangle<f64, Logical>, size: WindowSize) {
        let visible = view
            .intersection(Rectangle::from_size(size.to_f64()))
            .map(|r| [r.loc.x, r.loc.y, r.size.w, r.size.h])
            .unwrap_or_default();
        if self.view.replace(visible) == Some(visible) {
            return;
        }
        for layer in &mut self.layers {
            match &mut layer.art {
                Art::Consent { buttons, shown, .. } => {
                    buttons.set(Default::default());
                    *shown = None;
                }
                Art::Status { buttons, .. } => {
                    if let Some(b) = buttons {
                        b.set(Default::default());
                    }
                }
                _ => continue,
            }
            layer.cached = None;
        }
    }

    pub fn render<R: NiriRenderer>(
        &mut self,
        renderer: &mut R,
        origin: Point<f64, Logical>,
        size: WindowSize,
        scale: Scale<f64>,
        alpha: f32,
        push: &mut dyn FnMut(LayoutElementRenderElement<R>),
    ) {
        if self.layers.is_empty() {
            return;
        }
        let now = Instant::now();
        // Quantize the tile once. Each sprite offset already represents a
        // whole number of pixels at this output's scale. Rounding the sum
        // separately for each sprite can split an edge on fractional scales.
        let origin = origin
            .to_physical_precise_round::<f64, i32>(scale)
            .to_f64()
            .to_logical(scale);
        // HUD and earlier cards reserve their actual rendered footprints.
        // Keep still sprites across frames unless their obstacles change.
        let mut occupied = Vec::new();
        for l in &self.layers {
            if let Art::Box { bounds, .. } = l.art {
                if l.tag.is_some() && l.expires > now && l.client.strong_count() > 0 {
                    occupied.push(bounds);
                }
            }
        }
        let mut reserved = None;
        let consent = self.layers.iter().any(|l| {
            matches!(l.art, Art::Consent { .. }) && l.expires > now && l.client.strong_count() > 0
        });
        for l in &mut self.layers {
            if consent && !matches!(l.art, Art::Consent { .. }) {
                continue;
            }
            if l.expires <= now || l.client.strong_count() == 0 {
                continue;
            }
            let ms = l.elapsed(now);
            let animating = l.art.animating(ms);
            let avoid = if matches!(l.art, Art::Note { .. } | Art::Spotlight { .. }) {
                occupied.as_slice()
            } else {
                &[]
            };
            if l.cached.as_ref().is_none_or(|s| {
                s.size != size
                    || s.texture.texture_scale() != scale
                    || s.avoid != avoid
                    || s.reserved != reserved
            }) {
                l.cached = Sprite::draw(
                    renderer.as_gles_renderer(),
                    size,
                    scale,
                    &l.art,
                    self.view,
                    ms,
                    avoid,
                    reserved,
                )
                .ok();
            }
            if let Art::Consent { shown, reply, .. } = &mut l.art {
                // A failed texture upload or clipped question cannot arm
                // a hidden key grab. Cancel the request immediately.
                if l.cached.is_none() {
                    reply.answer(b"cancelled\n");
                    l.expires = now;
                    continue;
                }
                shown.get_or_insert(now);
            }
            if let Some(s) = &l.cached {
                if matches!(l.art, Art::Status { .. }) {
                    reserved = Some(s.footprint);
                } else if matches!(l.art, Art::Note { .. }) {
                    // Soft shadows may overlap. Only reserve the opaque card.
                    let [x, y, w, h] = s.footprint;
                    occupied.push([x + 10., y + 7., (w - 20.).max(0.), (h - 20.).max(0.)]);
                }
                let texture = TextureRenderElement::from_texture_buffer(
                    s.texture.clone(),
                    origin + s.offset,
                    alpha,
                    None,
                    None,
                    Kind::Unspecified,
                );
                push(PrimaryGpuTextureRenderElement(texture).into());
            }
            if animating {
                l.cached = None;
            }
        }
    }
}

#[derive(Debug)]
struct Sprite {
    texture: TextureBuffer<GlesTexture>,
    offset: Point<f64, Logical>,
    size: WindowSize,
    footprint: Rect,
    avoid: Vec<Rect>,
    reserved: Option<Rect>,
}

impl Sprite {
    /// Record paths in window coordinates, then rasterize only the ink footprint
    /// into a pixel-aligned premultiplied texture. Cache stationary layers.
    fn draw(
        renderer: &mut GlesRenderer,
        size: WindowSize,
        scale: Scale<f64>,
        art: &Art,
        view: Option<Rect>,
        ms: f64,
        avoid: &[Rect],
        reserved: Option<Rect>,
    ) -> anyhow::Result<Self> {
        let recording = RecordingSurface::create(cairo::Content::ColorAlpha, None)?;
        let cr = Context::new(&recording)?;
        cr.scale(scale.x, scale.y);
        let window = [f64::from(size.w), f64::from(size.h)];
        let view = view.unwrap_or([0., 0., window[0], window[1]]);
        art.paint(&cr, window, view, ms, avoid, reserved)?;
        drop(cr);
        let (x, y, w, h) = recording.ink_extents();
        let (left, top) = (x.floor().max(0.), y.floor().max(0.));
        let w = ((x + w).ceil().min((window[0] * scale.x).round()) - left) as i32;
        let h = ((y + h).ceil().min((window[1] * scale.y).round()) - top) as i32;
        anyhow::ensure!(w > 0 && h > 0 && i64::from(w) * i64::from(h) <= 16_777_216);
        let surface = ImageSurface::create(cairo::Format::ARgb32, w, h)?;
        let dest = Context::new(&surface)?;
        dest.set_source_surface(&recording, -left, -top)?;
        dest.paint()?;
        drop(dest);
        let data = surface.take_data()?;
        let texture = TextureBuffer::from_memory(
            renderer,
            &data,
            Fourcc::Argb8888,
            (w, h),
            false,
            scale,
            Transform::Normal,
            Vec::new(),
        )?;
        Ok(Self {
            texture,
            size,
            offset: Point::from((left / scale.x, top / scale.y)),
            footprint: [
                left / scale.x,
                top / scale.y,
                f64::from(w) / scale.x,
                f64::from(h) / scale.y,
            ],
            avoid: avoid.to_vec(),
            reserved,
        })
    }
}

fn color(cr: &Context, [r, g, b]: Rgb, alpha: f64) {
    cr.set_source_rgba(
        f64::from(r) / 255.,
        f64::from(g) / 255.,
        f64::from(b) / 255.,
        alpha,
    );
}

fn rounded(cr: &Context, [x, y, w, h]: Rect, radius: f64) {
    let r = radius.min(w / 2.).min(h / 2.);
    cr.new_sub_path();
    cr.arc(x + w - r, y + r, r, -FRAC_PI_2, 0.);
    cr.arc(x + w - r, y + h - r, r, 0., FRAC_PI_2);
    cr.arc(x + r, y + h - r, r, FRAC_PI_2, PI);
    cr.arc(x + r, y + r, r, PI, PI + FRAC_PI_2);
    cr.close_path();
}

fn shadow(cr: &Context, [x, y, w, h]: Rect, radius: f64) -> Result<(), cairo::Error> {
    for i in 1..=10 {
        let d = f64::from(i);
        rounded(cr, [x - d, y - d + 3., w + 2. * d, h + 2. * d], radius + d);
        color(cr, [5, 3, 28], 0.095 * (1. - d / 11.));
        cr.fill()?;
    }
    Ok(())
}

fn sparkle(cr: &Context, x: f64, y: f64, r: f64) -> Result<(), cairo::Error> {
    cr.save()?;
    cr.translate(x, y);
    cr.scale(r, r);
    cr.move_to(0., -1.);
    for _ in 0..4 {
        cr.curve_to(0.13, -0.33, 0.27, -0.14, 0.93, 0.);
        cr.rotate(FRAC_PI_2);
    }
    cr.close_path();
    cr.fill()?;
    cr.restore()
}

fn label_layout(
    cr: &Context,
    text: &str,
    font: &str,
    px: f64,
    max_width: f64,
    lines: i32,
) -> pango::Layout {
    let layout = pangocairo::functions::create_layout(cr);
    layout.context().set_round_glyph_positions(false);
    let mut font = FontDescription::from_string(font);
    font.set_absolute_size(px * f64::from(pango::SCALE));
    layout.set_font_description(Some(&font));
    if px > 18. {
        let attrs = pango::AttrList::new();
        attrs.insert(pango::AttrInt::new_letter_spacing(pango::SCALE / 2));
        layout.set_attributes(Some(&attrs));
    }
    layout.set_text(&text.split_whitespace().collect::<Vec<_>>().join(" "));
    if f64::from(layout.pixel_size().0) > max_width {
        layout.set_width((max_width.max(1.) * f64::from(pango::SCALE)) as i32);
        layout.set_wrap(pango::WrapMode::WordChar);
        layout.set_ellipsize(pango::EllipsizeMode::End);
        layout.set_height(-lines);
    }
    layout
}

fn fit(pos: f64, length: f64, available: f64) -> f64 {
    let margin = ((available - length) / 2.).clamp(0., 8.);
    pos.round()
        .clamp(margin, (available - length - margin).max(margin))
}

/// Keep the zero distinguishable from a capital O in identifiers. Preserve
/// Pango's advances and kerning. Complex and wrapped text uses normal shaping.
fn note_text(cr: &Context, layout: &pango::Layout, px: f64) -> Result<(), cairo::Error> {
    let text = layout.text();
    if !text.contains('0') || !text.is_ascii() || layout.line_count() != 1 || layout.is_ellipsized()
    {
        pangocairo::functions::show_layout(cr, layout);
        return Ok(());
    }

    let unit = f64::from(pango::SCALE);
    let baseline = f64::from(layout.baseline()) / unit;
    let (width, height) = layout.pixel_size();
    let mut left = -px;
    for (i, _) in text.match_indices('0') {
        let pos = layout.index_to_pos(i as i32);
        let x = f64::from(pos.x()) / unit;
        let w = f64::from(pos.width()) / unit;
        let cx = x + w / 2.;
        // Clip the ordinary run before this digit.
        cr.save()?;
        cr.rectangle(left, -px, x - left, f64::from(height) + 2. * px);
        cr.clip();
        cr.move_to(0., 0.);
        pangocairo::functions::show_layout(cr, layout);
        cr.restore()?;
        cr.save()?;
        cr.translate(cx, 0.);
        cr.scale(0.77, 1.);
        cr.rectangle(-w / 2., 0., w, f64::from(height));
        cr.clip();
        cr.move_to(-cx, 0.);
        pangocairo::functions::show_layout(cr, layout);
        cr.move_to(-w * 0.25, baseline - px * 0.14);
        cr.line_to(w * 0.25, baseline - px * 0.54);
        cr.set_line_width(px * 0.065);
        cr.stroke()?;
        cr.restore()?;
        left = x + w;
    }
    cr.save()?;
    cr.rectangle(
        left,
        -px,
        f64::from(width) + px - left,
        f64::from(height) + 2. * px,
    );
    cr.clip();
    cr.move_to(0., 0.);
    pangocairo::functions::show_layout(cr, layout);
    cr.restore()
}

fn note(
    cr: &Context,
    [w, h]: Pos,
    [x, y]: Pos,
    avoid: Pos,
    neighbors: &[Rect],
    reserved: Option<Rect>,
    text: &str,
    number: Option<usize>,
) -> Result<(), cairo::Error> {
    let icon = if w >= 190. { 42. } else { 0. };
    let numbered;
    let text = if let (Some(n), true) = (number, icon == 0.) {
        numbered = format!("{n}. {text}");
        &numbered
    } else {
        text
    };
    let pad = (w / 12.).clamp(3., 18.);
    let px = (h / 2.5).clamp(9., 31.);
    // Give uppercase identifiers distinct J, G and digit shapes. Ordinary
    // prose keeps the more compact face so longer captions wrap naturally.
    let identifier = text.is_ascii() && !text.bytes().any(|b| b.is_ascii_lowercase());
    let layout = label_layout(
        cr,
        text,
        if identifier {
            "DejaVu Sans Bold"
        } else {
            "Liberation Sans Bold"
        },
        px,
        (w - 2. * pad - icon - 16.).min(390.),
        ((h / 2. - 20.) / (px * 1.25)).clamp(1., 4.) as i32,
    );
    let (tw, th) = layout.pixel_size();
    let bw = f64::from(tw) + 2. * pad + icon;
    let bh = f64::from(th) + (h * 0.2).min(24.);
    // Prefer a centered card. Slide along the selected control's edge or
    // flip across it to avoid obscuring another label or button.
    let gap = avoid[1].max(18.) + 18.;
    let reach = (avoid[0] + bw / 2. - 40.).max(0.);
    let mut best = f64::INFINITY;
    let (mut left, mut top, mut above) = (0., 0., true);
    for up in [true, false] {
        let desired = if up { y - gap - bh } else { y + gap };
        for i in -8..=8 {
            let tx = fit(x - bw / 2. + f64::from(i) * reach / 8., bw, w);
            let mut ty = fit(desired, bh, h);
            // Prefer a lower row over even a small overlap with the HUD.
            if let Some([nx, ny, nw, nh]) = reserved {
                if tx < nx + nw && tx + bw > nx && ty < ny + nh {
                    ty = fit(ny + nh + 4., bh, h);
                }
            }
            let mut cost = (ty - desired).abs() * 1000. + (tx + bw / 2. - x).abs();
            for &[nx, ny, nw, nh] in neighbors {
                let dx = (tx + bw + 9.).min(nx + nw) - (tx - 9.).max(nx);
                let dy = (ty + bh + 9.).min(ny + nh) - (ty - 9.).max(ny);
                cost += dx.max(0.) * dy.max(0.);
            }
            if cost < best {
                (left, top, above, best) = (tx, ty, up, cost);
            }
        }
    }
    let rect = [left, top, bw, bh];
    shadow(cr, rect, 15.)?;
    // One closed path keeps the stem seamless with the frame. Reflect the path
    // for cards below their anchor, while keeping the light source above it.
    cr.save()?;
    if !above {
        cr.translate(0., 2. * top + bh);
        cr.scale(1., -1.);
    }
    let bottom = top + bh;
    let r = 15_f64.min(bw / 4.).min(bh / 2.);
    cr.new_sub_path();
    cr.arc(left + r, top + r, r, PI, PI + FRAC_PI_2);
    cr.arc(left + bw - r, top + r, r, -FRAC_PI_2, 0.);
    cr.arc(left + bw - r, bottom - r, r, 0., FRAC_PI_2);
    let half = 10_f64.min(bw / 8.);
    let ax = x.clamp(left + r + half, left + bw - r - half);
    cr.line_to(ax + half, bottom);
    cr.curve_to(
        ax + half * 0.56,
        bottom,
        ax + 3.,
        bottom + 10.,
        ax,
        bottom + 10.,
    );
    cr.curve_to(
        ax - 3.,
        bottom + 10.,
        ax - half * 0.56,
        bottom,
        ax - half,
        bottom,
    );
    cr.arc(left + r, bottom - r, r, FRAC_PI_2, PI);
    cr.close_path();
    cr.restore()?;
    let gradient = LinearGradient::new(0., top, 0., top + bh);
    gradient.add_color_stop_rgb(0., 0.132, 0.119, 0.196);
    gradient.add_color_stop_rgb(1., 0.068, 0.061, 0.116);
    cr.set_source(&gradient)?;
    cr.fill_preserve()?;
    cr.set_line_width(1.5);
    color(cr, RIM, 1.);
    cr.stroke()?;
    if icon > 0. {
        let cy = top + bh / 2.;
        let cx = left + pad + 10.;
        let purple = LinearGradient::new(cx - 13., cy - 15., cx + 12., cy + 15.);
        purple.add_color_stop_rgb(0., 0.62, 0.47, 1.);
        purple.add_color_stop_rgb(1., 0.34, 0.19, 0.87);
        cr.set_source(&purple)?;
        rounded(cr, [cx - 15., cy - 15., 30., 30.], 10.);
        cr.fill()?;
        color(cr, [255, 255, 255], 1.);
        if let Some(n) = number {
            let digit = label_layout(cr, &n.to_string(), "DejaVu Sans Bold", 20., 28., 1);
            let (dw, dh) = digit.pixel_size();
            cr.move_to(cx - f64::from(dw) / 2., cy - f64::from(dh) / 2.);
            pangocairo::functions::show_layout(cr, &digit);
        } else {
            sparkle(cr, cx - 1.5, cy + 1., 10.)?;
            sparkle(cr, cx + 6., cy - 6., 3.8)?;
        }
    }
    color(cr, [255; 3], 1.);
    cr.save()?;
    cr.translate(left + pad + icon, top + (bh - f64::from(th)) / 2.);
    cr.move_to(0., 0.);
    note_text(cr, &layout, px)?;
    cr.restore()
}

// A compact glass pill with a bright live indicator. Use window coordinates so
// the right edge stays anchored through resizes and fractional scaling.
fn status(
    cr: &Context,
    [vx, vy, w, h]: Rect,
    text: &str,
    tint: Rgb,
    phase: f64,
    buttons: Option<&Cell<[Rect; 2]>>,
    paused: bool,
    pointer: Option<Pos>,
) -> Result<(), cairo::Error> {
    // When only a sliver of a column is visible, stack the controls.
    if let Some(buttons) = buttons.filter(|_| w < 83.) {
        let side = (w - 4.).min(28.).min((h - 10.) / 2.);
        if side < 12. {
            return Err(cairo::Error::InvalidSize);
        }
        let x = vx + (w - side) / 2.;
        let mut rects = [[0.; 4]; 2];
        for (i, rect) in rects.iter_mut().enumerate() {
            let y = vy + 4. + i as f64 * (side + 2.);
            *rect = [x, y, side, side];
            rounded(cr, *rect, side / 2.);
            color(cr, [18, 15, 37], 0.96);
            cr.fill_preserve()?;
            let ink = if i == 1 { ROSE } else { MINT };
            color(
                cr,
                ink,
                if pointer.is_some_and(|p| inside_pill(*rect, p)) {
                    1.
                } else {
                    0.6
                },
            );
            cr.stroke()?;
            let label = if i == 1 {
                "■"
            } else if paused {
                "▶"
            } else {
                "Ⅱ"
            };
            caption(cr, label, x + side / 2., y + side / 2., side * 0.48, ink);
        }
        buttons.set(rects);
        return Ok(());
    }
    let compact = w < 205.;
    let controls = match buttons {
        Some(_) if w >= 205. => 134.,
        Some(_) if w >= 83. => 62.,
        _ => 0.,
    };
    if let Some(b) = buttons {
        b.set([[0.; 4]; 2]);
    }
    let inset = (w.min(h) / 12.).min(14.);
    let icon = if w - controls > 104. { 27. } else { 0. };
    let pad = (w / 10.).min(if compact { 6. } else { 15. });
    let layout = label_layout(
        cr,
        text,
        "Ubuntu Medium",
        15.,
        w - 2. * (inset + pad) - icon - controls,
        1,
    );
    let (tw, th) = layout.pixel_size();
    let bw = (f64::from(tw) + 2. * pad + icon + controls).min(w - inset);
    let bh = (f64::from(th) + 16.).max(36.);
    let x = vx + (w - inset - bw).max(0.);
    let inset = vy + inset.min((h - bh).max(0.));
    let rect = [x, inset, bw, bh];
    shadow(cr, rect, bh / 2.)?;
    rounded(cr, rect, bh / 2.);
    let grad = LinearGradient::new(x, inset, x + bw, inset + bh);
    grad.add_color_stop_rgba(0., 0.16, 0.12, 0.28, 0.95);
    grad.add_color_stop_rgba(1., 0.064, 0.06, 0.12, 0.91);
    cr.set_source(&grad)?;
    cr.fill_preserve()?;
    cr.set_line_width(1.2);
    color(cr, tint, 0.48);
    cr.stroke()?;
    if icon > 0. {
        let (cx, cy) = (x + pad + 6., inset + bh / 2.);
        let pulse = 0.5 - 0.5 * (TAU * phase).cos();
        color(cr, tint, 0.12 + 0.12 * pulse);
        cr.arc(cx, cy, 8. + 3. * pulse, 0., TAU);
        cr.fill()?;
        color(cr, tint, 0.5 * (1. - phase));
        cr.arc(cx, cy, 6. + 7. * phase, 0., TAU);
        cr.set_line_width(1.3);
        cr.stroke()?;
        color(cr, tint, 1.);
        cr.arc(cx, cy, 4.5 + 0.6 * pulse, 0., TAU);
        cr.fill()?;
    }
    color(cr, [255; 3], 1.);
    cr.move_to(x + pad + icon, inset + (bh - f64::from(th)) / 2.);
    pangocairo::functions::show_layout(cr, &layout);
    if let Some(buttons) = buttons.filter(|_| controls > 0.) {
        let cy = inset + bh / 2.;
        let right = x + bw - 5.;
        let rects = if compact {
            [
                [right - 56., cy - 13., 26., 26.],
                [right - 26., cy - 13., 26., 26.],
            ]
        } else {
            [
                [right - 128., cy - 13., 70., 26.],
                [right - 54., cy - 13., 54., 26.],
            ]
        };
        for (i, [u, v, width, height]) in rects.into_iter().enumerate() {
            let hot = pointer.is_some_and(|p| inside_pill(rects[i], p));
            let (title, ink) = if i == 1 {
                ("Stop", ROSE)
            } else if paused {
                ("Resume", MINT)
            } else {
                ("Pause", [222, 216, 255])
            };
            rounded(cr, rects[i], height / 2.);
            color(cr, ink, if hot { 0.32 } else { 0.105 });
            cr.fill_preserve()?;
            color(cr, ink, if hot { 1. } else { 0.38 });
            cr.set_line_width(if hot { 1.6 } else { 1. });
            cr.stroke()?;
            let title = if !compact {
                title
            } else if i == 1 {
                "■"
            } else if paused {
                "▶"
            } else {
                "Ⅱ"
            };
            caption(cr, title, u + width / 2., v + height / 2., 13., ink);
        }
        buttons.set(rects);
    }
    Ok(())
}

fn badge(cr: &Context, [w, h]: Pos, at: Pos, text: &str, below: bool) -> Result<(), cairo::Error> {
    let layout = label_layout(cr, text, "Ubuntu Medium", 15., w - 40., 1);
    let (tw, th) = layout.pixel_size();
    let (bw, bh) = (f64::from(tw) + 24., f64::from(th) + 10.);
    let left = fit(at[0], bw, w);
    let top = fit(if below { at[1] } else { at[1] - bh }, bh, h);
    let rect = [left, top, bw, bh];
    shadow(cr, rect, 10.)?;
    rounded(cr, rect, 10.);
    let grad = LinearGradient::new(left, top, left + bw, top + bh);
    grad.add_color_stop_rgb(0., 0.36, 0.24, 0.87);
    grad.add_color_stop_rgb(1., 0.46, 0.24, 0.84);
    cr.set_source(&grad)?;
    cr.fill_preserve()?;
    color(cr, [213, 203, 255], 0.9);
    cr.set_line_width(1.3);
    cr.stroke()?;
    color(cr, [255; 3], 1.);
    cr.move_to(left + 12., top + 5.);
    pangocairo::functions::show_layout(cr, &layout);
    Ok(())
}

fn highlight(
    cr: &Context,
    [w, h]: Pos,
    [x, y, bw, bh]: Rect,
    tint: Rgb,
    label: Option<&str>,
) -> Result<(), cairo::Error> {
    let (left, top) = ((x - 5.).max(2.), (y - 5.).max(2.));
    let right = (x + bw + 5.).min(w - 2.);
    let bottom = (y + bh + 5.).min(h - 2.);
    if right <= left || bottom <= top {
        return Ok(());
    }
    let rect = [left, top, right - left, bottom - top];
    rounded(cr, rect, 11.);
    color(cr, tint, 0.09);
    cr.fill_preserve()?;
    for (width, alpha) in [(12., 0.06), (8., 0.14), (5., 0.24), (3., 1.)] {
        color(cr, tint, alpha);
        cr.set_line_width(width);
        cr.stroke_preserve()?;
    }
    cr.new_path();
    // Inset corner reflections leave the content untouched.
    let radius = 9.5_f64.min((right - left) / 3.).min((bottom - top) / 3.);
    cr.set_line_width(1.5);
    cr.set_line_cap(cairo::LineCap::Round);
    color(cr, [255; 3], 0.85);
    for (x, y, angle) in [
        (left, top, PI),
        (right, top, PI + FRAC_PI_2),
        (right, bottom, 0.),
        (left, bottom, FRAC_PI_2),
    ] {
        cr.save()?;
        cr.translate(x, y);
        cr.rotate(angle);
        cr.arc(-radius - 1.5, -radius - 1.5, radius, 0., FRAC_PI_2);
        cr.stroke()?;
        cr.restore()?;
    }
    if let Some(label) = label {
        let below = top < 45.;
        badge(
            cr,
            [w, h],
            [left, if below { bottom + 5. } else { top - 5. }],
            label,
            below,
        )?;
    }
    Ok(())
}

// A high-contrast compass beside the hotspot. Rotate the actual wheel
// vector, including diagonal touchpad input, in logical coordinates.
fn chevrons(cr: &Context, [w, h]: Pos, [x, y]: Pos, [dx, dy]: Pos) -> Result<(), cairo::Error> {
    if dx == 0. && dy == 0. {
        return Ok(());
    }
    let cx = fit(if x >= 54. { x - 51. } else { x + 36. }, 44., w) + 22.;
    let cy = fit(y - 22., 44., h) + 22.;
    cr.save()?;
    cr.translate(cx, cy);
    cr.arc(0., 0., 20., 0., TAU);
    color(cr, [34, 24, 76], 0.96);
    cr.fill_preserve()?;
    cr.set_line_width(2.);
    color(cr, [214, 205, 255], 1.);
    cr.stroke()?;
    cr.rotate(dy.atan2(dx));
    cr.set_line_cap(cairo::LineCap::Round);
    cr.set_line_join(cairo::LineJoin::Round);
    cr.set_line_width(3.5);
    for (offset, tint) in [(-1., [167, 146, 255]), (8., [255; 3])] {
        cr.move_to(offset - 7., -8.);
        cr.line_to(offset, 0.);
        cr.line_to(offset - 7., 8.);
        color(cr, tint, 1.);
        cr.stroke()?;
    }
    cr.restore()
}

fn arrow_path(cr: &Context) {
    cr.move_to(0., 0.);
    cr.curve_to(-0.4, -1.3, 0.7, -1.8, 1.9, -1.);
    cr.line_to(24., 12.5);
    cr.curve_to(25.7, 13.6, 25.1, 15.2, 23.5, 15.6);
    cr.line_to(13.9, 17.4);
    cr.line_to(8.7, 25.3);
    cr.curve_to(7.7, 26.8, 6.1, 26.7, 5.7, 24.8);
    cr.close_path();
}

fn cursor(
    cr: &Context,
    [w, h]: Pos,
    [x, y]: Pos,
    pulse: Option<f64>,
    label: Option<&str>,
    mirror: Option<(bool, bool)>,
) -> Result<(), cairo::Error> {
    if let Some(t) = pulse {
        let r = 9. + 31. * (1. - (1. - t).powi(2));
        let opacity = 1. - t * t;
        cr.arc(x, y, r, 0., TAU);
        color(cr, ACCENT, 0.24 * opacity);
        cr.fill_preserve()?;
        color(cr, ACCENT, 0.37 * opacity);
        cr.set_line_width(7.);
        cr.stroke_preserve()?;
        color(cr, [192, 177, 255], opacity);
        cr.set_line_width(2.6);
        cr.stroke()?;
        cr.arc(x, y, r * 0.70, 0., TAU);
        cr.set_line_width(1.4);
        color(cr, [255; 3], 0.86 * opacity);
        cr.stroke()?;
    }
    cr.save()?;
    cr.translate(x, y);
    let (flip_x, flip_y) = mirror.unwrap_or((x + 30. > w, y + 30. > h));
    let s = pulse.map_or(1., |t| 1. - 0.14 * (t * TAU).sin() * (1. - t));
    cr.scale(if flip_x { -s } else { s }, if flip_y { -s } else { s });
    cr.set_line_join(cairo::LineJoin::Round);
    cr.save()?;
    cr.translate(0., 2.);
    arrow_path(cr);
    for width in [9., 6., 4.] {
        cr.set_line_width(width);
        color(cr, [8, 6, 36], 0.17);
        cr.stroke_preserve()?;
    }
    cr.new_path();
    cr.restore()?;
    arrow_path(cr);
    cr.set_line_width(4.5);
    color(cr, [255; 3], 1.);
    cr.stroke_preserve()?;
    let grad = LinearGradient::new(0., 0., 16., 24.);
    grad.add_color_stop_rgb(0., 0.66, 0.52, 1.);
    grad.add_color_stop_rgb(0.55, 0.45, 0.31, 1.);
    grad.add_color_stop_rgb(1., 0.31, 0.15, 0.85);
    cr.set_source(&grad)?;
    cr.fill()?;
    cr.restore()?;
    if let Some(label) = label {
        let below = y + 82. < h;
        badge(
            cr,
            [w, h],
            [x + 17., if below { y + 34. } else { y - 35. }],
            label,
            below,
        )?;
    }
    Ok(())
}

impl Art {
    fn paint(
        &self,
        cr: &Context,
        window: Pos,
        view: Rect,
        ms: f64,
        occupied: &[Rect],
        reserved: Option<Rect>,
    ) -> Result<(), cairo::Error> {
        match self {
            Self::Marks(items) => marks(cr, window, items, reserved.as_slice()),
            Self::Consent {
                bounds,
                tint,
                prompt,
                buttons,
                pointer,
                ..
            } => {
                Self::Spotlight {
                    bounds: *bounds,
                    color: *tint,
                    note: None,
                    guided: true,
                }
                .paint(cr, window, view, ms, occupied, reserved)?;
                consent(cr, view, *bounds, *tint, prompt, buttons, *pointer)
            }
            Self::Spotlight {
                bounds,
                color: accent,
                note: message,
                ..
            } => {
                let [x, y, w, h] = *bounds;
                // Clip all ink, including the glow and card shadow, out of the aperture.
                cr.save()?;
                cr.rectangle(0., 0., window[0], window[1]);
                cr.rectangle(x, y, w, h);
                cr.set_fill_rule(cairo::FillRule::EvenOdd);
                cr.clip();
                cr.set_fill_rule(cairo::FillRule::Winding);
                color(cr, [5, 6, 14], 0.42);
                cr.paint()?;
                let rim = [x - 3., y - 3., w + 6., h + 6.];
                for (width, alpha) in [(25., 0.06), (16., 0.11), (10., 0.20), (5., 1.)] {
                    rounded(cr, rim, 7.);
                    color(cr, *accent, alpha);
                    cr.set_line_width(width);
                    cr.stroke()?;
                }
                rounded(cr, rim, 7.);
                color(cr, [255; 3], 0.9);
                cr.set_line_width(1.3);
                cr.stroke()?;
                if let Some(text) = message {
                    note(
                        cr,
                        window,
                        [x + w / 2., y + h / 2.],
                        [w / 2., h / 2. + 5.],
                        occupied,
                        reserved,
                        text,
                        None,
                    )?;
                }
                cr.restore()
            }
            Self::Status {
                text,
                tint,
                period,
                paused,
                buttons,
                pointer,
                ..
            } => status(
                cr,
                if view[2] > 0. && view[3] > 0. {
                    view
                } else {
                    [0., 0., window[0], window[1]]
                },
                if *paused == Some(Pause::Human) {
                    "Paused · Human control"
                } else {
                    text
                },
                if *paused == Some(Pause::Human) {
                    ROSE
                } else {
                    *tint
                },
                if *period > 0. {
                    (ms / period).fract()
                } else {
                    0.5
                },
                buttons.as_ref(),
                paused.is_some(),
                *pointer,
            ),
            Self::Box {
                bounds,
                color,
                label,
            } => highlight(cr, window, *bounds, *color, label.as_deref()),
            Self::Note {
                at,
                avoid,
                neighbors,
                text,
                number,
            } => {
                let obstacles = [neighbors.as_slice(), occupied].concat();
                note(cr, window, *at, *avoid, &obstacles, reserved, text, *number)
            }
            Self::Cursor {
                from,
                to,
                duration,
                ripple,
                trail,
                label,
                precision,
                scroll,
                aperture,
            } => {
                let tip = pointer_tip(*to, window, *precision);
                let path = |t| glide(*from, tip, t, *duration, window, *trail);
                let at = path(ms);
                if ms < *duration {
                    // Trace the very same curve as the hotspot. Taper both
                    // width and opacity, easing out at the destination.
                    let span = (duration * 0.34).min(88.);
                    let fade = ((duration - ms) / span).min(1.);
                    cr.set_line_cap(cairo::LineCap::Round);
                    let mut a = path(ms - span);
                    for i in 1..=20 {
                        let t = f64::from(i) / 20.;
                        let b = path(ms - span * (1. - t));
                        if a != b {
                            cr.move_to(a[0], a[1]);
                            cr.line_to(b[0], b[1]);
                            color(cr, [147, 123, 255], 0.1 * t * fade);
                            cr.set_line_width(2. + 9. * t);
                            cr.stroke_preserve()?;
                            color(cr, [192, 178, 255], 0.46 * t * t * fade);
                            cr.set_line_width(0.6 + 4. * t);
                            cr.stroke()?;
                        }
                        a = b;
                    }
                }
                let mut mirror = precision.then_some((tip[0] < to[0], tip[1] < to[1]));
                if let Some([x, y, w, h]) = *aperture {
                    cr.rectangle(0., 0., window[0], window[1]);
                    cr.rectangle(x, y, w, h);
                    cr.set_fill_rule(cairo::FillRule::EvenOdd);
                    cr.clip();
                    cr.set_fill_rule(cairo::FillRule::Winding);
                    mirror = Some((tip[0] <= x, tip[1] <= y));
                }
                if let Some(delta) = scroll {
                    chevrons(cr, window, at, *delta)?;
                }
                if *precision && ms < *duration {
                    let center = glide(*from, *to, ms, *duration, window, *trail);
                    let opacity = (1. - ms / duration).sqrt();
                    cr.arc(center[0], center[1], 3., 0., TAU);
                    color(cr, ACCENT, opacity);
                    cr.fill_preserve()?;
                    cr.set_line_width(1.6);
                    color(cr, [255; 3], opacity);
                    cr.stroke()?;
                }
                let t = (ms - duration) / RIPPLE_MS;
                cursor(
                    cr,
                    window,
                    at,
                    (*ripple && (0. ..1.).contains(&t)).then_some(t),
                    label.as_deref(),
                    mirror,
                )
            }
        }
    }
}

fn caption(cr: &Context, text: &str, x: f64, y: f64, px: f64, tint: Rgb) {
    let layout = label_layout(cr, text, "Ubuntu Bold", px, 320., 1);
    let (w, h) = layout.pixel_size();
    cr.move_to(
        (x - f64::from(w) / 2.).round(),
        (y - f64::from(h) / 2.).round(),
    );
    color(cr, tint, 1.);
    pangocairo::functions::show_layout(cr, &layout);
}

fn marks(
    cr: &Context,
    [w, h]: Pos,
    items: &[(Rect, bool)],
    reserved: &[Rect],
) -> Result<(), cairo::Error> {
    let mut placed: Vec<Rect> = Vec::new();
    for &([x, y, bw, bh], vision) in items {
        let tint = if vision { MINT } else { [167, 152, 255] };
        rounded(cr, [x - 1., y - 1., bw + 2., bh + 2.], 5.);
        color(cr, [14, 12, 32], 0.72);
        cr.set_line_width(3.5);
        cr.stroke_preserve()?;
        color(cr, tint, 1.);
        cr.set_line_width(2.);
        cr.stroke()?;
    }
    for (n, &([x, y, bw, bh], vision)) in items.iter().enumerate() {
        let tint = if vision { MINT } else { [188, 174, 255] };
        let dw = if n < 9 { 22. } else { 28. };
        let overlap = |a: f64, b: f64, [u, v, r, s]: Rect| {
            ((a + dw).min(u + r) - a.max(u)).max(0.) * ((b + 21.).min(v + s) - b.max(v)).max(0.)
        };
        // Choose a corner that leaves both the target and its neighbors legible.
        let (mut score, mut left, mut top) = (f64::INFINITY, 0., 0.);
        for (u, v) in [
            (x - 5., y - 20.),
            (x - dw + 1., y + bh / 2. - 10.),
            (x + bw - dw + 5., y - 20.),
            (x + bw - 1., y + bh / 2. - 10.),
            (x - 5., y + bh - 3.),
            (x + bw - dw + 5., y + bh - 3.),
        ] {
            let a = u.round().clamp(0., (w - dw).max(0.));
            let mut b = v.round().clamp(0., (h - 21.).max(0.));
            for &r in reserved {
                if overlap(a, b, r) > 0. {
                    b = (r[1] + r[3] + 2.).min((h - 21.).max(0.));
                }
            }
            let cost = placed
                .iter()
                .map(|&r| 1000. * overlap(a, b, r))
                .sum::<f64>()
                + items.iter().map(|&(r, _)| overlap(a, b, r)).sum::<f64>();
            if cost < score {
                (score, left, top) = (cost, a, b);
            }
        }
        let rect = [left, top, dw, 21.];
        placed.push(rect);
        rounded(cr, rect, 7.);
        color(cr, [18, 15, 37], 1.);
        cr.set_line_width(3.);
        cr.stroke_preserve()?;
        color(cr, tint, 1.);
        cr.fill()?;
        caption(
            cr,
            &(n + 1).to_string(),
            left + dw / 2.,
            top + 10.,
            14.,
            [18, 14, 39],
        );
    }
    Ok(())
}

fn consent(
    cr: &Context,
    [vx, vy, w, h]: Rect,
    [x, y, bw, bh]: Rect,
    tint: Rgb,
    prompt: &str,
    buttons: &Cell<[Rect; 2]>,
    pointer: Option<Pos>,
) -> Result<(), cairo::Error> {
    let width = (w - (w * 0.1).min(24.)).min(422.);
    let stacked = width < 152.;
    if width < 72. {
        return Err(cairo::Error::InvalidSize);
    }
    let (x, y) = (x - vx, y - vy);
    let layout = label_layout(
        cr,
        prompt,
        "Ubuntu Bold",
        if stacked { 15. } else { 19. },
        width - if stacked { 16. } else { 36. },
        if width < 240. { 6 } else { 3 },
    );
    // Never arm an approval whose question the user cannot read in full.
    if layout.is_ellipsized() {
        return Err(cairo::Error::InvalidSize);
    }
    let height = (if stacked { 157. } else { 111. }) + f64::from(layout.pixel_size().1);
    if height > h {
        return Err(cairo::Error::InvalidSize);
    }
    let left = vx + fit(x + bw / 2. - width / 2., width, w);
    let top = vy
        + fit(
            if h - y - bh >= height + 28. || h - y - bh > y {
                y + bh + 22.
            } else {
                y - height - 22.
            },
            height,
            h,
        );
    cr.save()?;
    cr.translate(left, top);
    let card = [0., 0., width, height];
    shadow(cr, card, 18.)?;
    rounded(cr, card, 18.);
    let gradient = LinearGradient::new(0., 0., width, height);
    gradient.add_color_stop_rgb(0., 0.17, 0.135, 0.30);
    gradient.add_color_stop_rgb(1., 0.054, 0.054, 0.115);
    cr.set_source(&gradient)?;
    cr.fill_preserve()?;
    color(cr, tint, 0.95);
    cr.set_line_width(1.6);
    cr.stroke()?;
    color(cr, [197, 183, 255], 1.);
    if stacked {
        caption(cr, "Waiting", width / 2., 24., 13., AMBER);
    } else {
        sparkle(cr, 26., 24., 10.)?;
        caption(cr, "SKYDIVE", 72., 24., 13., [219, 210, 255]);
    }
    if width >= 224. {
        rounded(cr, [width - 106., 12., 90., 24.], 12.);
        color(cr, AMBER, 0.14);
        cr.fill()?;
        color(cr, AMBER, 1.);
        cr.arc(width - 92., 24., 4., 0., TAU);
        cr.fill()?;
        caption(cr, "Waiting", width - 55., 24., 13., AMBER);
    }
    cr.move_to(if stacked { 8. } else { 18. }, 44.);
    color(cr, [255; 3], 1.);
    pangocairo::functions::show_layout(cr, &layout);
    let cy = height - 32.;
    let mut pills = [[0.; 4]; 2];
    for (i, (short, action, ink)) in [("Y", "Allow", MINT), ("N", "Deny", ROSE)]
        .iter()
        .enumerate()
    {
        let (cx, cy, pw) = if stacked {
            (width / 2., cy - 46. * (1 - i) as f64, width - 14.)
        } else {
            (width * (0.25 + 0.5 * i as f64), cy, width * 0.5 - 14.)
        };
        let px = cx - pw / 2.;
        pills[i] = [left + px, top + cy - 20., pw, 40.];
        let hot = pointer.is_some_and(|p| inside_pill(pills[i], p));
        rounded(cr, [px, cy - 20., pw, 40.], 20.);
        color(cr, *ink, if hot { 0.26 } else { 0.085 });
        cr.fill_preserve()?;
        color(cr, *ink, if hot { 1. } else { 0.48 });
        cr.set_line_width(if hot { 1.8 } else { 1. });
        cr.stroke()?;
        if pw < 92. {
            caption(cr, action, cx, cy, 13., *ink);
            continue;
        }
        let compact = pw < 151.;
        let keys = if compact {
            *short
        } else if i == 0 {
            "Enter / Y"
        } else {
            "Esc / N"
        };
        let kw = if compact { 25. } else { 64. };
        let kx = cx - 29.;
        rounded(cr, [kx - kw / 2., cy - 12., kw, 24.], 7.);
        color(cr, [241, 239, 255], 1.);
        cr.fill()?;
        caption(cr, keys, kx, cy, 13., [30, 25, 55]);
        caption(cr, action, cx + kw / 2. + 5., cy, 16., *ink);
    }
    buttons.set(pills);
    cr.restore()
}
