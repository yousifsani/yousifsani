"""Rebuilds the profile page from public GitHub data.

Reads every public repository, then writes the SVG panels in assets/ and the
AUTO sections of README.md. Text and settings live in profile.json.
"""
import base64
import datetime as dt
import hashlib
import html
import io
import json
import math
import os
import re
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from PIL import Image, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
FONTS = ROOT / "scripts" / "fonts"
CFG = json.loads((ROOT / "profile.json").read_text("utf-8"))
USER = CFG["user"]

BG, PANEL, LINE = "#0f1417", "#171e22", "#2a353b"
TEXT, MUTED, ORANGE, DEEP = "#eef2f3", "#93a3ab", "#ff9a1f", "#c46f10"
RAMP = ["#1d262b", "#6b410f", "#a65f10", "#dc8216", "#ffb04d"]  # low to high


# ---------- GitHub ----------

def request(url, body=None):
    headers = {"User-Agent": "profile-readme", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body else None
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=30) as r:
        return r.read()


def api(path):
    return json.loads(request("https://api.github.com/" + path))


def raw_url(repo, path):
    return f"https://raw.githubusercontent.com/{USER}/{repo['name']}/{repo['default_branch']}/{quote(path)}"


def download(repo, path):
    return request(raw_url(repo, path))


def contributions():
    """Days as [(date, count)], or None when GitHub will not say."""
    query = """query($u:String!){user(login:$u){contributionsCollection{
      contributionCalendar{weeks{contributionDays{date contributionCount}}}}}}"""
    try:
        res = json.loads(request("https://api.github.com/graphql",
                                 {"query": query, "variables": {"u": USER}}))
        weeks = res["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
    except (urllib.error.URLError, KeyError, TypeError) as e:
        print("contributions unavailable, keeping the previous chart:", e)
        return None
    return [(d["date"], d["contributionCount"]) for w in weeks for d in w["contributionDays"]]


def first_paragraph(md):
    for block in re.split(r"\n\s*\n|\n(?=#)", md):
        line = " ".join(l for l in block.splitlines() if not l.lstrip().startswith("#")).strip()
        if line and line[0] not in "!|[<-`*>":
            line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
            return re.sub(r"[*_`]", "", line)
    return ""


def collect():
    repos = [r for r in api(f"users/{USER}/repos?per_page=100&sort=pushed")
             if not r["fork"] and not r["private"] and not r["archived"]
             and r["name"] != USER and r["name"] not in CFG["hide_repos"] and r["size"]]
    repos.sort(key=lambda r: r["pushed_at"], reverse=True)
    machines, commits = [], []
    for r in repos:
        base = f"repos/{USER}/{r['name']}"
        tree = api(f"{base}/git/trees/{r['default_branch']}?recursive=1")["tree"]
        files = [f for f in tree if f["type"] == "blob"]
        kinds = {}
        for f in files:
            ext = PurePosixPath(f["path"]).suffix.lower()
            kinds[ext] = kinds.get(ext, 0) + 1
        r["kinds"] = kinds
        readme = next((f["path"] for f in files if f["path"].lower() == "readme.md"), None)
        r["about"] = r["description"] or CFG["about_repos"].get(r["name"]) or (
            first_paragraph(download(r, readme).decode("utf-8", "replace")) if readme else "")
        for c in api(f"{base}/commits?per_page=5"):
            commits.append((c["commit"]["author"]["date"], r["name"],
                            c["commit"]["message"].splitlines()[0] if c["commit"]["message"] else ""))
        # A machine is any folder that holds an assembly and a picture of it.
        folders = {}
        for f in files:
            folders.setdefault(str(PurePosixPath(f["path"]).parent), []).append(f)
        for folder, items in folders.items():
            ext = lambda f: PurePosixPath(f["path"]).suffix.lower()
            pics = [f for f in items if ext(f) in (".png", ".jpg", ".jpeg")]
            if not pics or not any(ext(f) == ".sldasm" for f in items):
                continue
            last = api(f"{base}/commits?per_page=1&path={quote(folder, safe='')}")
            machines.append({
                "repo": r, "folder": folder, "pic": pics[0],
                "name": PurePosixPath(pics[0]["path"]).stem.replace("_", " "),
                "parts": sum(ext(f) == ".sldprt" for f in items),
                "date": last[0]["commit"]["committer"]["date"] if last else "",
            })
    machines.sort(key=lambda m: (m["date"], m["parts"]), reverse=True)
    commits.sort(reverse=True)
    return repos, machines, commits


# ---------- SVG helpers ----------

_faces = {w: base64.b64encode((FONTS / f"chakra-petch-latin-{w}-normal.woff2").read_bytes()).decode()
          for w in (500, 700)}
_pil = {}


def width(s, size, weight=500):
    if weight not in _pil:
        _pil[weight] = ImageFont.truetype(str(FONTS / f"chakra-petch-latin-{weight}-normal.woff2"), 100)
    return _pil[weight].getlength(s) * size / 100


def fit(s, size, room, weight=500):
    if width(s, size, weight) <= room:
        return s
    while s and width(s + "…", size, weight) > room:
        s = s[:-1]
    return s.rstrip(" ,.;:") + "…"


def wrap(s, size, room, lines):
    out, cur = [], ""
    words = s.split()
    for i, w in enumerate(words):
        if cur and width(f"{cur} {w}", size) > room:
            if len(out) == lines - 1:
                return out + [fit(" ".join([cur] + words[i:]), size, room)]
            out.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    return out + ([fit(cur, size, room)] if cur else [])


def text(x, y, s, size, fill=TEXT, weight=500, extra=""):
    s = re.sub(r"[\x00-\x1f]", "", str(s))
    return (f'<text x="{x:g}" y="{y:g}" font-size="{size}" font-weight="{weight}" '
            f'fill="{fill}" {extra}>{html.escape(s)}</text>')


def svg(w, h, title, body, css=""):
    faces = "".join(f"@font-face{{font-family:C;font-weight:{k};src:url(data:font/woff2;base64,{v})}}"
                    for k, v in _faces.items())
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" '
            f'role="img" aria-label="{html.escape(title)}"><style>{faces}'
            f'text{{font-family:C,"Segoe UI",sans-serif}}{css}'
            f'@media (prefers-reduced-motion:reduce){{*{{animation:none!important}}}}</style>'
            f'<rect width="{w}" height="{h}" rx="14" fill="{BG}"/>{body}</svg>\n')


def nice_date(iso):
    d = dt.date.fromisoformat(iso[:10])
    return f"{d.day} {d:%b %Y}"


# ---------- Hero: a robot arm that really picks and places ----------

L1, L2, DROP = 150, 132, 58          # link lengths, wrist to suction cup
SX, SY, FLOOR = 505, 250, 366        # shoulder pivot, floor line
A, B = (628, FLOOR - 34), (752, FLOOR - 96)  # top of the part at each station


def ease(t):
    return t * t * (3 - 2 * t)


def arm_cycle():
    """Tool positions over one loop: move the part A to B, then bring it back."""
    high = 212
    # Each entry: target, share of the loop spent getting there, part held on the way.
    def leg(p, q):
        return [(p, .04, 1), ((p[0], high), .10, 1), ((q[0], high), .15, 1), (q, .10, 1),
                (q, .03, 0), ((q[0], high + 8), .04, 0), (q, .04, 0)]
    keys = leg(A, B) + leg(B, A)
    total = sum(k[1] for k in keys)
    frames, t, pos = [], 0.0, A
    for target, share, held in keys:
        n = max(2, round(share * 90))
        for i in range(n):
            u = ease(i / n)
            frames.append((t + share / total * i / n,
                           pos[0] + (target[0] - pos[0]) * u, pos[1] + (target[1] - pos[1]) * u, held))
        t, pos = t + share / total, target
    frames.append((1.0, A[0], A[1], 0))
    return frames


def solve(x, y):
    dx, dy = x - SX, y - DROP - SY
    d2 = dx * dx + dy * dy
    bend = math.acos(max(-1, min(1, (d2 - L1 * L1 - L2 * L2) / (2 * L1 * L2))))
    a1 = math.atan2(dy, dx) - math.atan2(L2 * math.sin(bend), L1 + L2 * math.cos(bend))
    return math.degrees(a1), math.degrees(bend)


def arm_scene():
    tracks = {"s": [], "e": [], "w": [], "h": [], "a": [], "b": []}
    frames = arm_cycle()
    half = next(i for i, f in enumerate(frames) if f[0] >= .5 - 1e-9)
    for i, (t, x, y, held) in enumerate(frames):
        a1, a2 = solve(x, y)
        p = f"{t * 100:.2f}%"
        tracks["s"].append(f"{p}{{transform:rotate({a1:.2f}deg)}}")
        tracks["e"].append(f"{p}{{transform:rotate({a2:.2f}deg)}}")
        tracks["w"].append(f"{p}{{transform:rotate({-a1 - a2:.2f}deg)}}")
        at_b = not held and i < half
        at_a = not held and i >= half
        for k, on in (("h", held), ("a", at_a), ("b", at_b)):
            tracks[k].append(f"{p}{{opacity:{int(bool(on))}}}")
    css = "".join(f"@keyframes {k}{{{''.join(v)}}}" for k, v in tracks.items())
    css += "".join(f".{k}{{animation:{k} 11s linear infinite}}" for k in "sew")
    css += "".join(f".{k}{{animation:{k} 11s step-end infinite}}" for k in "hab")
    a1, a2 = solve(*A)
    css += (f".s{{transform:rotate({a1:.2f}deg)}}.e{{transform:rotate({a2:.2f}deg)}}"
            f".w{{transform:rotate({-a1 - a2:.2f}deg)}}.a,.b{{opacity:0}}")

    def part(cx, top):
        return (f'<rect x="{cx - 17}" y="{top}" width="34" height="34" rx="3" fill="#2f6fa8"/>'
                f'<rect x="{cx - 17}" y="{top}" width="34" height="9" rx="3" fill="#4b93d1"/>')

    def screw(x, y, r=3.2):
        return f'<circle cx="{x}" cy="{y}" r="{r}" fill="#d7dde0"/><path d="M{x-1.8} {y}h3.6" stroke="#333"/>'

    def link(length, r1, r2):
        body = f"M0 {-r1}L{length} {-r2}A{r2} {r2} 0 0 1 {length} {r2}L0 {r1}A{r1} {r1} 0 0 1 0 {-r1}Z"
        slot = f'<rect x="{length*.36:.0f}" y="-7" width="{length*.3:.0f}" height="14" rx="7" fill="{BG}"/>'
        return (f'<path d="{body}" fill="{DEEP}" transform="translate(5 -5)"/>'
                f'<path d="{body}" fill="{ORANGE}"/>{slot}' + screw(length * .27, 0) + screw(length * .76, 0))

    path = "M" + "L".join(f"{x:.0f} {y:.0f}" for _, x, y, _ in frames[:half])
    tool = (f'<g class="w"><rect x="-19" y="-15" width="38" height="30" rx="4" fill="#252c30"/>'
            f'<rect x="-5" y="15" width="10" height="28" fill="#c9d1d5"/>'
            f'<path d="M-9 41h18l5 17h-28z" fill="#3a444a"/><circle r="6" fill="#d7dde0"/>'
            f'<g class="h">{part(0, DROP)}</g></g>')
    body = (
        f'<path d="M430 {FLOOR}H806" stroke="{LINE}" stroke-width="2"/>'
        f'<path d="{path}" fill="none" stroke="#4a5a62" stroke-width="1.5" stroke-dasharray="2 7" stroke-linecap="round"/>'
        f'<rect x="{B[0]-38}" y="{B[1]+34}" width="76" height="8" rx="2" fill="#e4e8ea"/>'
        f'<path d="M{B[0]-26} {B[1]+42}V{FLOOR}M{B[0]+26} {B[1]+42}V{FLOOR}" stroke="#6d7b83" stroke-width="6"/>'
        f'<g class="a">{part(*A)}</g><g class="b">{part(*B)}</g>'
        f'<rect x="{SX-62}" y="{FLOOR-12}" width="124" height="12" rx="3" fill="#252c30"/>'
        f'<path d="M{SX-42} {FLOOR-62}h84v50h-84z" fill="#e4e8ea"/><path d="M{SX+14} {FLOOR-62}h28v50h-28z" fill="#bfc8cc"/>'
        f'<rect x="{SX-46}" y="{FLOOR-72}" width="92" height="12" rx="3" fill="{ORANGE}"/>'
        f'<path d="M{SX-30} {FLOOR-72}L{SX-22} {SY-6}A22 22 0 0 1 {SX+22} {SY-6}L{SX+30} {FLOOR-72}Z" fill="#e4e8ea"/>'
        f'<g transform="translate({SX} {SY})"><g class="s">{link(L1, 23, 19)}'
        f'<g transform="translate({L1} 0)"><g class="e">{link(L2, 19, 14)}'
        f'<rect x="-15" y="-13" width="42" height="26" rx="4" fill="#252c30"/><circle r="7" fill="#d7dde0"/>'
        f'<g transform="translate({L2} 0)">{tool}</g></g></g>'
        f'<circle r="15" fill="#4c575e"/><circle r="6" fill="#d7dde0"/></g></g>')
    return body, css


def hero(repos, machines, mobile):
    scene, css = arm_scene()
    x, size = (28, 62) if mobile else (40, 62)
    room = 364 if mobile else 385
    y = 84 if mobile else 132
    out = text(x - 2, y, CFG["name"], size, weight=700)
    out += text(x, y + 38, CFG["role"], 21, ORANGE)
    for i, line in enumerate(CFG["tagline"]):
        out += text(x, y + 80 + i * 26, line, 18, MUTED)
    foot = y + 80 + 26 * len(CFG["tagline"]) + (12 if mobile else 38)
    if repos:
        out += text(x, foot, "Last push", 15, MUTED)
        out += text(x, foot + 25, fit(repos[0]["name"], 19, room, 700), 19, TEXT, 700)
        out += text(x, foot + 48, nice_date(repos[0]["pushed_at"]), 15, MUTED)
    w, h = (420, 610) if mobile else (840, 420)
    out += f'<g transform="translate({-408 if mobile else 0} {212 if mobile else 14})">{scene}</g>'
    return svg(w, h, f'{CFG["name"]}. {CFG["role"]}. A robot arm moves a part between two stations.', out, css)


# ---------- Panels ----------

def build_log(repos, machines, commits, mobile):
    kinds = lambda *e: sum(r["kinds"].get(x, 0) for r in repos for x in e)
    stats = [(len(machines), "machines"), (kinds(".sldprt"), "CAD parts"),
             (kinds(".py", ".ipynb"), "Python files"), (len(repos), "public repos")]
    w = 420 if mobile else 840
    pad = 28 if mobile else 40
    out, css = "", "@keyframes i{from{opacity:0;transform:translateX(-10px)}}.i{animation:i .5s ease-out both}"
    for i, (n, label) in enumerate(stats):
        cx = pad + (i % 2 * 190 if mobile else i * 198)
        cy = 70 + (i // 2 * 100 if mobile else 0)
        out += text(cx, cy, f"{n:,}", 50, ORANGE if i == 0 else TEXT, 700) + text(cx, cy + 27, label, 17, MUTED)
    y = 238 if mobile else 142
    rows = commits[:5]
    for i, (date, repo, msg) in enumerate(rows):
        g = f'<path d="M{pad} {y}H{w - pad}" stroke="{LINE}"/>'
        if mobile:
            g += text(pad, y + 27, fit(msg, 17, w - 2 * pad), 17)
            g += text(pad, y + 49, fit(f"{repo}, {nice_date(date)}", 15, w - 2 * pad), 15, MUTED)
            y += 64
        else:
            g += text(pad, y + 27, nice_date(date), 16, MUTED)
            g += text(pad + 118, y + 27, fit(repo, 16, 190, 700), 16, TEXT, 700)
            g += text(pad + 322, y + 27, fit(msg, 16, w - 2 * pad - 322), 16, MUTED)
            y += 42
        out += f'<g class="i" style="animation-delay:{i * .12:.2f}s">{g}</g>'
    return svg(w, y + 14, "Totals and latest commits across all public repositories", out, css)


def streaks(days):
    longest = run = 0
    for _, n in days:
        run = run + 1 if n else 0
        longest = max(longest, run)
    tail = days[:-1] if days and not days[-1][1] else days  # today may still be empty
    current = 0
    for _, n in reversed(tail):
        if not n:
            break
        current += 1
    return current, longest


def skyline(days, mobile):
    if mobile:
        days = days[-(17 * 7 + dt.date.fromisoformat(days[-1][0]).isoweekday() % 7 + 1):]
    start = dt.date.fromisoformat(days[0][0])
    offset = start.isoweekday() % 7
    top = max(n for _, n in days) or 1
    a, b = (14, 8) if mobile else (12.4, 5.6)
    cols = (len(days) + offset + 6) // 7
    w = 420 if mobile else 840
    x0, y0 = (w - (cols + 7) * a) / 2 + 7 * a, 160 if mobile else 80
    shapes, months, seen = [], "", None
    for i, (date, n) in enumerate(days):
        c, d = divmod(i + offset, 7)
        level = 0 if not n else 1 + min(3, int(4 * (n / top) ** .5 - 1e-9))
        h = 0 if not n else 8 + 62 * (n / top) ** .5
        x, y = x0 + (c - d) * a, y0 + (c + d) * b
        A2, B2 = a * .9, b * .9
        fill = RAMP[level]
        g = f'<path d="M{x:.1f} {y-h:.1f}l{A2:.1f} {B2:.1f}l{-A2:.1f} {B2:.1f}l{-A2:.1f} {-B2:.1f}z" fill="{fill}"/>'
        if h:
            g += (f'<path d="M{x-A2:.1f} {y+B2-h:.1f}l{A2:.1f} {B2:.1f}v{h:.1f}l{-A2:.1f} {-B2:.1f}z" fill="{fill}"/>'
                  f'<path d="M{x-A2:.1f} {y+B2-h:.1f}l{A2:.1f} {B2:.1f}v{h:.1f}l{-A2:.1f} {-B2:.1f}z" fill="#000" opacity=".28"/>'
                  f'<path d="M{x+A2:.1f} {y+B2-h:.1f}l{-A2:.1f} {B2:.1f}v{h:.1f}l{A2:.1f} {-B2:.1f}z" fill="{fill}"/>'
                  f'<path d="M{x+A2:.1f} {y+B2-h:.1f}l{-A2:.1f} {B2:.1f}v{h:.1f}l{A2:.1f} {-B2:.1f}z" fill="#000" opacity=".5"/>')
        shapes.append((c + d, c, g))
        day = dt.date.fromisoformat(date)
        if d == 6 and day.month != seen:
            if seen is not None or day.day <= 14:
                months += text(x - a - 4, y + 2 * b + 14, f"{day:%b}", 14, MUTED, extra='text-anchor="end"')
            seen = day.month
    shapes.sort(key=lambda s: s[:2])
    groups = {}
    for _, c, g in shapes:
        groups.setdefault(_, []).append(g)
    body = "".join(f'<g class="r" style="animation-delay:{k * .018:.2f}s">{"".join(v)}</g>' for k, v in groups.items())
    return body + months, y0 + (cols + 7) * b + 34


def activity(days, mobile):
    chart, h = skyline(days, mobile)
    total = sum(n for _, n in days)
    cur, best = streaks(days)
    stats = [(total, "contributions in the past year"), (cur, "day streak now"), (best, "longest streak")]
    out = chart
    if mobile:
        for (n, label), x in zip(stats, (28, 178, 298)):
            out += text(x, 66, f"{n:,}", 42, ORANGE if x == 28 else TEXT, 700)
            out += text(x, 90, {28: "past year", 178: "day streak", 298: "longest"}[x], 16, MUTED)
        w = 420
    else:
        w = 840
        out += text(800, 74, f"{total:,}", 54, ORANGE, 700, 'text-anchor="end"')
        out += text(800, 100, stats[0][1], 17, MUTED, extra='text-anchor="end"')
        for (n, label), x in zip(stats[1:], (40, 190)):
            out += text(x, h - 62, f"{n:,}", 40, TEXT, 700) + text(x, h - 36, label, 17, MUTED)
    css = "@keyframes r{from{opacity:0;transform:translateY(-14px)}}.r{animation:r .5s ease-out both}"
    alt = f"{total} contributions in the past year. Current streak {cur} days, longest {best} days."
    return svg(w, round(h), alt, out, css), alt


def robot(repos, mobile):
    """A robot coder. It types, blinks, loses a bolt, and says the lines in profile.json."""
    lines = ([f"Now building: {repos[0]['name']}"] if repos else []) + CFG["robot_says"]
    n, each = len(lines), 4.5
    loop, share = n * each, 100 / n
    w, h = (420, 500) if mobile else (840, 300)
    sx, sy, sw, sh = (24, 24, 372, 170) if mobile else (356, 40, 444, 200)
    size, room = (25, 316) if mobile else (30, 384)
    css = (f"@keyframes say{{0%,{share - .01:.2f}%{{opacity:1}}{share:.2f}%,100%{{opacity:0}}}}"
           f"@keyframes type{{0%{{transform:translateX(0)}}{share * .4:.2f}%,100%{{transform:translateX({sw}px)}}}}"
           f".m{{opacity:0;animation:say {loop}s step-end infinite}}.m0{{opacity:1}}"
           f".t{{transform:translateX({sw}px);animation:type {loop}s steps({n * 26}) infinite}}"
           "@keyframes blink{0%,92%,100%{transform:scaleY(1)}95%{transform:scaleY(.08)}}"
           ".eye{animation:blink 3.4s infinite;transform-box:fill-box;transform-origin:center}"
           "@keyframes tap{50%{transform:translateY(-9px)}}.l{animation:tap .26s infinite}.q{animation:tap .26s .13s infinite}"
           "@keyframes nod{0%,100%{transform:rotate(-2.5deg)}50%{transform:rotate(2.5deg)}}"
           ".head{animation:nod 1.1s ease-in-out infinite;transform-origin:130px 128px}"
           "@keyframes pop{0%,60%{transform:translate(0,0)}64%{transform:translate(26px,-46px) rotate(200deg)}"
           "68%{transform:translate(48px,-30px) rotate(400deg)}75%{transform:translate(78px,170px) rotate(800deg);opacity:1}"
           "76%,97%{transform:translate(78px,170px);opacity:0}98%,100%{transform:translate(0,0);opacity:1}}"
           ".bolt{animation:pop 9s linear infinite;transform-box:fill-box;transform-origin:center}"
           "@keyframes steam{from{transform:translateY(6px);opacity:0}40%{opacity:.7}to{transform:translateY(-14px);opacity:0}}"
           ".st{opacity:.5;animation:steam 2s linear infinite}@keyframes cur{50%{opacity:0}}.cur{animation:cur .9s step-end infinite}")
    out = (f'<rect x="{sx}" y="{sy}" width="{sw}" height="{sh}" rx="12" fill="{PANEL}" stroke="{LINE}" stroke-width="2"/>'
           f'<clipPath id="scr"><rect x="{sx + 2}" y="{sy + 2}" width="{sw - 4}" height="{sh - 4}" rx="10"/></clipPath>')
    out += (f'<path d="M{sx + 60} {sy + sh - 1}l-22 26l54 -26z" fill="{PANEL}"/>' if mobile
            else f'<path d="M{sx + 1} {sy + 60}l-34 20l34 14z" fill="{PANEL}"/>')
    out += '<g clip-path="url(#scr)">'
    for i, line in enumerate(lines):
        rows = wrap(line, size, room, 3)
        delay = f"animation-delay:{i * each}s"
        top = sy + sh / 2 - (len(rows) - 1) * size * .65 + size * .33
        out += f'<g class="m{" m0" if i == 0 else ""}" style="{delay}">'
        for k, row in enumerate(rows):
            out += text(sx + 28, top + k * size * 1.3, row, size, ORANGE if i == 0 and repos else TEXT, 700)
        out += f'<rect class="t" x="{sx + 24}" y="{sy + 4}" width="{sw}" height="{sh - 8}" fill="{PANEL}" style="{delay}"/></g>'
    out += f'<rect class="cur" x="{sx + 28}" y="{sy + sh - 30}" width="16" height="4" fill="{ORANGE}"/></g>'
    eye = lambda x: f'<rect class="eye" x="{x}" y="78" width="16" height="22" rx="7" fill="{ORANGE}"/>'
    bot = (f'<path d="M20 262H330" stroke="{LINE}" stroke-width="4" stroke-linecap="round"/>'
           f'<rect x="84" y="134" width="92" height="100" rx="18" fill="{ORANGE}"/><path d="M150 134h8a18 18 0 0 1 18 18v64a18 18 0 0 1-18 18h-8z" fill="{DEEP}"/>'
           '<circle cx="118" cy="160" r="6" fill="#4b93d1"/><circle cx="136" cy="160" r="6" fill="#e4e8ea"/>'
           '<g class="head"><rect x="122" y="120" width="16" height="18" fill="#6d7b83"/>'
           '<path d="M130 48V28" stroke="#6d7b83" stroke-width="4"/><circle cx="130" cy="24" r="7" fill="#4b93d1"/>'
           '<rect x="72" y="46" width="116" height="80" rx="22" fill="#e4e8ea"/>'
           '<rect x="84" y="60" width="92" height="54" rx="16" fill="#12181b"/>' + eye(102) + eye(142) +
           '<rect x="62" y="74" width="12" height="26" rx="5" fill="#93a3ab"/>'
           '<g class="bolt"><path d="M188 78h10v18h-10z" fill="#93a3ab"/><path d="M198 72h8v30h-8z" fill="#c9d1d5"/></g></g>'
           f'<path class="l" d="M88 170L64 214L104 236" fill="none" stroke="#c9d1d5" stroke-width="13" stroke-linecap="round" stroke-linejoin="round"/>'
           f'<path class="q" d="M172 170L196 214L156 236" fill="none" stroke="#c9d1d5" stroke-width="13" stroke-linecap="round" stroke-linejoin="round"/>'
           '<path d="M72 200h116l8 58H64z" fill="#3a444a"/><circle cx="130" cy="228" r="8" fill="#93a3ab"/><rect x="52" y="256" width="156" height="7" rx="3" fill="#6d7b83"/>'
           '<path d="M236 226h34v30a5 5 0 0 1-5 5h-24a5 5 0 0 1-5-5z" fill="#4b93d1"/><path d="M270 233h6a8 8 0 0 1 0 17h-6" fill="none" stroke="#4b93d1" stroke-width="5"/>'
           '<g fill="none" stroke="#93a3ab" stroke-width="3" stroke-linecap="round"><path class="st" d="M246 216q-5-7 0-13t0-13"/><path class="st" style="animation-delay:1s" d="M260 216q-5-7 0-13t0-13"/></g>')
    out += f'<g transform="translate({40 if mobile else 14} {214 if mobile else 14})">{bot}</g>'
    return svg(w, h, "A robot typing on a laptop. It says: " + " / ".join(lines), out, css)


def duck_chase():
    """A rubber duck chases the rover across the page, then the rover chases it back."""
    css = ("@keyframes go{0%{transform:translateX(-330px)}48%,100%{transform:translateX(880px)}}"
           "@keyframes back{0%,52%{transform:translateX(880px)}100%{transform:translateX(-330px)}}"
           ".go{transform:translateX(260px);animation:go 14s linear infinite}.back{transform:translateX(880px);animation:back 14s linear infinite}"
           "@keyframes sp{to{transform:rotate(360deg)}}.sp{animation:sp .7s linear infinite}"
           "@keyframes hop{0%,100%{transform:translateY(0) rotate(-5deg)}50%{transform:translateY(-15px) rotate(7deg)}}"
           ".hop{animation:hop .42s ease-in-out infinite;transform-origin:35px 90px}"
           "@keyframes shake{50%{transform:translateY(-2.5px)}}.sh{animation:shake .18s infinite}")
    wheel = lambda x: (f'<g transform="translate({x} 82)"><circle r="19" fill="#262d31" stroke="#4c575e" stroke-width="3"/>'
                       '<g class="sp"><circle r="11" fill="#e4e8ea"/><path d="M-11 0H11M0-11V11" stroke="#6d7b83" stroke-width="3"/></g>'
                       f'<circle r="4" fill="{ORANGE}"/></g>')
    rover = (f'<g class="sh"><path d="M4 34h74v14h48l10 12v18H4z" fill="{ORANGE}"/><path d="M4 66h132v12H4z" fill="{DEEP}"/>'
             '<path d="M10 28h62v8H10z" fill="#e4e8ea"/><path d="M98 34h8v16h-8z" fill="#6d7b83"/>'
             f'<rect x="84" y="12" width="44" height="26" rx="4" fill="{ORANGE}"/><circle cx="121" cy="25" r="9" fill="#12181b"/><circle cx="123" cy="23" r="3" fill="#4b93d1"/></g>'
             + wheel(28) + wheel(112))
    duck = ('<g class="hop"><path d="M4 60q-2-12 6-10q10 10 26 4h22q14 4 12 20q-4 24-34 24T4 60z" fill="#ffd23f"/>'
            '<circle cx="50" cy="38" r="20" fill="#ffd23f"/><path d="M66 36l20 4q-4 11-20 9z" fill="#ff7a1a"/>'
            '<circle cx="56" cy="32" r="4" fill="#12181b"/><path d="M47 22l14 4" stroke="#12181b" stroke-width="3" stroke-linecap="round"/>'
            '<path d="M18 70q14 14 30-2" fill="none" stroke="#e0ac12" stroke-width="4" stroke-linecap="round"/></g>')
    flip = lambda s, x, w: f'<g transform="translate({x + w} 0) scale(-1 1)">{s}</g>'
    body = (f'<path d="M0 121H840" stroke="{LINE}" stroke-width="2"/><g transform="translate(0 19)">'
            f'<g class="go">{duck}<g transform="translate(170 0)">{rover}</g></g>'
            f'<g class="back">{flip(duck, 0, 90)}{flip(rover, 160, 140)}</g></g>')
    return svg(840, 140, "A rubber duck chases a rover, then the rover chases the duck back", body, css)


def machine_card(m, jpeg):
    img = base64.b64encode(jpeg).decode()
    parts = f"{m['parts']} part{'s' * (m['parts'] != 1)}"
    out = (f'<clipPath id="c"><path d="M0 14A14 14 0 0 1 14 0H386A14 14 0 0 1 400 14V260H0Z"/></clipPath>'
           f'<image href="data:image/jpeg;base64,{img}" width="400" height="260" clip-path="url(#c)"/>'
           f'<rect y="260" width="400" height="4" fill="{ORANGE}"/>'
           + text(20, 301, fit(m["name"], 25, 270, 700), 25, TEXT, 700)
           + text(380, 301, parts, 19, MUTED, extra='text-anchor="end"'))
    return svg(400, 324, f"{m['name']}, {parts}", out)


def extend(im, x0, y0, x1, y1):
    """Crop to a box that may reach past the image, repeating the edge pixels."""
    left, top, right, bottom = max(0, -x0), max(0, -y0), max(0, x1 - im.width), max(0, y1 - im.height)
    w, h = im.size
    wide = Image.new("RGB", (w + left + right, h))
    wide.paste(im, (left, 0))
    if left:
        wide.paste(im.crop((0, 0, 1, h)).resize((left, h)), (0, 0))
    if right:
        wide.paste(im.crop((w - 1, 0, w, h)).resize((right, h)), (left + w, 0))
    full = Image.new("RGB", (wide.width, h + top + bottom))
    full.paste(wide, (0, top))
    if top:
        full.paste(wide.crop((0, 0, wide.width, 1)).resize((wide.width, top)), (0, 0))
    if bottom:
        full.paste(wide.crop((0, h - 1, wide.width, h)).resize((wide.width, bottom)), (0, top + h))
    return full.crop((x0 + left, y0 + top, x1 + left, y1 + top))


def frame(data, w=640, h=416):
    """Trim the empty backdrop, then centre the render on a uniform plate."""
    im = Image.open(io.BytesIO(data)).convert("RGB")
    im.thumbnail((1400, 1400))
    px = im.convert("HSV")
    # Backdrops are pale and grey, so keep whatever is coloured or dark.
    _, s, v = px.split()
    mask = Image.merge("RGB", (s.point(lambda p: 255 * (p > 60)), v.point(lambda p: 255 * (p < 120)), Image.new("L", im.size)))
    box = mask.getbbox() or (0, 0, *im.size)
    m = round(max(box[2] - box[0], box[3] - box[1]) * .07)
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    bw, bh = box[2] - box[0] + 2 * m, box[3] - box[1] + 2 * m
    bw, bh = max(bw, bh * w / h), max(bh, bw * h / w)
    k = min(1, im.width / bw, im.height / bh)
    if k < 1:  # not enough backdrop around it: stretch its edges outwards
        im = extend(im, round(cx - bw / 2), round(cy - bh / 2), round(cx + bw / 2), round(cy + bh / 2))
    else:
        x = min(max(0, cx - bw / 2), im.width - bw)
        y = min(max(0, cy - bh / 2), im.height - bh)
        im = im.crop((round(x), round(y), round(x + bw), round(y + bh)))
    buf = io.BytesIO()
    im.resize((w, h), Image.LANCZOS).save(buf, "JPEG", quality=84, optimize=True)
    return buf.getvalue()


def repo_card(r):
    names = [((".sldasm",), "assembly", "assemblies"), ((".sldprt",), "CAD part", "CAD parts"),
             ((".py",), "Python file", "Python files"), ((".ipynb",), "notebook", "notebooks"),
             ((".ino", ".cpp", ".c", ".h"), "firmware file", "firmware files"),
             ((".m", ".slx"), "MATLAB file", "MATLAB files"), ((".html",), "web page", "web pages"), ((".zip",), "download", "downloads")]
    facts = []
    for exts, one, many in names:
        n = sum(r["kinds"].get(e, 0) for e in exts)
        if n:
            facts.append(f"{n} {one if n == 1 else many}")
    if r["stargazers_count"]:
        facts.append(f"{r['stargazers_count']} star{'s' * (r['stargazers_count'] != 1)}")
    out = text(26, 48, fit(r["name"], 24, 368, 700), 24, TEXT, 700)
    lines = wrap(r["about"], 17, 368, 2)
    if lines and lines[-1].endswith("…"):  # too long: the first sentence reads better than a cut
        lines = wrap(re.split(r"(?<=[.!?])\s", r["about"])[0], 17, 368, 2)
    for i, line in enumerate(lines):
        out += text(26, 80 + i * 24, line, 17, MUTED)
    out += f'<path d="M26 126H394" stroke="{LINE}"/>'
    date = nice_date(r["pushed_at"])
    out += text(26, 154, fit(", ".join(facts[:2]), 16, 250), 16, ORANGE)
    out += text(394, 154, date, 16, MUTED, extra='text-anchor="end"')
    return svg(420, 176, f"{r['name']}, updated {date}", out)


# ---------- README ----------

def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def picture(name, alt):
    return (f'<picture><source media="(max-width: 600px)" srcset="assets/{name}-mobile.svg">'
            f'<img src="assets/{name}.svg" alt="{html.escape(alt)}" width="100%"></picture>')


def grid(cells, px):
    return '<p>\n' + "\n".join(
        f'<a href="{html.escape(url)}"><img src="assets/{src}" alt="{html.escape(alt)}" width="{px}"></a>'
        for url, src, alt in cells) + "\n</p>"


def main():
    repos, machines, commits = collect()
    days = contributions()
    ASSETS.mkdir(exist_ok=True)
    keep = set()

    def write(name, content):
        keep.add(name)
        (ASSETS / name).write_text(content, "utf-8")

    for suffix, mobile in (("", False), ("-mobile", True)):
        write(f"hero{suffix}.svg", hero(repos, machines, mobile))
        write(f"build-log{suffix}.svg", build_log(repos, machines, commits, mobile))
        write(f"robot{suffix}.svg", robot(repos, mobile))

    write("duck-chase.svg", duck_chase())

    version = hashlib.sha1(Path(__file__).read_bytes()).hexdigest()[:8]
    cards = []
    for m in machines:
        name = f"machine-{slug(m['repo']['name'] + '-' + (m['folder'] if m['folder'] != '.' else m['name']))}.svg"
        stamp = f"<!-- {m['pic']['sha'][:12]} {m['parts']} {version} {slug(m['name'])} -->"
        old = ASSETS / name
        if old.exists() and stamp in old.read_text("utf-8"):
            keep.add(name)
        else:
            write(name, machine_card(m, frame(download(m["repo"], m["pic"]["path"]))) + stamp + "\n")
        folder = "" if m["folder"] == "." else quote(m["folder"])
        cards.append((f"https://github.com/{USER}/{m['repo']['name']}/tree/{m['repo']['default_branch']}/{folder}",
                      name, f"{m['name']}, {m['parts']} parts"))
    repo_cells = []
    for r in repos[:CFG["repos_shown"]]:
        name = f"repo-{slug(r['name'])}.svg"
        write(name, repo_card(r))
        repo_cells.append((r["html_url"], name, f"{r['name']}: {r['about']}"))

    sections = {}
    n = CFG["machines_shown"]
    if cards:
        block = f"## 🤖 Machines\n\n{grid(cards[:n], 270)}"
        if cards[n:]:
            block += (f"\n\n<details>\n<summary><b>Show {len(cards) - n} more</b></summary>\n<br>\n\n"
                      f"{grid(cards[n:], 270)}\n\n</details>")
        sections["machines"] = block
    else:
        sections["machines"] = ""
    sections["repos"] = f"## 📦 Repositories\n\n{grid(repo_cells, 408)}" if repo_cells else ""
    if days:
        for suffix, mobile in (("", False), ("-mobile", True)):
            art, alt = activity(days, mobile)
            write(f"activity{suffix}.svg", art)
            if not mobile:
                sections["activity"] = f"## 🔥 Activity\n\n{picture('activity', alt)}"
    else:
        keep |= {"activity.svg", "activity-mobile.svg"}

    for f in ASSETS.glob("*.svg"):  # drop cards of removed projects
        if f.name not in keep:
            f.unlink()

    readme = (ROOT / "README.md").read_text("utf-8")
    for key, block in sections.items():
        readme, hits = re.subn(rf"(<!-- AUTO:{key} -->).*?(<!-- /AUTO:{key} -->)",
                               lambda m: f"{m[1]}\n{block}\n{m[2]}", readme, flags=re.S)
        if not hits:
            print(f"README has no AUTO:{key} section, skipped")
    (ROOT / "README.md").write_text(readme, "utf-8")
    print(f"{len(repos)} repositories, {len(machines)} machines, contributions: {'yes' if days else 'no'}")


if __name__ == "__main__":
    main()
