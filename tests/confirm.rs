// Run in Niri's headless test fixture with the agent patch applied.
use std::io::Read;
use std::os::unix::net::UnixStream;
use std::rc::Rc;
use std::time::Duration;

use niri_config::Config;
use niri_ipc::{AgentMark, AgentOverlay};
use smithay::utils::Point;

use super::Fixture;
use crate::layout::{HitType, LayoutElement as _};

#[test]
fn egl_confirm_mixed_outputs() {
    let config = Config::parse_mem(
        r#"
        animations { off; }
        layout { gaps 0; border { off; }; focus-ring { off; }; }
        output "headless-1" { scale 1.5; position x=0 y=0; }
        output "headless-2" { scale 2.0; position x=1280 y=0; }
        output "headless-3" { scale 1.25; position x=0 y=1152; }
    "#,
    )
    .unwrap();
    let mut f = Fixture::with_config(config);
    f.niri_state().backend.headless().add_renderer().unwrap();
    f.add_output(1, (1920, 1200));
    f.add_output(2, (2560, 1600));
    f.add_output(3, (1280, 800));
    for (n, scale, pos) in [
        (1, 1.5, (0., 0.)),
        (2, 2., (1280., 0.)),
        (3, 1.25, (0., 1152.)),
    ] {
        f.niri_focus_output(n);
        let id = f.add_client();
        let window = f.client(id).create_window();
        let surface = window.surface.clone();
        window.commit();
        f.roundtrip(id);
        let window = f.client(id).window(&surface);
        window.attach_new_buffer();
        window.set_size(900, 420);
        window.ack_last_and_commit();
        f.double_roundtrip(id);
        let output = f.niri_output(n);
        assert_eq!(output.current_scale().fractional_scale(), scale);
        let state = f.niri_state();
        let origin = state
            .niri
            .global_space
            .output_geometry(&output)
            .unwrap()
            .loc
            .to_f64();
        assert_eq!(origin, Point::from(pos));
        let (window, HitType::Input { win_pos }) = state
            .niri
            .contents_under(origin + Point::from((300., 200.)))
            .window
            .unwrap()
        else {
            panic!("no input surface")
        };
        let start = origin + win_pos + window.geometry().loc.to_f64();
        let wid = state.niri.layout.focus().unwrap().id().get();
        for (x, expected) in [(345., "click-allow\n"), (555., "click-deny\n")] {
            let (server, mut peer) = UnixStream::pair().unwrap();
            let server = Rc::new(server);
            state.move_cursor(start + Point::from((x, 246.)));
            state
                .agent_overlay(
                    Rc::downgrade(&server),
                    AgentOverlay {
                        gesture: None,
                        id: Some(wid),
                        app_ids: None,
                        owner: None,
                        ttl_ms: 5000,
                        tag: None,
                        mark: Some(AgentMark::Confirm {
                            bounds: [341., 300., 218., 56.],
                            prompt: "Proceed?".into(),
                            color: None,
                        }),
                    },
                )
                .unwrap();
            let mapped = state.niri.layout.focus().unwrap();
            let mut count = 0;
            state
                .backend
                .with_primary_renderer(|renderer| {
                    mapped.agent_scene.borrow_mut().render(
                        renderer,
                        Point::from((0., 0.)),
                        mapped.size(),
                        scale.into(),
                        1.,
                        &mut |_| count += 1,
                    );
                })
                .unwrap();
            assert!(count > 0);
            assert!(state.agent_prompt_pointer(false));
            state.move_cursor(start + Point::from((450., 246.)));
            assert!(!state.agent_prompt_pointer(true));
            state.move_cursor(start + Point::from((x, 246.)));
            std::thread::sleep(Duration::from_millis(510));
            assert!(state.agent_prompt_pointer(true));
            peer.set_read_timeout(Some(Duration::from_secs(1))).unwrap();
            let mut reply = vec![0; expected.len()];
            peer.read_exact(&mut reply).unwrap();
            assert_eq!(reply, expected.as_bytes());
            assert!(!state.agent_prompt_focused());
        }
    }
}
