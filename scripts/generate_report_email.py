#!/usr/bin/env python3
"""Generate the Woogles tournament report and email it.

Runs from GitHub Actions. Stats computation, aggregation, notes, and the report
template are all committed code in tournament_report.py (single source of truth,
shared with the interactive tournament-analysis skill — see its SKILL.md). The
only remaining LLM call writes the 2-4 sentence `## Summary` narrative from a
compact per-collection digest, and is cached per collection keyed on a content
hash of that digest so unchanged collections cost nothing to re-render.
"""
import json
import os
import smtplib
import sys
from datetime import datetime
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import anthropic
import markdown
import requests

import skill_graph as sg
import tournament_report as tr
import woogles_league as wl

CENTRAL = ZoneInfo("America/Chicago")
SENT_MARKER_PATH = "data/last-report-sent.txt"
SKILL_GRAPH_PATH = "reports/skill-graph.png"
SKILL_GRAPH_CID = "skill-graph"

# The charts after the first, each (cid, heading, alt text, metric, split, kind,
# whether to print its table, caption). All read the same per-event records;
# the first chart's table already carries every event's mistake-index total,
# so the timeline doesn't repeat it.
EXTRA_GRAPHS = (
    ("skill-timeline", "On a real date axis",
     "Mistake index per game by event, on a date axis",
     "mistake-index", "stage", "timeline", False,
     "The same per-event totals as the table above, placed by when each event was"
     " played. Marker area is games played; hollow markers are events with fewer"
     " than 10 games, whose averages are noisy."),
    ("skill-graph-types", "By mistake type",
     "Mistake index per game by event and mistake type",
     "mistake-index", "type", "bars", True,
     "The same totals, split by what kind of mistake each was: phony challenged"
     " off, word knowledge, missed bingo, endgame, strategy (win% lost beyond what"
     " equity explains), and offense or defense judgment."),
    ("skill-graph-types-win", "Win % lost, by mistake type",
     "Win probability lost per game by event and mistake type",
     "win-pct-lost", "type", "bars", True,
     "What each kind of mistake cost in win probability. Endgame turns are judged"
     " by BestBot in spread, not win%, so that segment is structurally near zero"
     " here - it does not mean the endgames were played well."),
)
DRY_RUN = os.environ.get("DRY_RUN", "").strip() == "1"

HTML_TEMPLATE = """\
<html>
<head>
<style>
  body {{ font-family: -apple-system, Helvetica, Arial, sans-serif; color: #1a1a1a; line-height: 1.5; max-width: 700px; }}
  h1 {{ font-size: 20px; border-bottom: 2px solid #333; padding-bottom: 6px; }}
  h2 {{ font-size: 16px; margin-top: 28px; color: #333; }}
  table {{ border-collapse: collapse; width: 100%; margin: 12px 0; font-size: 13px; }}
  th, td {{ border: 1px solid #ddd; padding: 6px 10px; text-align: left; }}
  th {{ background: #f4f4f4; }}
  tr:nth-child(even) {{ background: #fafafa; }}
  strong {{ color: #000; }}
  hr {{ border: none; border-top: 1px solid #ccc; margin: 32px 0; }}
  img {{ max-width: 100%; height: auto; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""

MODEL = "claude-sonnet-5"
DEFAULT_RECIPIENT = "magratheazaphod@gmail.com"
STATE_PATH = ".github/report-state.json"

EXAMPLE_SUMMARY = (
    "A best-of-three final against Nigel Richards that slipped away 1-2, with a lopsided "
    "−304 aggregate spread. Jesse actually played clean, disciplined Scrabble throughout — "
    "a 1.73 average mistakes score, 75% bingo find rate, and zero phonies — but a 685-point "
    "Round 1 onslaught dug a hole too deep to climb out of. The lone bright spot was a "
    "commanding Round 2 (563-417 on four bingos), while Nigel's near-flawless play (0.40 "
    "mistakes, 1.6% win% lost across the two annotated games) ultimately decided the match."
)


def load_state():
    if not os.path.exists(STATE_PATH):
        return {}
    with open(STATE_PATH) as f:
        return json.load(f)


def save_state(state):
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


def already_sent_today(today_str):
    if not os.path.exists(SENT_MARKER_PATH):
        return False
    with open(SENT_MARKER_PATH) as f:
        return f.read().strip() == today_str


def mark_sent(today_str):
    with open(SENT_MARKER_PATH, "w") as f:
        f.write(today_str)


def compute_collection(col, subject=None):
    """Run the deterministic module end-to-end for one collection.

    Returns (stats, agg, notes, digest, digest_hash).
    """
    is_subject = tr.make_is_subject(subject)
    games = [r for r in col["games"]
             if any(is_subject(p) for p in r["history"]["history"]["players"])]
    stats = [tr.compute_game(r, subject=subject) for r in games]
    stats.sort(key=lambda g: g["round"])
    tr.check_phony_words(stats)
    agg = tr.aggregate(stats)
    notes = tr.game_notes(stats)
    digest = tr.build_digest(stats, agg, notes, col["title"])
    return stats, agg, notes, digest, tr.digest_hash(digest)


def refresh_ci_identity_token():
    """Write a fresh GitHub Actions OIDC token for Claude API federation.

    In CI the Anthropic SDK authenticates by Workload Identity Federation: it
    exchanges the JWT in ANTHROPIC_IDENTITY_TOKEN_FILE for a short-lived token
    and re-reads the file on every refresh. GitHub's JWTs expire after ~5
    minutes and each can be exchanged only once, so fetch a new one right
    before every Claude call. Outside GitHub Actions (local runs use
    `ant auth login`) this does nothing.
    """
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    path = os.environ.get("ANTHROPIC_IDENTITY_TOKEN_FILE")
    if not (url and path):
        return
    resp = requests.get(
        url, params={"audience": "https://api.anthropic.com"},
        headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"},
        timeout=30,
    )
    resp.raise_for_status()
    with open(path, "w") as f:
        f.write(resp.json()["value"])


def generate_summary(client, digest, subject=None):
    """The only remaining LLM call — a small no-tools call over a compact digest.
    Returns None on API failure (caller renders without a Summary section)."""
    audience = "Jesse Day, the player" if subject is None else f"the recipient (about Woogles player {subject.get('real_name') or subject['nickname']}, not Jesse Day)"
    subject_note = (
        ""
        if subject is None
        else f"\n\nThis is a one-off report about {subject.get('real_name') or subject['nickname']}, not Jesse Day. Address the summary to {audience}."
    )
    prompt = f"""Here is a compact stats digest for one Woogles tournament collection:

<digest>
{digest}
</digest>
{subject_note}

Write a 2-4 sentence narrative summary of this tournament for the report's "## Summary" section. Be factual and specific: name opponents, cite the standout numbers from the digest. No headers, no meta-commentary, no mention of the digest or your methodology — this is prose for {audience}.

If the digest carries an "Errors:" block, spend one of your sentences on it: say which stage of the game (early / mid / pre-endgame / endgame) the win probability actually went in, whether missed bingos or ordinary play choices dominate, and name the single costliest error concretely (opponent, what was played, what was best). Report the stage breakdown as the digest states it — do not infer a pattern the numbers don't show.

Honour any "Challenge rule:" line in the digest — it constrains what is worth saying. In particular, under VOID no phony can be played, so phony counts are not a credit to anyone and mistakes scores are not comparable to challenge-rule events.

Example of the style and length to match (from a different tournament, do not reuse its content — note that its phony praise applies only because that event allowed phonies):
{EXAMPLE_SUMMARY}"""

    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=500,
            messages=[{"role": "user", "content": prompt}],
        )
        text_blocks = [b.text for b in response.content if b.type == "text"]
        return text_blocks[-1].strip() if text_blocks else None
    except Exception as e:  # noqa: BLE001
        # Deliberately broad: the Summary is the one optional, non-deterministic
        # part of the report, and no failure to write it — an API error, but also
        # a missing/!invalid key, which raises TypeError long before any request —
        # is worth losing the whole email over.
        print(f"Summary generation failed: {e}", file=sys.stderr)
        return None


def migrate_entry(uuid, entry, golden_col_lookup=None):
    """Zero-cost migration: an old {"report_md", "game_count"} entry becomes
    {"digest_hash", "summary_md"} using the collection's CURRENT data, no LLM call.
    Returns the migrated entry, or the original if it can't be migrated yet
    (collection not present in this run's snapshot)."""
    if "report_md" not in entry:
        return entry
    col = golden_col_lookup.get(uuid) if golden_col_lookup else None
    if not col:
        return entry
    _, _, _, digest, dhash = compute_collection(col)
    old_report_md = entry["report_md"]
    idx = old_report_md.find("## Summary")
    old_summary = old_report_md[idx + len("## Summary"):].strip() if idx != -1 else None

    return {
        "title": entry.get("title", col["title"]),
        "game_count": len(col["games"]),
        "digest_hash": dhash,
        "summary_md": old_summary,
        "reported_at": entry.get("reported_at"),
    }


def build_pending_note(pending):
    if not pending:
        return ""
    lines = "\n".join(f"- {p['title']}: {p['done']}/{p['total']} games analyzed" for p in pending)
    return f"\n\n---\n\n**Still being analyzed:**\n{lines}"


def build_skill_graph_section(collections, subject=None):
    """The cross-event skill graphs: ("## Skill Graph" markdown, [(cid, png)]),
    or ("", []). The stage-split bars first, then EXTRA_GRAPHS.

    Rendered once per run over every collection in the snapshot, not per
    collection — the whole point is the comparison between events. The markdown
    carries both the image and its numbers: the table is what a client that
    blocks images (and the plain-text alternative) is left with, and it is the
    non-visual reading of the chart besides. Never fatal — a chart is not worth
    losing the report over.
    """
    try:
        events = sg.build_events(collections, "mistake-index", subject=subject)
        if not events:
            return "", []
        if not sg.render(events, "mistake-index", SKILL_GRAPH_PATH):
            return "", []
        md = (
            "## Skill Graph\n\n"
            f"![Mistake index per game by event and game stage](cid:{SKILL_GRAPH_CID})\n\n"
            + sg.table_rows(events, "mistake-index")
            + "\n\nMistake index averaged per game, so events of different lengths compare;"
            " each bar is split by the stage of the game the mistakes came from."
        )
        images = [(SKILL_GRAPH_CID, SKILL_GRAPH_PATH)]
    except Exception as e:  # noqa: BLE001 — the chart is a bonus, not the report
        print(f"Skill graph unavailable: {e}", file=sys.stderr)
        return "", []
    # Each further chart gets its own try: losing one must not cost the others.
    for cid, heading, alt, metric, by, kind, table, caption in EXTRA_GRAPHS:
        try:
            events = sg.build_events(collections, metric, subject=subject, by=by)
            draw = sg.render_timeline if kind == "timeline" else sg.render
            path = f"reports/{cid}.png"
            if events and draw(events, metric, path):
                md += (f"\n\n### {heading}\n\n![{alt}](cid:{cid})\n\n"
                       + (sg.table_rows(events, metric) + "\n\n" if table else "")
                       + caption)
                images.append((cid, path))
        except Exception as e:  # noqa: BLE001
            print(f"{heading} graph unavailable: {e}", file=sys.stderr)
    return md, images


def send_email(body, recipient, subject, inline_images=()):
    """`inline_images` is [(cid, path)] — each referenced from the HTML as
    `cid:<cid>`, so the chart travels inside the message rather than as a link
    to somewhere the mail client cannot reach."""
    if DRY_RUN:
        print("=== DRY_RUN: email body ===", file=sys.stderr)
        print(body)
        return
    sender = os.environ["GMAIL_ADDRESS"]
    password = os.environ["GMAIL_APP_PASSWORD"]

    html_body = markdown.markdown(body, extensions=["tables", "nl2br"])

    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(body, "plain", "utf-8"))
    alternative.attach(MIMEText(HTML_TEMPLATE.format(body=html_body), "html", "utf-8"))

    images = [(cid, path) for cid, path in inline_images if os.path.exists(path)]
    if images:
        # related(alternative, image...) — the nesting order matters: an image
        # attached as a sibling of the text parts shows up as a download rather
        # than inline.
        msg = MIMEMultipart("related")
        msg.attach(alternative)
        for cid, path in images:
            with open(path, "rb") as f:
                img = MIMEImage(f.read(), _subtype="png")
            img.add_header("Content-ID", f"<{cid}>")
            img.add_header("Content-Disposition", "inline", filename=os.path.basename(path))
            msg.attach(img)
    else:
        msg = alternative

    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, password)
        server.send_message(msg)


def main():
    target_username = os.environ.get("TARGET_USERNAME", "").strip()
    target_collection_uuid = os.environ.get("TARGET_COLLECTION_UUID", "").strip()
    recipient = os.environ.get("RECIPIENT_EMAIL", "").strip() or DEFAULT_RECIPIENT
    one_off = bool(target_username or target_collection_uuid)

    today_str = datetime.now(CENTRAL).strftime("%Y-%m-%d")
    if not one_off and not DRY_RUN and already_sent_today(today_str):
        print(f"Already sent today's report ({today_str}) — skipping.", file=sys.stderr)
        return

    with open("data/woogles-snapshot.json") as f:
        full_snapshot = json.load(f)

    collections = full_snapshot.get("collections", [])
    pending = full_snapshot.get("pending", [])

    subject_identity = None
    if one_off:
        # A one-off request always reports current state in full — the cached-report
        # reuse below only applies to the recurring daily run.
        state = {}
        subject_identity = full_snapshot.get("target")
        if collections and not subject_identity:
            print("Could not resolve subject identity from game data — aborting.", file=sys.stderr)
            return
    else:
        state = load_state()

    if not collections and not pending:
        print("Nothing to report — skipping entirely.", file=sys.stderr)
        return

    col_by_uuid = {c["uuid"]: c for c in collections}

    # Zero-cost migration: old {"report_md", "game_count"} entries -> {"digest_hash", "summary_md"}.
    if not one_off:
        for uuid, entry in list(state.items()):
            state[uuid] = migrate_entry(uuid, entry, col_by_uuid)

    client = None
    report_sections = []
    updated_state = dict(state)

    # A collection can hold games the subject never played (a /live-commentary
    # event collection); those are not the subject's to report on.
    for c in collections:
        if not tr.collection_has_subject(c, subject_identity):
            print(f"Skipping '{c['title']}': the subject plays in none of its games.", file=sys.stderr)
    collections = [c for c in collections if tr.collection_has_subject(c, subject_identity)]

    for col in collections:
        prior = state.get(col["uuid"]) if not one_off else None

        stats, agg, notes, digest, dhash = compute_collection(col, subject=subject_identity)
        subject_display = "Jesse Day" if subject_identity is None else (
            subject_identity.get("real_name") or subject_identity["nickname"]
        )

        # League seasons get seed ordering and a cross-check against the division
        # standings. Never let a league lookup (which is live, unlike the rest of
        # this run) take down the whole email — degrade to a plain report.
        extras = {}
        try:
            extras = wl.report_extras(col["uuid"], stats, agg)
        except Exception as e:  # noqa: BLE001 — any failure here is non-fatal
            print(f"League extras unavailable for '{col['title']}': {e}", file=sys.stderr)
        # A league orders by seed, so its error-block labels must say so; the
        # default digest from compute_collection already labels by round.
        if extras.get("round_label"):
            digest = tr.build_digest(stats, agg, notes, col["title"],
                                     short_label=extras["round_label"])
            dhash = tr.digest_hash(digest)
        if extras.get("digest_line"):
            digest = f"{digest}\n{extras['digest_line']}"
            dhash = tr.digest_hash(digest)

        # A league season in progress gets its tables but no written summary. The
        # standing changes every day the season is running, so a daily summary is
        # both a Claude call per day and a paragraph that can only restate a
        # provisional position — Jesse asked for one summary, once the season is
        # done. `season_complete` is absent for everything that isn't a league,
        # which is why the default is True rather than False.
        hold_summary = extras.get("season_complete") is False
        summary_md = None
        if hold_summary:
            print(f"Season in progress for '{col['title']}' — "
                  "rendering without a summary until it finishes.", file=sys.stderr)
        elif prior and prior.get("digest_hash") == dhash and prior.get("summary_md"):
            print(f"Reusing cached summary for '{col['title']}' (digest unchanged)", file=sys.stderr)
            summary_md = prior["summary_md"]
        else:
            refresh_ci_identity_token()
            if client is None:
                client = anthropic.Anthropic()
            print(f"Generating summary for '{col['title']}' via Claude...", file=sys.stderr)
            summary_md = generate_summary(client, digest, subject=subject_identity)
            if summary_md is None:
                print(f"No summary for '{col['title']}' this run — rendering without one.", file=sys.stderr)

        report_md = tr.render_report(
            stats, agg, notes, col["title"], summary_md=summary_md,
            subject_display=subject_display,
            round_label=extras.get("round_label"),
            lead_sections=extras.get("lead_sections"),
            extra_sections=extras.get("sections"),
        )
        report_sections.append(report_md)

        if not one_off:
            updated_state[col["uuid"]] = {
                "title": col["title"],
                "game_count": len(col["games"]),
                "digest_hash": dhash,
                "summary_md": summary_md,
                "reported_at": today_str,
            }

    if not report_sections and not pending:
        print("No reportable collections this run — not sending an email.", file=sys.stderr)
        return

    summary = f"Woogles report: {len(report_sections)} collection{'s' if len(report_sections) != 1 else ''}"
    if pending:
        summary += f", {len(pending)} pending"
    summary += "."
    # The skill graph leads: it is the one cross-event view in the email, and the
    # question it answers ("am I getting better, and where") is the one worth
    # asking before reading any single tournament's tables.
    skill_graph_md, skill_graph_images = build_skill_graph_section(
        collections, subject=subject_identity)
    sections = ([skill_graph_md] if skill_graph_md else []) + report_sections
    body = summary + "\n\n" + "\n\n---\n\n".join(sections) + build_pending_note(pending)

    now = datetime.now(CENTRAL)
    date_str = f"{now.strftime('%A %B')} {now.day} {now.year}"
    display_name = subject_identity["real_name"] if one_off and subject_identity else None
    email_subject = (
        f"{display_name}'s Woogles report - {date_str}"
        if one_off
        else f"Magrathean's Woogles daily report - {date_str}"
    )

    print(f"Sending email to {recipient}...", file=sys.stderr)
    send_email(body, recipient, email_subject,
               inline_images=skill_graph_images)

    if one_off:
        print("Done.", file=sys.stderr)
        return

    if not DRY_RUN:
        mark_sent(today_str)
        save_state(updated_state)
    print("Done.", file=sys.stderr)


if __name__ == "__main__":
    main()
