//! fleet-tui [DIR] [--export FILE]
//! DIR is one fleet run (fleet-runs/gvpn-e2e-<time>) or the fleet-runs directory, where it follows the newest run.
//! Keys: j/k or arrows select, Enter details, e export to <run>/fleet-tui.md, q quit.

mod fleet;

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use anyhow::{Result, bail};
use chrono::Utc;
use ratatui::crossterm::event::{self, Event, KeyCode, KeyEventKind};
use ratatui::layout::{Constraint, Layout};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Cell, Paragraph, Row, Table, TableState};
use ratatui::{DefaultTerminal, Frame};

use fleet::{Cache, Client, Fleet};

const REFRESH: Duration = Duration::from_secs(2);

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let export = args
        .iter()
        .position(|a| a == "--export")
        .map(|i| args.get(i + 1).cloned());
    let dir = args.iter().enumerate().find(|(i, a)| {
        !a.starts_with("--")
            && export
                .as_ref()
                .is_none_or(|_| args[i.saturating_sub(1)] != "--export")
    });
    let root = PathBuf::from(dir.map(|(_, a)| a.as_str()).unwrap_or("fleet-runs"));
    if !root.is_dir() {
        bail!(
            "{} is not a directory (a fleet run, or fleet-runs to follow the newest)",
            root.display()
        );
    }
    if let Some(out) = export {
        let Some(out) = out else {
            bail!("--export needs a file")
        };
        let f = fleet::load(&fleet::newest_run(&root), &mut Cache::default());
        std::fs::write(&out, fleet::markdown(&f, Utc::now()))?;
        println!("{out}: {}", fleet::status(&f, Utc::now()));
        return Ok(());
    }
    let result = run(ratatui::init(), &root);
    ratatui::restore();
    result
}

struct App {
    root: PathBuf,
    run: PathBuf,
    cache: Cache,
    fleet: Fleet,
    table: TableState,
    details: bool,
    message: String,
}

fn run(mut term: DefaultTerminal, root: &Path) -> Result<()> {
    let run = fleet::newest_run(root);
    let mut cache = Cache::default();
    let fleet = fleet::load(&run, &mut cache);
    let mut app = App {
        root: root.into(),
        run,
        cache,
        fleet,
        table: TableState::default().with_selected(0),
        details: false,
        message: String::new(),
    };
    let mut last = Instant::now();
    loop {
        term.draw(|f| draw(f, &mut app))?;
        if event::poll(Duration::from_millis(250))?
            && let Event::Key(k) = event::read()?
            && k.kind == KeyEventKind::Press
        {
            let n = app.fleet.clients.len().max(1);
            let i = app.table.selected().unwrap_or(0);
            match k.code {
                KeyCode::Char('q') | KeyCode::Esc => return Ok(()),
                KeyCode::Down | KeyCode::Char('j') => app.table.select(Some((i + 1).min(n - 1))),
                KeyCode::Up | KeyCode::Char('k') => app.table.select(Some(i.saturating_sub(1))),
                KeyCode::Enter => app.details = !app.details,
                KeyCode::Char('e') => {
                    let out = app.run.join("fleet-tui.md");
                    app.message =
                        match std::fs::write(&out, fleet::markdown(&app.fleet, Utc::now())) {
                            Ok(()) => format!("exported {}", out.display()),
                            Err(e) => format!("export failed: {e}"),
                        };
                }
                _ => {}
            }
        }
        if last.elapsed() >= REFRESH {
            let newest = fleet::newest_run(&app.root);
            if newest != app.run {
                app.run = newest;
                app.cache = Cache::default();
            }
            app.fleet = fleet::load(&app.run, &mut app.cache);
            last = Instant::now();
        }
    }
}

fn verdict_style(v: &str) -> Style {
    match v {
        "PASS" => Style::new().fg(Color::Green),
        "FAIL" => Style::new().fg(Color::Red),
        "MISSING" | "INCONCLUSIVE" => Style::new().fg(Color::Yellow),
        _ => Style::new().fg(Color::Cyan),
    }
}

fn draw(frame: &mut Frame, app: &mut App) {
    let f = &app.fleet;
    let details = if app.details {
        Constraint::Percentage(45)
    } else {
        Constraint::Length(0)
    };
    let [head, sum, table, detail, foot] = Layout::vertical([
        Constraint::Length(4),
        Constraint::Length(7),
        Constraint::Min(5),
        details,
        Constraint::Length(1),
    ])
    .areas(frame.area());

    let status = fleet::status(f, Utc::now());
    let state_color = verdict_style(f.verdict.as_deref().unwrap_or("Running"));
    let title = format!(
        " {} ",
        f.dir.file_name().and_then(|n| n.to_str()).unwrap_or("?")
    );
    let info = format!(
        "network {} · duration {} · client {} · {} · stagger {} · geo {}",
        f.spec_str("network"),
        f.spec_str("duration"),
        f.spec_str("client_version"),
        f.personas(),
        f.spec_str("stagger"),
        f.spec_str("geo_dispersion")
    );
    frame.render_widget(
        Paragraph::new(vec![
            Line::styled(status, state_color.add_modifier(Modifier::BOLD)),
            Line::raw(info),
        ])
        .block(Block::bordered().title(title)),
        head,
    );

    let mut lines: Vec<Line> = fleet::summary_lines(f).into_iter().map(Line::raw).collect();
    let launches = f
        .launches
        .iter()
        .map(|l| format!("{} {}", l.workflow.as_deref().unwrap_or(&l.log), l.state))
        .collect::<Vec<_>>();
    lines.insert(
        0,
        Line::raw(format!(
            "launches: {}",
            if launches.len() > 4 {
                summarize_states(f)
            } else {
                launches.join(" · ")
            }
        )),
    );
    frame.render_widget(
        Paragraph::new(lines).block(Block::bordered().title(" summary ")),
        sum,
    );

    let rows = f.clients.iter().map(|c| {
        let cells = fleet::row(c);
        let style = verdict_style(&c.verdict);
        Row::new(cells.into_iter().enumerate().map(|(i, s)| {
            if i == 2 {
                Cell::from(s).style(style)
            } else {
                Cell::from(s)
            }
        }))
    });
    let mut widths = [22, 12, 12, 25, 26, 12, 8, 12, 6, 11, 0].map(Constraint::Length);
    widths[10] = Constraint::Fill(1);
    let header = Row::new(fleet::COLUMNS).style(Style::new().add_modifier(Modifier::BOLD));
    let t = Table::new(rows, widths)
        .header(header)
        .block(Block::bordered().title(format!(
            " clients {}/{} ",
            f.clients.len(),
            f.expected().map(|n| n.to_string()).unwrap_or("?".into())
        )))
        .row_highlight_style(Style::new().add_modifier(Modifier::REVERSED));
    frame.render_stateful_widget(t, table, &mut app.table);

    if app.details
        && let Some(c) = app.table.selected().and_then(|i| f.clients.get(i))
    {
        frame.render_widget(client_details(c), detail);
    }
    let keys = "j/k select · Enter details · e export .md · q quit";
    frame.render_widget(
        Line::from(vec![
            Span::raw(keys),
            Span::styled(format!("   {}", app.message), Style::new().fg(Color::Green)),
        ]),
        foot,
    );
}

fn summarize_states(f: &Fleet) -> String {
    let mut counts: Vec<(String, usize)> = vec![];
    for l in &f.launches {
        match counts.iter_mut().find(|(s, _)| *s == l.state) {
            Some((_, n)) => *n += 1,
            None => counts.push((l.state.clone(), 1)),
        }
    }
    counts
        .iter()
        .map(|(s, n)| format!("{n} {s}"))
        .collect::<Vec<_>>()
        .join(" · ")
}

fn client_details(c: &Client) -> Paragraph<'static> {
    let mut lines = vec![
        Line::styled(
            format!(
                "{} · {} · {} · seed {} · {}",
                c.id, c.persona, c.verdict, c.seed, c.why
            ),
            verdict_style(&c.verdict),
        ),
        Line::raw(format!("phases: {}", c.phases.join(" | "))),
        Line::raw(format!(
            "Curvy: deposits {} aggregated {} flush failed {} not-in-tree {} · buffered->aggregated p50/p95 {}",
            c.curvy.buffered,
            c.curvy.aggregated,
            c.curvy.failed,
            c.curvy.not_in_tree,
            fleet::p50_p95(&c.curvy.wait_s)
        )),
        Line::raw(format!(
            "reconnect triggers (worker log): {}",
            if c.reconnects.is_empty() {
                "none".into()
            } else {
                c.reconnects.join(" · ")
            }
        )),
        Line::raw(""),
    ];
    for e in &c.events {
        let secs = e
            .secs
            .map(|s| format!("{s:6.1}s"))
            .unwrap_or_else(|| "       ".into());
        let style = if e.outcome == "ok" {
            Style::new()
        } else {
            verdict_style(if e.outcome == "fail" {
                "FAIL"
            } else {
                "MISSING"
            })
        };
        lines.push(Line::styled(
            format!(
                "{} {:<16} {:<9} {:<28} {secs}  {}",
                e.ts, e.action, e.outcome, e.exit, e.note
            ),
            style,
        ));
    }
    Paragraph::new(lines).block(Block::bordered().title(" details "))
}

#[cfg(test)]
mod tests {
    use super::*;
    use ratatui::{Terminal, backend::TestBackend};

    /// FLEET_DIR=<run> cargo test -- --ignored --nocapture: prints the screen of a real run
    #[test]
    #[ignore]
    fn render_a_real_run() {
        let run = PathBuf::from(std::env::var("FLEET_DIR").unwrap());
        let mut cache = Cache::default();
        let fleet = fleet::load(&run, &mut cache);
        let mut app = App {
            root: run.clone(),
            run,
            cache,
            fleet,
            table: TableState::default().with_selected(3),
            details: true,
            message: String::new(),
        };
        let mut term = Terminal::new(TestBackend::new(190, 60)).unwrap();
        term.draw(|f| draw(f, &mut app)).unwrap();
        let buf = term.backend().buffer();
        for y in 0..buf.area.height {
            println!(
                "{}",
                (0..buf.area.width)
                    .map(|x| buf[(x, y)].symbol())
                    .collect::<String>()
                    .trim_end()
            );
        }
    }
}
