"""Weekly "what's new on Woogles" digest: merged PRs + Discord reaction -> draft post.

Pulls PRs merged across Woogles' repos over the last week, 4 weeks and 13 weeks
(all ending last Sunday - weeks run Monday-Sunday), has Claude label each one
(feature / improvement / fix / infra / docs / release), counts them, reads the
week's Discord chatter in a handful of channels, and asks Claude for a short
draft blog post. Emails the draft, the stats and the linked feature list to
CHANGELOG_RECIPIENTS (comma-separated; a secret, since this repo is public).

Env:
  GITHUB_TOKEN          any token that can read public repos (CI: the job token;
                        locally falls back to `gh auth token`)
  DISCORD_TOKEN         read-only bot token; unset skips the Discord section
  CHANGELOG_RECIPIENTS  who gets it; DRY_RUN=1 prints instead of sending
  AS_OF                 optional YYYY-MM-DD; the report covers weeks ending the
                        Sunday before it (default: today)
"""

import json
import os
import subprocess
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import anthropic
import requests

from generate_report_email import MODEL, refresh_ci_identity_token, send_email

REPOS = [
    "woogles-io/liwords",
    "woogles-io/liwords-static",
    "woogles-io/liwords-scalawags",
    "woogles-io/open-protocols",
    "domino14/macondo",
    "domino14/word-golib",
    "domino14/Webolith",
    "domino14/word_db_server",
    "domino14/word-game-lexica",
]
# Where players talk about what shipped. Reads are sequential, capped, and
# run once a week: the bot is a guest on a volunteer-run server.
DISCORD_CHANNELS = {
    "769344082543509554": "announcements",
    "768500754654429275": "general",
    "1505269954914816000": "user-testing",
    "778469677588283403": "tech-general",
    "1436482874714095717": "woogleague",
    "1208490251644047372": "club-tournament-talk",
}
DISCORD_PAGES_PER_CHANNEL = 5
CATEGORIES = ["feature", "improvement", "fix", "infra", "docs", "release"]
DRY_RUN = os.environ.get("DRY_RUN") == "1"


def windows(as_of):
    """(start, end) dates for week/month/quarter, all ending the last Sunday before as_of."""
    end = as_of - timedelta(days=as_of.weekday() + 1)  # last Sunday
    return {name: (end - timedelta(weeks=n) + timedelta(days=1), end)
            for name, n in (("week", 1), ("month", 4), ("quarter", 13))}


def github_token():
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        return tok
    return subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()


def fetch_prs(start, end):
    hdrs = {"Authorization": f"Bearer {github_token()}", "Accept": "application/vnd.github+json"}
    prs = []
    for repo in REPOS:
        page = 1
        while True:
            r = requests.get(
                "https://api.github.com/search/issues",
                params={"q": f"repo:{repo} is:pr is:merged merged:{start}..{end}",
                        "per_page": 100, "page": page, "sort": "created"},
                headers=hdrs, timeout=60,
            )
            r.raise_for_status()
            items = r.json()["items"]
            for it in items:
                if it["user"]["type"] == "Bot":
                    continue
                prs.append({
                    "id": f"{repo.split('/')[1]}#{it['number']}",
                    "repo": repo,
                    "title": it["title"],
                    "body": (it.get("body") or "")[:400],
                    "author": it["user"]["login"],
                    "merged": it["pull_request"]["merged_at"][:10],
                    "url": it["html_url"],
                })
            if len(items) < 100 or page == 10:  # search caps at 1000 results
                break
            page += 1
            time.sleep(2)  # search API: 30 requests/minute
        time.sleep(2)
    return prs


def discord_messages(start):
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        return []
    hdrs = {"Authorization": f"Bot {token}"}
    # A snowflake for midnight UTC on `start`: (ms since Discord epoch) << 22.
    ms = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp() * 1000)
    after0 = str((ms - 1420070400000) << 22)
    out = []
    for cid, name in DISCORD_CHANNELS.items():
        after = after0
        for _ in range(DISCORD_PAGES_PER_CHANNEL):
            r = requests.get(f"https://discord.com/api/v10/channels/{cid}/messages",
                             params={"after": after, "limit": 100}, headers=hdrs, timeout=30)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 5)) + 1)
                continue
            if r.status_code in (403, 404):
                print(f"Discord #{name}: no access ({r.status_code})", file=sys.stderr)
                break
            r.raise_for_status()
            batch = r.json()
            if not batch:
                break
            for m in batch:
                if m["author"].get("bot") or not m["content"].strip():
                    continue
                out.append({"channel": name, "ts": m["timestamp"][:16],
                            "content": m["content"][:400],
                            "reactions": sum(x["count"] for x in m.get("reactions", []))})
            after = max(batch, key=lambda m: int(m["id"]))["id"]
            time.sleep(1)
            if len(batch) < 100:
                break
    return sorted(out, key=lambda m: m["ts"])


def claude_text(client, prompt, max_tokens, think=True):
    refresh_ci_identity_token()
    resp = client.messages.create(
        model=MODEL, max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
        **({} if think else {"thinking": {"type": "disabled"}}),
    )
    if resp.stop_reason == "max_tokens":
        raise RuntimeError(f"Claude ran out of tokens ({max_tokens})")
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def classify(client, prs):
    labels = {}
    for i in range(0, len(prs), 100):
        chunk = [{k: p[k] for k in ("id", "title", "body")} for p in prs[i:i + 100]]
        prompt = f"""Label each merged pull request from Woogles (woogles.io, an online crossword board game site) and its sibling projects (macondo engine, Aerolith word study).

Categories:
- feature: something new a player, director or admin can do or see
- improvement: a user-visible change to an existing feature (UI polish, options, clearer messages)
- fix: a bug fix
- infra: backend, deploy, performance, refactor, tests, CI, data migration - nothing a user would notice directly
- docs: plans, design docs, skills, READMEs
- release: a release/merge-to-production PR

<prs>
{json.dumps(chunk, ensure_ascii=False)}
</prs>

Reply with only a JSON object mapping each id to its category."""
        text = claude_text(client, prompt, 8000, think=False)
        got = json.loads(text[text.find("{"):text.rfind("}") + 1])
        labels.update({k: v for k, v in got.items() if v in CATEGORIES})
    for p in prs:
        p["category"] = labels.get(p["id"], "infra")
    return prs


def in_window(p, w):
    return str(w[0]) <= p["merged"] <= str(w[1])


def stats_table(prs, wins):
    rows = ["| | " + " | ".join(wins) + " |", "|---|" + "---|" * len(wins)]
    counts = {n: Counter(p["category"] for p in prs if in_window(p, w)) for n, w in wins.items()}
    for cat in ["total"] + CATEGORIES:
        cells = [str(sum(c.values()) if cat == "total" else c[cat]) for c in counts.values()]
        rows.append(f"| {cat} | " + " | ".join(cells) + " |")
    authors = {n: len({p["author"] for p in prs if in_window(p, w)}) for n, w in wins.items()}
    rows.append("| contributors | " + " | ".join(str(a) for a in authors.values()) + " |")
    return "\n".join(rows)


def by_repo(prs, w):
    c = Counter(p["repo"].split("/")[1] for p in prs if in_window(p, w))
    return ", ".join(f"{r} {n}" for r, n in c.most_common())


def user_facing(prs, w):
    return [p for p in prs if in_window(p, w) and p["category"] in ("feature", "improvement")]


def draft_post(client, prs, wins, chatter):
    def brief(ps):
        return "\n".join(f"- [{p['id']}] ({p['category']}, {p['merged']}) {p['title']} :: {p['body'][:200]!r}" for p in ps)
    week, month, quarter = wins["week"], wins["month"], wins["quarter"]
    major_fixes = [p for p in prs if in_window(p, week) and p["category"] == "fix"]
    chat = "\n".join(f"[{m['channel']} {m['ts']} +{m['reactions']}] {m['content']}" for m in chatter[-600:])
    prompt = f"""Draft a short "What's new on Woogles" blog post for the week {week[0]} to {week[1]}, for woogles.io players. It covers Woogles and its sibling projects (the Macondo engine and its desktop app, Aerolith word study); call each by its name.

Style: crisp and concise. Plain language a player understands, no internal jargon, no PR numbers in the prose. Lead with the 3-6 most meaningful new features this week, each a short bolded name plus one or two sentences on what it lets players do. Group smaller improvements into one brief "Also new" list. Mention a bug fix only if players would genuinely have noticed it. Skip infra entirely. Never use an em dash; use a plain hyphen. Markdown, starting with a "## " title. No sign-off, no meta-commentary.

If the Discord chatter shows players reacting to something that shipped (praise, confusion, complaints, requests), add a short "What players are saying" paragraph summarising the reaction in aggregate. Never name or quote a Discord user. If there is no reaction to anything that shipped, leave the section out.

End with a one-paragraph "Bigger picture" placing the week in the last month and quarter, using the larger themes below (e.g. a new analyzer, chat, tournament tools) rather than counts.

This week's user-facing PRs:
{brief(user_facing(prs, week))}

This week's fixes (mention only the notable ones):
{brief(major_fixes)}

User-facing PRs in the last 4 weeks ({month[0]} to {month[1]}):
{brief(user_facing(prs, month))}

User-facing PR titles in the last 13 weeks:
{chr(10).join('- ' + p['title'] for p in user_facing(prs, quarter))}

Discord messages this week (channel, time, reaction count):
<discord>
{chat or '(none)'}
</discord>"""
    return claude_text(client, prompt, 16000)


def main():
    as_of = date.fromisoformat(os.environ["AS_OF"]) if os.environ.get("AS_OF") else date.today()
    wins = windows(as_of)
    week = wins["week"]
    print(f"Fetching PRs merged {wins['quarter'][0]}..{week[1]}", file=sys.stderr)
    prs = fetch_prs(*wins["quarter"])
    print(f"{len(prs)} PRs; reading Discord", file=sys.stderr)
    chatter = discord_messages(week[0])
    chatter = [m for m in chatter if m["ts"][:10] <= str(week[1])]
    client = anthropic.Anthropic()
    classify(client, prs)
    post = draft_post(client, prs, wins, chatter)

    feature_list = "\n".join(
        f"- **{p['category']}** [{p['title']}]({p['url']}) ({p['id']}, {p['author']})"
        for p in sorted(user_facing(prs, week), key=lambda p: (p["category"], p["merged"])))
    body = f"""{post}

---

## Numbers

PRs merged, by category, in windows ending {week[1]}:

{stats_table(prs, wins)}

By repo this week: {by_repo(prs, week) or 'none'}

Discord messages read this week: {len(chatter)}{'' if os.environ.get('DISCORD_TOKEN') else ' (Discord not configured)'}

## This week's user-facing PRs

{feature_list or 'None.'}
"""
    subject = f"Woogles changelog draft: week of {week[0]}"
    recipients = os.environ.get("CHANGELOG_RECIPIENTS", "").strip()
    if DRY_RUN or not recipients:
        print(f"Subject: {subject}\n\n{body}")
        return
    send_email(body, recipients, subject)
    print(f"Sent to {len(recipients.split(','))} recipient(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
