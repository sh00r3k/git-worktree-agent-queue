"""Authenticated, read-only views of the local PM queue."""

from __future__ import annotations

import hmac
import json
import math
import re
import secrets
from collections import Counter, defaultdict
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from .config import load_config
from .naming import task_label
from .usage import hourly_usage

STATES = (
    "running",
    "waiting_user",
    "ready",
    "review",
    "blocked",
    "failed",
    "inbox",
    "done",
    "cancelled",
    "deferred",
)
SENSITIVE = re.compile(
    r"(?i)(?:bearer\s+\S+|(?:token|secret|password|api[_-]?key)\s*[=:]\s*\S+|(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{10,})"
)


def display(value, limit=500):
    return escape(SENSITIVE.sub("[redacted]", str(value or ""))[:limit])


def project_display(value, config):
    aliases = config.get("dashboard", {}).get("aliases", {})
    return display(aliases.get(str(value), value))


def link(label, **parameters):
    return f'<a href="?{escape(urlencode(parameters))}">{display(label)}</a>'


def duration(start, finish):
    end = datetime.fromisoformat(finish) if finish else datetime.now(UTC)
    seconds = max(0, int((end - datetime.fromisoformat(start)).total_seconds()))
    return f"{seconds // 60}m {seconds % 60}s"


def latest_report(run, config):
    directory = Path(config["paths"]["runs"]).expanduser()
    path = directory / f"{run['task_id']}-r{run['id']}.json"
    if not run["report_path"] or Path(run["report_path"]) != path:
        return {}
    try:
        if path.is_symlink() or path.stat().st_size > 1_000_000:
            return {}
        obj = json.loads(path.read_text())
        return obj if isinstance(obj, dict) else {}
    except (ValueError, OSError):
        return {}


def history(store, task, config):
    bits = [
        f"<h1>{display(task['label'])}</h1><h2>{display(task['title'])}</h2>",
        f"<p>{project_display(task['project'], config)} · {display(task['status'])}</p>",
    ]
    flow = store.task_details(task["id"]).get("workflow", {})
    if flow:
        bits.append("<h3>Workflow</h3><ol>")
        for step in flow["steps"]:
            bits.append(
                f"<li><b>{display(step['status'])}</b> · {display(step['role'])}<br>{display(step['goal'])}</li>"
            )
        bits.append("</ol>")
    for run in store.db.execute(
        "SELECT * FROM runs WHERE task_id=? ORDER BY id DESC", (task["id"],)
    ):
        report = latest_report(run, config)
        event = store.db.execute(
            "SELECT payload FROM events WHERE run_id=? AND type='worker-route' ORDER BY id DESC LIMIT 1",
            (run["id"],),
        ).fetchone()
        route = json.loads(event["payload"]) if event else report.get("route") or {}
        if not isinstance(route, dict):
            route = {}
        bits.append(
            f"<article><h3>Run {run['id']} · {display(run['status'])}</h3>"
            f"<small>{duration(run['started_at'], run['finished_at'])} · {display(route.get('role') or 'Role unrecorded')} · {display(route.get('model_id') or 'Model unrecorded')}</small>"
            f"<p>{display(report.get('summary') or run['error'])}</p>"
            + (
                f"<p>{display(report['question'])}</p>"
                if report.get("question")
                else ""
            )
            + "</article>"
        )
    bits.append("<h3>History</h3><ol>")
    for row in store.db.execute(
        "SELECT type,created_at,payload FROM events WHERE task_id=? ORDER BY id DESC",
        (task["id"],),
    ):
        data = json.loads(row["payload"])
        detail = data.get("question") or data.get("reason") or ""
        bits.append(
            f"<li><small>{display(row['created_at'])}</small> {display(row['type'])}<br>{display(detail)}</li>"
        )
    return "".join(bits) + "</ol>"


_FORM_KEY = secrets.token_bytes(32)


def form_token(kind, task, record):
    return hmac.new(_FORM_KEY, f"{kind}/{task}/{record}".encode(), "sha256").hexdigest()


def decision_card(task, row, payload, config):
    approval = row["type"] == "approval-requested"
    kind = "approval" if approval else "reply"
    record = payload["approval_id"] if approval else row["id"]
    task_id = task["id"]
    fields = {
        "kind": kind,
        "task": task_id,
        "record": str(record),
        "token": form_token(kind, task_id, record),
    }
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{display(v)}">'
        for k, v in fields.items()
    )
    if approval:
        buttons = '<button name="choice" value="approve">Approve</button> <button class="secondary" name="choice" value="reject">Reject</button>'
        controls = f'<form method="post">{hidden}{buttons}</form>'
        question = payload["reason"]
    else:
        question = payload["question"]
        controls = f'<details><summary>Write reply</summary><form method="post">{hidden}<label>Reply to {display(task_id)}<textarea name="answer" rows="3" required maxlength="4000"></textarea></label><button>Send reply</button></form></details>'
    return f'<article class="ticket"><div class="ticket-meta"><b>{project_display(task["project"], config)}</b> · {link(task["label"], task=task_id)} <span>{display(payload["action"]).capitalize() + " approval" if approval else "Question"}</span></div><h2>{display(question, 5000)}</h2>{controls}</article>'


def token_label(n):
    for scale, suffix in ((1_000_000, "M"), (1_000, "k")):
        if n >= scale:
            return f"{n / scale:.1f}".removesuffix(".0") + suffix
    return str(n)


def usage_panel(store, config, focus, projects, window="24h"):
    hours = 168 if window == "7d" else 24
    buckets, totals, missing = hourly_usage(store, config, hours=hours)
    view = {"view": "overview", "window": window}
    names = sorted(totals)
    if focus not in totals:
        focus = None
    choices = []
    for value in ("24h", "7d"):
        params = {**view, "window": value}
        if focus:
            params["series"] = focus
        choices.append(f"<b>{value}</b>" if value == window else link(value, **params))
    # Stream the panel's styles too, so already-open TV tabs adopt this layout.
    style = Path(__file__).with_name("token-chart.css").read_text()
    header = (
        '<section class="usage"><style>'
        + style
        + '</style><div class="usage-head"><h2>Project tokens</h2><small>Hourly · UTC</small><span class="token-window">'
        + " / ".join(choices)
        + "</span></div>"
    )
    if not names:
        return (
            header + "<p>No token reports from PM agents in this window.</p></section>"
        )
    shown = [focus] if focus else names
    peak = max(1, max(max(totals[name].values()) for name in shown))
    step = max(1, 10 ** (math.floor(math.log10(peak)) - 1))
    ceiling = math.ceil(peak / step) * step
    plot, legend = [], []
    for index, name in enumerate(names):
        series = totals[name]
        color = f"series-{index % 12}"
        commands, dots = [], []
        move = True
        if name in shown:
            for i, hour in enumerate(buckets):
                if hour in missing.get(name, ()) and hour not in series:
                    move = True
                    continue
                count = series[hour]
                x, y = 4 + i * 588 / (hours - 1), 97 - 94 * count / ceiling
                point = f"{x:.2f},{y:.2f}"
                commands.append(("M" if move else "L") + point)
                move = False
                tip = f"{project_display(name, config)} · {hour:%d %b %H:00} UTC · {count:,} reported tokens"
                if hour in series:
                    dots.append(
                        f'<circle cx="{x:.2f}" cy="{y:.2f}" r="2.8"><title>{tip}</title></circle>'
                    )
            plot.append(
                f'<g class="{color}"><path d="{" ".join(commands)}"/>{"".join(dots)}</g>'
            )
        href = "?" + urlencode({**view, **({"series": name} if name != focus else {})})
        legend.append(
            f'<a href="{escape(href)}" class="{color}" aria-label="{"Show all projects" if name == focus else "Focus " + project_display(name, config)}">'
            f"<i></i><span>{project_display(name, config)}</span><b>{token_label(sum(series.values()))}</b></a>"
        )
    unreported = sorted(set(projects) - set(names))
    notes = "Reported input and output, including cache and reasoning, from PM planning, workers, reviews and scheduled assessments. The current UTC hour is partial."
    if missing:
        notes += (
            " Some calls lack usage reports for "
            + ", ".join(project_display(k, config) for k in sorted(missing))
            + "."
        )
    if unreported:
        notes += (
            " No reports in this window for "
            + ", ".join(project_display(k, config) for k in unreported)
            + "."
        )
    return (
        header
        + '<div class="usage-body"><div class="token-axes"><div class="y-axis">'
        + f"<span>{token_label(ceiling)}</span><span>{token_label(ceiling // 2)}</span><span>0</span></div>"
        + '<svg viewBox="0 0 596 100" preserveAspectRatio="none" role="img" aria-label="Reported tokens per project per UTC hour">'
        + '<path class="gridline" d="M4 3H592 M4 50H592 M4 97H592"/>'
        + "".join(plot)
        + '</svg><div class="x-axis">'
        + "".join(
            f'<span style="left:{(4 + i * 588 / (hours - 1)) / 596 * 100:.3f}%">{buckets[i].strftime("%H:%M" if hours == 24 else "%d %b")}</span>'
            for i in (
                [0, 6, 12, 18, 23] if hours == 24 else [0, 28, 56, 84, 112, 140, 167]
            )
        )
        + '</div></div><div class="usage-legend"><small>'
        + (link("All projects", **view) if focus else f"{window} totals")
        + "</small>"
        + "".join(legend)
        + "</div></div>"
        + '<button class="usage-info" popovertarget="usage-notes">Reporting coverage</button>'
        + f'<div popover id="usage-notes" class="usage-notes">{notes}</div></section>'
    )


def dashboard_brief(store, config):
    brief = store.brief()
    hidden = config.get("dashboard", {}).get("hidden_projects", ())
    for state, rows in brief["tasks"].items():
        brief["tasks"][state] = [row for row in rows if row["project"] not in hidden]
    return brief


def overview(store, config, focus=None, window="24h"):
    brief = dashboard_brief(store, config)
    hidden = json.dumps(config.get("dashboard", {}).get("hidden_projects", []))
    tasks = brief["tasks"]
    last_day = "julianday(started_at) >= julianday('now') - 1"
    runs = list(
        store.db.execute(
            f"SELECT r.status,r.started_at FROM runs r JOIN tasks t ON t.id=r.task_id WHERE {last_day} AND t.project NOT IN (SELECT value FROM json_each(?)) ORDER BY started_at",
            (hidden,),
        )
    )
    counts = [0] * 24
    for run in runs:
        age = datetime.now(UTC) - datetime.fromisoformat(run["started_at"])
        counts[max(0, min(23, 23 - int(age.total_seconds() // 3600)))] += 1
    peak = max(max(counts), 1)
    bars = "".join(
        f'<rect x="{i * 10}" y="{42 - 40 * n / peak:.1f}" width="7" height="{max(1, 40 * n / peak):.1f}"><title>{23 - i} hours ago · {n} starts</title></rect>'
        for i, n in enumerate(counts)
    )
    cards = []
    incidents = []
    for t in tasks["waiting_user"]:
        row = store.db.execute(
            "SELECT id,type,payload FROM events WHERE task_id=? AND type IN ('input-requested','approval-requested') ORDER BY id DESC LIMIT 1",
            (t["id"],),
        ).fetchone()
        payload = json.loads(row["payload"]) if row else {}
        if not row or str(payload.get("question", "")).startswith("Triage failed:"):
            incidents.append(
                (t, payload.get("question") or "Waiting without an open question")
            )
            continue
        if row["type"] == "approval-requested":
            approval = store.get_approval(payload["approval_id"])
            if not approval or approval["status"] != "pending":
                incidents.append((t, "Waiting after an approval decision"))
                continue
        approval_requested = row["type"] == "approval-requested"
        action = (
            payload["action"].capitalize() + " approval"
            if approval_requested
            else "Reply"
        )
        label = t["title"] if approval_requested else payload["question"]
        card = decision_card(t, row, payload, config)
        cards.append(
            (
                row["type"] != "approval-requested",
                f'<div class="board-row"><button class="inspect" popovertarget="dec-{t["id"]}"><small>{display(action)} · {display(t["label"])}</small><span title="{display(label)}">{display(label)}</span></button><div popover id="dec-{t["id"]}" class="overlay"><button class="close" popovertarget="dec-{t["id"]}" popovertargetaction="hide" aria-label="Close decision">×</button>{card}</div></div>',
            )
        )
    cards.sort(key=lambda item: item[0])
    projects = defaultdict(Counter)
    for state, items in tasks.items():
        for task in items:
            projects[task["project"]][state] += 1
    html = [
        '<div class="wall"><div class="headline"><div><small>PM DISPATCHER</small><h1>'
        + ("Paused" if brief["paused"] else "Operations board")
        + '</h1></div><div class="trend"><div><strong>'
        + str(len(runs))
        + '</strong><small> starts / 24h</small></div><svg viewBox="0 0 240 45" preserveAspectRatio="none" role="img" aria-label="Worker starts per hour">'
        + bars
        + '</svg></div></div><div class="lanes">'
    ]
    for state, label in (
        ("inbox", "Inbox"),
        ("ready", "Queued"),
        ("running", "Running"),
        ("review", "In review"),
        ("waiting_user", "Waiting"),
        ("blocked", "Blocked"),
        ("failed", "Failed"),
        ("done", "Done"),
    ):
        html.append(
            f'<a class="lane {state}" href="?view=queue&amp;state={state}"><span>{label}</span><strong>{len(tasks[state])}</strong></a>'
        )
    html.append(
        '</div><div class="panels"><section class="portfolio"><h2>Project load</h2><div class="scroll"><table><thead><tr><th>Project</th><th>Open</th><th>Wait</th><th>Issues</th></tr></thead><tbody>'
    )
    for name, counter in sorted(
        projects.items(),
        key=lambda item: (
            -(
                item[1].total()
                - item[1]["done"]
                - item[1]["cancelled"]
                - item[1]["deferred"]
            ),
            item[0],
        ),
    ):
        numbers = (
            counter.total()
            - counter["done"]
            - counter["cancelled"]
            - counter["deferred"],
            counter["waiting_user"],
            counter["blocked"] + counter["failed"],
        )
        html.append(
            f"<tr><th>{project_display(name, config)}</th>"
            + "".join(f"<td>{v or '–'}</td>" for v in numbers)
            + "</tr>"
        )
    html.append(
        '</tbody></table></div></section><section class="decisions"><h2>Decisions <em>'
        + str(len(cards))
        + '</em></h2><div class="scroll">'
    )
    html.extend(card for _, card in cards)
    if not cards:
        html.append("<p>All decisions cleared.</p>")
    html.append(
        '</div></section><section class="dispatch"><h2>Worker dispatch</h2><div class="scroll">'
    )
    if not tasks["running"]:
        html.append('<p class="idle">Workers idle</p>')
    for state in ("running", "ready", "review"):
        for t in tasks[state]:
            html.append(
                f'<div class="board-row"><small>{display(state)} · {display(t["dispatch_policy"])} · {display(t["label"])}</small>{link(t["title"], task=t["id"])}</div>'
            )
    html.append(
        '</div></section><section class="exceptions"><h2>Issues by project</h2><div class="scroll">'
    )
    for name, counter in sorted(
        projects.items(), key=lambda i: -(i[1]["blocked"] + i[1]["failed"])
    ):
        total = counter["blocked"] + counter["failed"]
        if total:
            html.append(
                f'<div class="issue"><b>{project_display(name, config)}</b><span>{counter["blocked"]} blocked · {counter["failed"]} failed</span></div>'
            )
    for task, _reason in incidents:
        html.append(
            f'<div class="issue">{link(task["label"] + " · investigation", task=task["id"])}</div>'
        )
    html.append(
        '</div></section><section class="outcomes"><h2>Latest results</h2><div class="scroll">'
    )
    for r in store.db.execute(
        "SELECT t.id,t.project,t.title,t.kind,t.type_code,t.codename,r.status,r.finished_at FROM tasks t JOIN runs r ON r.id=(SELECT MAX(id) FROM runs WHERE task_id=t.id AND finished_at IS NOT NULL) WHERE t.project NOT IN (SELECT value FROM json_each(?)) ORDER BY r.finished_at DESC,r.id DESC LIMIT 8",
        (hidden,),
    ):
        html.append(
            f'<div class="board-row"><small>{display(r["finished_at"][11:16])} UTC · {display(r["status"])} · {display(task_label(r))}</small>{link(r["title"], task=r["id"])}</div>'
        )
    html.extend(
        (
            "</div></section>",
            usage_panel(store, config, focus, projects, window),
            "</div></div>",
        )
    )
    return "".join(html)


def content_for(store, query, config=None):
    if config is None:
        config = load_config()
    task_id = (query.get("task") or [""])[0]
    if task_id:
        task = store.get_task(task_id)
        content = history(store, task, config) if task else "<h1>Task not found</h1>"
    elif query.get("view") != ["queue"]:
        window = "7d" if query.get("window") == ["7d"] else "24h"
        content = overview(store, config, (query.get("series") or [None])[0], window)
        saved = (query.get("saved") or [""])[0]
        if (
            re.fullmatch(r"Q[0-9]+", saved)
            and store.db.execute(
                "SELECT 1 FROM events WHERE task_id=? AND type IN ('input-provided','approval:approved','approval:rejected') LIMIT 1",
                (saved,),
            ).fetchone()
        ):
            content = (
                '<p role="status" class="receipt">Decision recorded · '
                + link(saved, task=saved)
                + "</p>"
                + content
            )
    else:
        brief = dashboard_brief(store, config)
        content = (
            "<h1>Agent queue</h1><p>"
            + ("Dispatcher paused" if brief["paused"] else "Dispatch enabled")
            + "</p>"
        )
        selected = (query.get("state") or ["all"])[0]
        if selected != "all":
            content += "<p>" + link("Show all tasks", view="queue") + "</p>"
        for state in STATES:
            if selected not in ("all", state) and not (
                selected == "issues" and state in ("failed", "blocked")
            ):
                continue
            tasks = brief["tasks"][state]
            if not tasks and selected not in ("issues", state) and state != "running":
                continue
            content += f"<section><h2>{state.replace('_', ' ').title()} <small>{len(tasks)}</small></h2>"
            for t in tasks:
                reason = ""
                if state in ("blocked", "failed"):
                    ev = store.db.execute(
                        "SELECT payload FROM events WHERE task_id=? AND type IN ('status:blocked','run:blocked','run:failed','lease-expired','approval:rejected') ORDER BY id DESC LIMIT 1",
                        (t["id"],),
                    ).fetchone()
                    payload = json.loads(ev[0]) if ev else {}
                    reason = (
                        payload.get("reason")
                        or payload.get("error")
                        or (t.get("latest_run") or {}).get("error")
                        or "No reason recorded"
                    )
                content += (
                    f'<div class="row"><small>{display(t["label"])}</small><div>{link(t["title"], task=t["id"])}'
                    + (f"<p>{display(reason, 350)}</p>" if reason else "")
                    + "</div></div>"
                )
            if not tasks:
                content += "<p>No tasks in this state.</p>"
            content += "</section>"
    return content


def clock_text():
    return datetime.now(UTC).strftime("%H:%M:%S UTC")


def render(store, query, config=None):
    content = content_for(store, query, config)
    stamp = clock_text()
    return (
        Path(__file__)
        .with_name("dashboard.html")
        .read_text()
        .replace("{{wall_css}}", Path(__file__).with_name("wall.css").read_text())
        .replace("{{live_js}}", Path(__file__).with_name("dashboard.js").read_text())
        .replace("{{stamp}}", stamp)
        .replace("{{content}}", content)
    ).encode()
