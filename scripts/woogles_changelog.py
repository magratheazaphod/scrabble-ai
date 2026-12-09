"""Weekly "what's new on Woogles" digest: merged PRs + Discord reaction -> draft post.

Pulls PRs merged across Woogles' repos over the last week, 4 weeks and 13 weeks
(all ending last Sunday - weeks run Monday-Sunday), has Claude label each one
(feature / improvement / fix / infra / docs / release), counts them, reads the
week's Discord chatter in a handful of channels, asks Claude for a short
draft blog post, then has a second Claude pass edit it for completeness,
relevance, brevity, clarity and use of player feedback. Emails the draft, the stats and the linked feature list to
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
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import anthropic
import requests

from generate_report_email import refresh_ci_identity_token, send_email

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
DISCORD_GUILD = "741321677828522035"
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
# One model per step, matched to the judgment it needs. Labelling ~500 PR
# titles into six buckets is bulk, mechanical work; drafting is writing to a
# brief; the editor decides what matters most to players and checks every
# claim against the sources, which is the hardest call in the pipeline.
LABEL_MODEL = "claude-haiku-5-5"
WRITER_MODEL = "claude-sonnet-5-5"
EDITOR_MODEL = "claude-opus-5-5"


STATE_PATH = os.path.join(os.path.dirname(__file__), "..", ".github", "changelog-state.json")


def windows(as_of, covered_through=None):
    """(start, end) dates for week/month/quarter, all ending the last Sunday before as_of.

    The "week" starts the day after the last issue's coverage ended, so
    consecutive issues never share a PR and a missed Monday folds into the
    next issue instead of being skipped."""
    end = as_of - timedelta(days=as_of.weekday() + 1)  # last Sunday
    wins = {name: (end - timedelta(weeks=n) + timedelta(days=1), end)
            for name, n in (("week", 1), ("month", 4), ("quarter", 13))}
    if covered_through:
        wins["week"] = (covered_through + timedelta(days=1), end)
    return wins


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state):
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2)
        f.write("\n")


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
                            "url": f"https://discord.com/channels/{DISCORD_GUILD}/{cid}/{m['id']}",
                            "content": m["content"][:400],
                            "reactions": sum(x["count"] for x in m.get("reactions", []))})
            after = max(batch, key=lambda m: int(m["id"]))["id"]
            time.sleep(1)
            if len(batch) < 100:
                break
    return sorted(out, key=lambda m: m["ts"])


def claude_text(client, model, prompt, max_tokens, think=True):
    refresh_ci_identity_token()
    resp = client.messages.create(
        model=model, max_tokens=max_tokens,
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
        text = claude_text(client, LABEL_MODEL, prompt, 8000, think=False)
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


def source_material(prs, wins, chatter):
    """Everything the writer and the editor both see, so the editor can check
    the draft against the same facts rather than against the draft alone."""
    def brief(ps):
        return "\n".join(f"- [{p['id']}] ({p['category']}, {p['merged']}) {p['title']} :: {p['body'][:200]!r}" for p in ps)
    week, month, quarter = wins["week"], wins["month"], wins["quarter"]
    major_fixes = [p for p in prs if in_window(p, week) and p["category"] == "fix"]
    chat = "\n".join(f"[#{i} {m['channel']} {m['ts']} +{m['reactions']}] {m['content']}" for i, m in enumerate(chatter))
    return f"""This week's user-facing PRs:
{brief(user_facing(prs, week))}

This week's fixes (mention only the notable ones):
{brief(major_fixes)}

User-facing PRs in the last 4 weeks ({month[0]} to {month[1]}):
{brief(user_facing(prs, month))}

User-facing PR titles in the last 13 weeks:
{chr(10).join('- ' + p['title'] for p in user_facing(prs, quarter))}

Discord messages this week (index, channel, time, reaction count):
<discord>
{chat or '(none)'}
</discord>"""


# Where a player can go to see a feature. Stable pages only - per-game,
# per-user and per-tournament URLs are left out. Taken from liwords-ui's
# router and settings shortcuts (settings/settings.tsx); add a page here when
# a new top-level one ships. Links in the post must come from this list.
SITE_PAGES = {
    "https://woogles.io/": "lobby: seeks, live games, ratings shown beside names",
    "https://woogles.io/tournaments": "tournament list, online and in-person",
    "https://woogles.io/new-tournament": "create a tournament or club (directors)",
    "https://woogles.io/clubs": "clubs",
    "https://woogles.io/leagues": "Woogles League: seasons, divisions, standings",
    "https://woogles.io/broadcasts": "live broadcasts of over-the-board events",
    "https://woogles.io/puzzle": "puzzles",
    "https://woogles.io/editor": "board editor: annotate a game, computer analysis",
    "https://woogles.io/profile/": "your profile: ratings, stats, recent games",
    "https://woogles.io/settings/preferences": "preferences: board, tiles, confirm plays, notifications",
    "https://woogles.io/settings/personal": "personal info, email",
    "https://woogles.io/settings/integrations": "integrations",
    "https://woogles.io/settings/blocked": "blocked players",
    "https://woogles.io/settings/api": "API keys",
    "https://woogles.io/docs": "help and manuals",
    "https://woogles.io/about": "about Woogles",
    "https://woogles.io/donate": "donate",
    "https://domino14.github.io/macondo": "Macondo engine and desktop app: download and docs",
    "https://aerolith.org": "Aerolith word study: WordVault, Wordwalls",
}

IMPORTANCE = """Rank by how much a change alters what players can do or see. A brand-new product or surface outranks a refinement of an existing one, however much chatter the refinement drew; a change every player meets (ratings, the lobby) outranks one few will touch. Discord volume is evidence of interest, not of importance."""


BRIEF = """A short "What's new on Woogles" blog post for woogles.io players. It covers Woogles and its sibling projects (the Macondo engine and its desktop app, Aerolith word study); call each by its name.

Style: crisp and concise. Readers are word game regulars: use the community's own terms where they are the precise name (sim, equity, leave, bingo, COP, Gibson, VOID, CSW/NWL, correspondence, ultrablitz), without overdoing it. Never use codebase internals (table, flag, proto, service names). No PR numbers in the prose. Give the 3-6 biggest new features each a short bolded name plus one or two sentences, and group smaller improvements into one brief "Also new" list. Mention a bug fix only if players would genuinely have noticed it. Skip infra entirely. Never use an em dash; use a plain hyphen. Markdown, starting with a "## " title. No sign-off, no meta-commentary.

Link each feature's bolded name to the page where a player can see or use it, choosing only from the pages below; if none fits, leave it unlinked. Never invent or guess a URL.

<pages>
{pages}
</pages>

After the features, put the line {{{{QUOTE}}}} on its own; the script swaps in one player quote there. Write nothing about what players said, felt or asked anywhere in the post: the verified quote is the only player voice. Never invent or paraphrase player feedback.

End with a "### Bigger picture" of exactly three sentences placing the week in the last month and quarter, using the larger themes rather than counts.""".format(
    pages="\n".join(f"{u} - {d}" for u, d in SITE_PAGES.items()))


def draft_post(client, prs, wins, chatter):
    week = wins["week"]
    prompt = f"""Write this post for the week {week[0]} to {week[1]}.

<brief>
{BRIEF}
</brief>

{source_material(prs, wins, chatter)}"""
    return claude_text(client, WRITER_MODEL, prompt, 16000)


def edit_post(client, draft, prs, wins, chatter):
    """The editor: review the draft against the brief and the sources, then rewrite.
    Returns (notes, revised post); falls back to the draft if the reply is malformed."""
    week = wins["week"]
    prompt = f"""You are the editor of a weekly "What's new on Woogles" post for the week {week[0]} to {week[1]}. A writer produced the draft below from the sources below, to the brief below.

Judge the draft on:
1. Completeness - is every meaningful user-facing change this week present? Check the sources line by line.
2. Relevance and importance - you, not the writer, decide what leads. Rank this week's changes yourself from the sources, then reorder the post to match: what leads, what drops to "Also new", what is cut. Is anything there that players would not care about?
   {IMPORTANCE}
3. Brevity - cut every sentence that does not earn its place.
4. Clarity - would a regular Woogles player follow each item? Community terms (sim, equity, COP, Gibson, VOID...) are welcome where precise; codebase internals are not. Does each feature link to the page where a player finds it, and is every link one from the brief's page list and the right page for that feature? Remove any link not on the list.
5. Player feedback - pick 2-3 candidate quotes from the Discord messages: players reacting to something that shipped this week, each one short (one or two sentences), vivid and fair to the overall mood, ideally about different features. Copy each quote verbatim from a single message (you may cut it down to a contiguous excerpt, but change no word). Order them best first; the first goes in the post. Then remove every other statement anywhere in the post about what players said, felt, asked or did in reaction: only the verified quote may speak for players.
   Bigger picture must be exactly three sentences.

Then rewrite the post to fix every problem you found. Keep what already works.

Reply in exactly this form:
<notes>
One line per criterion, at most 12 words each: what you changed, or "no change".
</notes>
<quotes>
One per line: the message index, a tab, the verbatim excerpt.
</quotes>
<post>
The revised post, markdown, keeping the {{{{QUOTE}}}} line.
</post>

<brief>
{BRIEF}
</brief>

<draft>
{draft}
</draft>

{source_material(prs, wins, chatter)}"""
    text = claude_text(client, EDITOR_MODEL, prompt, 20000)
    notes, quote_lines, post = (
        text.split(f"<{t}>", 1)[1].split(f"</{t}>", 1)[0].strip() if f"<{t}>" in text else ""
        for t in ("notes", "quotes", "post"))
    if not post:
        print("Editor reply malformed; sending the unedited draft", file=sys.stderr)
        post = draft
    quotes = verified_quotes(quote_lines, chatter)
    block = f"### From the community\n\n> {quotes[0]['quote']}\n\n- a player on the Woogles Discord" if quotes else ""
    if "{{QUOTE}}" in post:
        post = post.replace("{{QUOTE}}", block)
    elif block:
        post = post.replace("### Bigger picture", block + "\n\n### Bigger picture")
    return notes, strip_unknown_links(post), quotes


def verified_quotes(lines, chatter):
    """Keep only quotes that really are a verbatim excerpt of the message they
    cite. A quote is a player's own words: an invented or reworded one must
    never reach a post."""
    def norm(t):
        return " ".join(t.replace("\u2019", "'").split()).lower()
    out = []
    for line in lines.splitlines():
        idx, _, q = line.partition("\t")
        q = q.strip().strip('"').strip()
        try:
            m = chatter[int(idx.strip().lstrip("#"))]
        except (ValueError, IndexError):
            continue
        if q and norm(q) in norm(m["content"]):
            out.append({"quote": q, "channel": m["channel"], "url": m["url"]})
        else:
            print(f"Dropping a quote not found verbatim in message {idx}", file=sys.stderr)
    return out


def strip_unknown_links(md):
    """Belt and braces for the page list: unwrap any markdown link to a URL
    that isn't on it (the blog announcement and other external pages are fine
    only if they came from Discord or a PR, so keep non-woogles.io links)."""
    def keep(m):
        url = m.group(2)
        if "woogles.io" in url and url.rstrip("/") not in {u.rstrip("/") for u in SITE_PAGES} \
                and "blog.woogles.io" not in url:
            print(f"Dropping link not on the page list: {url}", file=sys.stderr)
            return m.group(1)
        return m.group(0)
    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", keep, md)


def main():
    as_of = date.fromisoformat(os.environ["AS_OF"]) if os.environ.get("AS_OF") else date.today()
    state = load_state()
    covered = date.fromisoformat(state["covered_through"]) if state.get("covered_through") else None
    wins = windows(as_of, covered)
    week = wins["week"]
    if week[0] > week[1]:
        print(f"Already covered through {covered}; nothing new.", file=sys.stderr)
        return
    print(f"Fetching PRs merged {wins['quarter'][0]}..{week[1]}", file=sys.stderr)
    prs = fetch_prs(min(wins["quarter"][0], week[0]), week[1])
    # Belt and braces with the date bounds: a PR already featured never returns.
    cited = set(state.get("cited", []))
    prs = [p for p in prs if not (in_window(p, week) and p["id"] in cited)]
    print(f"{len(prs)} PRs; reading Discord", file=sys.stderr)
    chatter = discord_messages(week[0])
    chatter = [m for m in chatter if m["ts"][:10] <= str(week[1])]
    client = anthropic.Anthropic()
    classify(client, prs)
    draft = draft_post(client, prs, wins, chatter)
    editor_notes, post, quotes = edit_post(client, draft, prs, wins, chatter)
    alternates = "\n".join(f"- \"{q['quote']}\" ([#{q['channel']}]({q['url']}))" for q in quotes)

    feature_list = "\n".join(
        f"- **{p['category']}** [{p['title']}]({p['url']}) ({p['id']}, {p['author']})"
        for p in sorted(user_facing(prs, week), key=lambda p: (p["category"], p["merged"])))
    body = f"""{post}

---

## Numbers

PRs merged, by category, in windows ending {week[1]}:

{stats_table(prs, wins)}

By repo this week: {by_repo(prs, week) or 'none'}

Discord messages this week: {len(chatter)}, from everyone posting in #{', #'.join(DISCORD_CHANNELS.values())}{'' if os.environ.get('DISCORD_TOKEN') else ' (Discord not configured)'}

## Quote candidates

The first is in the post. Swap in another if you prefer; consider asking the player before publishing.

{alternates or 'None found this week.'}


## This week's user-facing PRs

{feature_list or 'None.'}

<small>Editor: {' · '.join(l.strip('-* ').strip() for l in editor_notes.splitlines() if l.strip()) or 'no changes'}</small>
"""
    subject = f"Woogles changelog draft: week of {week[0]}"
    recipients = os.environ.get("CHANGELOG_RECIPIENTS", "").strip()
    if DRY_RUN or not recipients:
        print(f"Subject: {subject}\n\n{body}")
        return
    send_email(body, recipients, subject)
    this_issue = [p["id"] for p in prs if in_window(p, week)]
    save_state({"covered_through": str(week[1]),
                "cited": sorted(cited | set(this_issue))[-3000:]})
    print(f"Sent to {len(recipients.split(','))} recipient(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
