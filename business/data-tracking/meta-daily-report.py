#!/usr/bin/env python3
"""
meta-daily-report.py: yesterday's Meta ads, matched to real Medusa orders, emailed each morning.
READ-ONLY on Meta and Medusa. Replaces meta-rules-check.py (paused 2026-12-07).

    ./meta-daily-report.py                  # yesterday: save, email, notify (once per day)
    ./meta-daily-report.py --force          # send again even if today's report already went
    ./meta-daily-report.py --no-send        # build and save only
    ./meta-daily-report.py --date 2026-12-16

How a sale is tied to an ad:
  1. The order's utm_campaign + utm_content (ids, or names on older ads).
  2. No tag at all: the one ad Meta credits that day with an
     otherwise unmatched purchase of the same amount. Marked "matched by Meta".
  Upsells follow their parent order: they add revenue, not a sale.
If Medusa can't be reached, the report falls back to Meta's own numbers and says so.

Needs ~/.config/meta-ads/.env: ACCESS_TOKEN, AD_ACCOUNT_ID, RESEND_API_KEY, ALERT_TO.
"""
import argparse, base64, datetime as dt, glob, html, json, math, os, pathlib, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
from collections import defaultdict
from zoneinfo import ZoneInfo

V = "v25.0"
HERE = pathlib.Path(__file__).resolve().parent
REPORTS = HERE / "reports"
SENT = REPORTS / "meta-daily-last-sent.txt"
TZ = ZoneInfo("America/Chicago")      # the ad account's timezone
BASE_DAYS = 14                        # baseline for the cost-per-sale alert
RECENT_DAYS = 3
BASE_MIN_SALES = 5                    # fewer than this is no baseline
UNLUCKY = 0.03                        # alert only when a slump this bad has <3% odds

SQL = r"""
select o.id, o.display_id, to_char(o.created_at at time zone 'America/Chicago','YYYY-MM-DD') as day,
  o.metadata->>'content_name' cn, o.metadata->>'is_ppu' ppu, o.metadata->>'original_order_id' parent,
  o.metadata->>'event_source_url' url, o.metadata->>'utm_source' us,
  o.metadata->>'utm_campaign' uca, o.metadata->>'utm_content' uc,
  (select s.totals->>'paid_total' from order_summary s where s.order_id=o.id and s.deleted_at is null
     order by s.version desc limit 1) paid,
  (select string_agg(li.title,' + ') from order_item oi join order_line_item li on li.id=oi.item_id
     where oi.order_id=o.id and oi.version=o.version) items
from "order" o
where o.created_at >= ($1::timestamp at time zone 'America/Chicago')
  and o.created_at <  ($2::timestamp at time zone 'America/Chicago')
  and o.canceled_at is null and o.deleted_at is null
  and coalesce(o.email,'') !~* '(^(richthewriterguy|txthruxton)(\+[^@]*)?@|@example\.|\.test$|\.invalid$|^smoke@)'
order by o.created_at"""


def load_env():
    env = {}
    for line in (pathlib.Path.home() / ".config/meta-ads/.env").read_text().splitlines():
        line = line.strip().removeprefix("export ")
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip("\"'")
            if v:
                env.setdefault(k.strip(), v)
    return env


# ── Fetch ──────────────────────────────────────────────────────────────────
def graph(token, path, paged=True, **q):
    """GET from the Graph API. Errors never include the URL, which holds the token."""
    q["access_token"] = token
    if paged:
        q.setdefault("limit", "200")
    url = f"https://graph.facebook.com/{V}/{path}?" + urllib.parse.urlencode(q)
    out = []
    while url:
        for attempt in range(6):
            try:
                with urllib.request.urlopen(url, timeout=90) as r:
                    page = json.load(r)
                break
            except urllib.error.HTTPError as e:
                try:
                    err = json.loads(e.read().decode(errors="replace")).get("error", {})
                except ValueError:
                    err = {}
                if err.get("code") in (1, 2, 4, 17, 80000, 80004) or e.code >= 500:
                    last = err.get("message", f"HTTP {e.code}")
                    time.sleep(30 * (attempt + 1))
                    continue
                raise RuntimeError(f"Meta said: {err.get('message', f'HTTP {e.code}')}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                last = "no network connection"      # common right after login
                time.sleep(20 * (attempt + 1))
        else:
            raise RuntimeError(f"Meta could not be reached: {last}")
        if not paged:
            return page
        out += page.get("data", [])
        url = (page.get("paging") or {}).get("next")
    return out


def fetch_orders(since, until):
    js = ("const{Client}=require('pg');(async()=>{const c=new Client({connectionString:process.env.DATABASE_URL,"
          "ssl:process.env.DATABASE_URL.includes('railway.internal')?false:{rejectUnauthorized:false}});"
          "await c.connect();await c.query('SET default_transaction_read_only=on');"
          f"const r=await c.query({json.dumps(SQL)},{json.dumps([since, until])});"
          "console.log('ORDERS_B64:'+Buffer.from(JSON.stringify(r.rows)).toString('base64')+':END');await c.end()})()"
          ".catch(e=>{console.error('ERR',e.message);process.exit(1)})")
    b64 = base64.b64encode(js.encode()).decode()
    home = str(pathlib.Path.home())
    found = sorted(glob.glob(f"{home}/.local/share/mise/installs/node/*/bin/railway"))
    rw = found[-1] if found else "railway"
    env = dict(os.environ, PATH=f"{os.path.dirname(rw)}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    cmd = [rw, "ssh", "--project", "3f81ffdb-8676-4e44-b460-131fe6d32b5a", "--environment", "production",
           "--service", "NOS_prod", "-i", f"{home}/.ssh/railway-nos",
           f"cd /app && echo {b64} | base64 -d | NODE_PATH=/app/node_modules node -"]
    err = ""
    for attempt in range(3):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL)
            if "ORDERS_B64:" in r.stdout and ":END" in r.stdout:
                return json.loads(base64.b64decode(r.stdout.split("ORDERS_B64:")[1].split(":END")[0])), None
            err = (r.stderr.strip().splitlines() or ["no output"])[-1][:200]
        except (subprocess.TimeoutExpired, OSError, ValueError) as e:
            err = type(e).__name__
        time.sleep(15)
    return None, err


# ── Model ──────────────────────────────────────────────────────────────────
def act(row, key, kind):
    return next((float(a["value"]) for a in row.get(key) or [] if a["action_type"] == kind), 0.0)


def match_orders(orders, rows):
    """Attach each order to an ad. Returns parent sales: {day, no, value, upsell, ad, camp, how, items}."""
    ads, camp_names = {}, {}
    for r in rows:
        ads[r["ad_id"]] = r
        camp_names[r["campaign_id"]] = r["campaign_name"]
    # in-app browsers turn spaces into +, and older links used lowercase campaign names
    norm = lambda x: " ".join((x or "").replace("+", " ").lower().split())
    real_name = {norm(n): n for n in camp_names.values()}
    by_name, on_day = defaultdict(set), {}
    for r in rows:
        by_name[(norm(r["campaign_name"]), norm(r["ad_name"]))].add(r["ad_id"])
        on_day[(r["date_start"], r["ad_id"])] = r
    sales, index = [], {}
    for o in orders:
        if o["ppu"] == "true" and o["parent"]:
            continue
        c, a = o["uca"], o["uc"]
        cname = camp_names.get(c) or real_name.get(norm(c))
        ad = a if a in ads else None
        if not ad and cname:
            # the same ad name can sit in two packs: prefer the one Meta credits that day, then the one that spent
            same = by_name.get((norm(cname), norm(a)), set())
            today = [on_day[(o["day"], x)] for x in same if (o["day"], x) in on_day]
            for pool in (same, [r["ad_id"] for r in today if act(r, "actions", "omni_purchase")],
                         [r["ad_id"] for r in today if float(r["spend"]) > 0]):
                if len(pool) == 1:
                    ad = next(iter(pool))
                    break
        camp = ads[ad]["campaign_name"] if ad else cname
        s = dict(id=o["id"], day=o["day"], no=o["display_id"], value=float(o["paid"] or 0), upsell=0.0, ad=ad,
                 camp=camp, how="tag" if camp else None, items=o["items"] or "", url=o["url"] or "", us=o["us"])
        sales.append(s)
        index[o["id"]] = s
    stray = []
    for o in orders:
        if o["ppu"] == "true" and o["parent"]:
            if o["parent"] in index:
                index[o["parent"]]["upsell"] += float(o["paid"] or 0)
            else:
                stray.append(o)
    # untagged orders: the single ad Meta credits with that exact amount
    taken = defaultdict(lambda: [0, 0.0])
    for s in sales:
        if s["ad"]:
            taken[(s["day"], s["ad"])][0] += 1
            taken[(s["day"], s["ad"])][1] += s["value"]
    for s in sales:
        if s["camp"] or s["us"] or not s["value"]:
            continue
        hits = []
        for r in rows:
            t = taken[(r["date_start"], r["ad_id"])]
            if r["date_start"] == s["day"] and act(r, "actions", "omni_purchase") > t[0] \
                    and abs(act(r, "action_values", "omni_purchase") - t[1] - s["value"]) < 0.05:
                hits.append(r)
        if len(hits) == 1:
            s.update(ad=hits[0]["ad_id"], camp=hits[0]["campaign_name"], how="meta")
            taken[(s["day"], s["ad"])][0] += 1
            taken[(s["day"], s["ad"])][1] += s["value"]
    return sales, stray


def meta_sales(rows):
    """Fallback when Medusa is unreachable."""
    out = []
    for r in rows:
        n = int(act(r, "actions", "omni_purchase"))
        for i in range(n):
            out.append(dict(day=r["date_start"], no=None, upsell=0.0, ad=r["ad_id"], camp=r["campaign_name"],
                            how="meta", items="", url="", us=None,
                            value=act(r, "action_values", "omni_purchase") / n))
    return out


def poisson_at_most(k, mu):
    return sum(math.exp(-mu) * mu ** i / math.factorial(i) for i in range(k + 1))


def money(x, cents=True):
    return f"${x:,.2f}" if cents else f"${x:,.0f}"


def roas(rev, spend):
    return f"{rev / spend:.2f}x" if spend >= 0.01 else "n/a"


def find_alerts(day, rows, sales, acct, camps, ads):
    out = []
    days = lambda a, b: {str(day - dt.timedelta(days=i)) for i in range(a, b)}
    spend = defaultdict(float)                       # (campaign_id, day)
    for r in rows:
        spend[(r["campaign_id"], r["date_start"])] += float(r["spend"])
    total = lambda ds: sum(v for (c, d), v in spend.items() if d in ds)
    if acct.get("account_status") != 1:
        out.append("Your Meta ad account is not active. Check Billing and Account Quality in Ads Manager.")
    live = {c["id"]: c for c in camps if c["effective_status"] in ("ACTIVE", "WITH_ISSUES")}
    if not live:
        out.append("No campaigns are turned on.")
    for a in ads:
        if a.get("campaign", {}).get("id") in live and a["effective_status"] in ("DISAPPROVED", "WITH_ISSUES"):
            what = "was rejected by Meta" if a["effective_status"] == "DISAPPROVED" else "has a delivery problem"
            out.append(f"Ad \"{a['name']}\" ({a['campaign']['name']}) {what}.")
    for c in camps:
        sp = spend[(c["id"], str(day))]
        before = [spend[(c["id"], d)] for d in days(1, 4)]
        if c["id"] in live and sp < 0.01 and min(before) >= 1:
            out.append(f"{c['name']} is on but spent nothing. It had been spending about "
                       f"{money(sum(before) / 3)} a day.")
        budget = float(c.get("daily_budget") or 0) / 100
        if budget and sp > 1.5 * budget:
            out.append(f"{c['name']} spent {money(sp)} against a {money(budget)} daily budget.")
    recent, base = days(0, RECENT_DAYS), days(RECENT_DAYS, RECENT_DAYS + BASE_DAYS)
    n = lambda ds: sum(1 for s in sales if s["camp"] and s["day"] in ds)
    n_r, n_b, sp_r, sp_b = n(recent), n(base), total(recent), total(base)
    if n_b >= BASE_MIN_SALES and sp_b:
        usual = sp_b / n_b
        expected = sp_r / usual
        if n_r < expected and poisson_at_most(n_r, expected) < UNLUCKY:
            now = f"{money(sp_r / n_r)} per sale" if n_r else "no sales"
            out.append(f"Cost per sale has jumped: {money(sp_r)} spent over the last {RECENT_DAYS} days with {now}. "
                       f"The {BASE_DAYS} days before that ran {money(usual)} per sale.")
    return out


# ── Render ─────────────────────────────────────────────────────────────────
def build(day, rows, sales, stray, alerts, medusa_err):
    d = str(day)
    week = {str(day - dt.timedelta(days=i)) for i in range(1, 8)}
    meta = {r["ad_id"]: r for r in rows}

    def stats(spend_test, sale_test, ds):
        sp = sum(float(r["spend"]) for r in rows if r["date_start"] in ds and spend_test(r))
        hit = [s for s in sales if s["camp"] and s["day"] in ds and sale_test(s)]
        return sp, len(hit), sum(s["value"] + s["upsell"] for s in hit)

    def line(level, name, spend_test, sale_test):
        return dict(level=level, name=name, y=stats(spend_test, sale_test, {d}), w=stats(spend_test, sale_test, week),
                    running=len({r["date_start"] for r in rows if r["date_start"] in week and spend_test(r)
                                 and float(r["spend"]) > 0}))

    yes = lambda _: True
    lines = []
    today_rows = [r for r in rows if r["date_start"] == d and float(r["spend"]) > 0]
    sold = [s for s in sales if s["camp"] and s["day"] == d]
    spend_by = defaultdict(float)
    for r in today_rows:
        for k in (("c", r["campaign_name"]), ("s", r["adset_id"]), ("a", r["ad_id"])):
            spend_by[k] += float(r["spend"])
    camps = sorted({r["campaign_name"] for r in today_rows} | {s["camp"] for s in sold},
                   key=lambda c: -spend_by[("c", c)])
    for c in camps:
        lines.append(line("campaign", c, lambda r, c=c: r["campaign_name"] == c, lambda s, c=c: s["camp"] == c))
        sale_ads = {s["ad"] for s in sold if s["camp"] == c and s["ad"]}
        ids = {r["ad_id"] for r in today_rows if r["campaign_name"] == c} | sale_ads
        sets = sorted({meta[a]["adset_id"] for a in ids}, key=lambda x: -spend_by[("s", x)])
        for st in sets:
            nm = next(r["adset_name"] for r in reversed(rows) if r["adset_id"] == st)
            lines.append(line("pack", nm, lambda r, st=st: r["adset_id"] == st,
                              lambda s, st=st: s["ad"] and meta[s["ad"]]["adset_id"] == st))
            mine = sorted((a for a in ids if meta[a]["adset_id"] == st), key=lambda a: -spend_by[("a", a)])
            small = [a for a in mine if spend_by[("a", a)] < 1 and a not in sale_ads]
            if len(small) == 1:                      # one tiny ad: just name it
                small = []
            for a in mine:
                if a not in small:
                    lines.append(line("ad", meta[a]["ad_name"], lambda r, a=a: r["ad_id"] == a,
                                      lambda s, a=a: s["ad"] == a))
            if small:
                lines.append(line("ad", f"{len(small)} ad{'s' * (len(small) > 1)} under $1",
                                  lambda r, x=set(small): r["ad_id"] in x, lambda s, x=set(small): s["ad"] in x))
    tot = line("total", "All ads", yes, yes)
    everything = [s for s in sales if s["day"] == d]
    store = sum(s["value"] + s["upsell"] for s in everything) + sum(float(o["paid"] or 0) for o in stray if o["day"] == d)
    return dict(day=day, lines=lines, tot=tot, sold=sold, everything=everything, store=store, alerts=alerts,
                medusa_err=medusa_err, meta=meta,
                meta_n=sum(act(r, "actions", "omni_purchase") for r in rows if r["date_start"] == d),
                meta_v=sum(act(r, "action_values", "omni_purchase") for r in rows if r["date_start"] == d))


def where_from(s, m):
    if s["camp"]:
        nm = m["meta"][s["ad"]]["ad_name"] if s["ad"] else f"{s['camp']} (ad not known)"
        return f"Ad: {nm}" + (" (matched by Meta)" if s["how"] == "meta" else "")
    if s["us"]:
        return f"Link: {s['us']}"
    return "Funnel page, no ad tag" if "/offers/" in s["url"] else "Store, no tag"


def subject(m):
    sp, n, rev = m["tot"]["y"]
    s = f"Ads {m['day']:%a %b} {m['day'].day}: {money(sp, False)} spent, {n} sale{'s' * (n != 1)}, {roas(rev, sp)}"
    return f"ALERT ({len(m['alerts'])}): {s}" if m["alerts"] else s


def week_text(l):
    sp, n, rev = l["w"]
    if not l["running"]:
        return "New: no earlier days to compare"
    k = l["running"]
    over = "7-day average" if k == 7 else f"Average over {k} earlier day{'s' * (k > 1)}"
    return f"{over}: {money(sp / k)}/day, {n / k:.1f} sales/day, {roas(rev, sp)}"


def render_text(m):
    out = [subject(m), "", "ALERTS"] + ([f"- {a}" for a in m["alerts"]] or ["- None"]) + [""]
    if m["medusa_err"]:
        out += ["Medusa could not be reached, so sales below are Meta's own count, without upsells.", ""]
    pad = {"campaign": "", "pack": "  ", "ad": "    ", "total": ""}
    for l in m["lines"] + [m["tot"]]:
        sp, n, rev = l["y"]
        out += [f"{pad[l['level']]}{l['name']}: {money(sp)} spent, {n} sales, {money(rev)}, {roas(rev, sp)}",
                f"{pad[l['level']]}  {week_text(l)}"]
    if not m["medusa_err"]:
        out += ["", "ORDERS"] + [f"- #{s['no']} {money(s['value'] + s['upsell'])}"
                + (f" (includes {money(s['upsell'])} upsell)" if s["upsell"] else "")
                + f" | {s['items']} | {where_from(s, m)}" for s in m["everything"]]
        out += [f"All store sales: {len(m['everything'])} orders, {money(m['store'])}"]
    out += [f"Meta's own count: {m['meta_n']:.0f} sales, {money(m['meta_v'])}"]
    return "\n".join(out)


def render_html(m):
    e = html.escape
    sp, n, rev = m["tot"]["y"]
    num = "padding:4px 6px 9px;border-bottom:1px solid #ddd;text-align:right;white-space:nowrap"
    h2 = "font-size:20px;margin:28px 0 8px;color:#8b0000"
    p = [f'<div style="font:16px/1.45 Arial,sans-serif;color:#222;max-width:680px;margin:0 auto">',
         f'<h1 style="font-size:24px;margin:8px 0;color:#8b0000">Ads for {m["day"]:%A, %B} {m["day"].day}</h1>',
         f'<p style="font-size:20px;margin:6px 0"><b>{money(sp)}</b> spent, <b>{n}</b> sale{"s" * (n != 1)}, '
         f'<b>{money(rev)}</b> back: <b>{roas(rev, sp)}</b></p>',
         f'<p style="margin:4px 0;color:#555">{e(week_text(m["tot"]))}</p>']
    if m["alerts"]:
        p += ['<div style="background:#fdecea;border-left:5px solid #8b0000;padding:10px 14px;margin:18px 0">'
              '<b>Needs a look</b><ul style="margin:6px 0;padding-left:20px">',
              *(f"<li>{e(a)}</li>" for a in m["alerts"]), "</ul></div>"]
    else:
        p += ['<p style="background:#eef6ee;border-left:5px solid #3a7d3a;padding:10px 14px;margin:18px 0">'
              'No major problems found.</p>']
    if m["medusa_err"]:
        p += ['<p style="background:#fff6e0;border-left:5px solid #c98a00;padding:10px 14px">Medusa could not be '
              "reached, so sales here are Meta's own count, without upsells.</p>"]
    p += [f'<h2 style="{h2}">By campaign, pack and ad</h2><table style="border-collapse:collapse;width:100%">',
          '<tr style="background:#8b0000;color:#fff">' + "".join(
              f'<th style="padding:8px 6px;text-align:{a}">{t}</th>' for t, a in
              (("Spent", "left"), ("Sales", "right"), ("Revenue", "right"), ("ROAS", "right"))) + "</tr>"]
    look = {"campaign": ("background:#f3e6d0;font-weight:bold", 0), "pack": ("background:#faf5ec;font-weight:bold", 8),
            "ad": ("", 18), "total": ("background:#f3e6d0;font-weight:bold", 0)}
    for l in m["lines"] + [m["tot"]]:
        a, b, c = l["y"]
        st, ind = look[l["level"]]
        # a zero-width space after _ lets long campaign names wrap on a phone
        nm = e(l["name"]).replace("_", "_&#8203;")
        # name on its own row: five columns don't fit a phone
        p.append(f'<tr style="{st}"><td colspan="4" style="padding:9px 6px 0 {6 + ind}px">{nm}'
                 f'<div style="font-size:14px;font-weight:normal;color:#666">{e(week_text(l))}</div></td></tr>'
                 f'<tr style="{st}"><td style="{num};text-align:left;padding-top:4px;padding-left:{6 + ind}px">{money(a)}</td><td style="{num}">{b}</td><td style="{num}">{money(c)}</td>'
                 f'<td style="{num}">{roas(c, a)}</td></tr>')
    p.append("</table>")
    if not m["medusa_err"]:
        p.append(f'<h2 style="{h2}">Every order that day</h2>')
        for s in m["everything"]:
            up = f' (includes {money(s["upsell"])} upsell)' if s["upsell"] else ""
            unpaid = "" if s["value"] else " <b>Not marked paid in Medusa</b>"
            p.append(f'<p style="margin:10px 0"><b>#{s["no"]}: {money(s["value"] + s["upsell"])}</b>{up}{unpaid}<br>'
                     f'{e(s["items"])}<br><span style="color:#555">{e(where_from(s, m))}</span></p>')
        if not m["everything"]:
            p.append("<p>No orders.</p>")
        p.append(f'<p><b>All store sales: {len(m["everything"])} order{"s" * (len(m["everything"]) != 1)}, '
                 f'{money(m["store"])}</b></p>')
    p.append(f'<p style="font-size:14px;color:#666;margin-top:24px">Sales come from Medusa, by order date, and include '
             f"upsells, shipping and tax. Refunds may not be taken out. Meta's own count for the day: "
             f'{m["meta_n"]:.0f} sale{"s" * (m["meta_n"] != 1)}, {money(m["meta_v"])}. Averages cover the days '
             f'each one spent money in the week before.</p></div>')
    return "\n".join(p)


# ── Deliver ────────────────────────────────────────────────────────────────
def notify(title, body, urgent=False):
    try:
        subprocess.run(["notify-send", "-u", "critical" if urgent else "normal", title, body], timeout=10,
                       capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


def send_email(env, subj, text, html_body=None):
    if not env.get("RESEND_API_KEY") or not env.get("ALERT_TO"):
        return False, "RESEND_API_KEY or ALERT_TO is not set"
    msg = {"from": env.get("ALERT_FROM", "Daily Ad Report <alerts@crowmail.co>"),
           "to": [x.strip() for x in env["ALERT_TO"].split(",")], "subject": subj, "text": text}
    if html_body:
        msg["html"] = html_body
    req = urllib.request.Request("https://api.resend.com/emails", data=json.dumps(msg).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {env['RESEND_API_KEY']}",
                                          "Content-Type": "application/json", "User-Agent": "daily-report"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return True, json.load(r).get("id")
    except urllib.error.HTTPError as e:
        return False, e.read().decode(errors="replace")[:200]
    except (urllib.error.URLError, TimeoutError) as e:
        return False, type(e).__name__


def collect(env, day):
    tok, acct_id = env["ACCESS_TOKEN"], "act_" + env["AD_ACCOUNT_ID"].removeprefix("act_")
    since = day - dt.timedelta(days=RECENT_DAYS + BASE_DAYS)
    rows = graph(tok, f"{acct_id}/insights", level="ad", time_increment="1",
                 fields="spend,actions,action_values,ad_id,ad_name,adset_id,adset_name,campaign_id,campaign_name",
                 time_range=json.dumps({"since": str(since), "until": str(day)}))
    rows.sort(key=lambda r: r["date_start"])
    acct = graph(tok, acct_id, paged=False, fields="account_status,timezone_name")
    if acct.get("timezone_name") != TZ.key:
        print(f"note: ad account timezone is {acct.get('timezone_name')}, orders are counted in {TZ.key}")
    camps = graph(tok, f"{acct_id}/campaigns", fields="name,effective_status,daily_budget,stop_time")
    ads = graph(tok, f"{acct_id}/ads", fields="name,effective_status,campaign{id,name}", filtering=json.dumps(
        [{"field": "effective_status", "operator": "IN", "value": ["DISAPPROVED", "WITH_ISSUES"]}]))
    orders, err = fetch_orders(str(since), str(day + dt.timedelta(days=1)))
    sales, stray = match_orders(orders, rows) if orders is not None else (meta_sales(rows), [])
    return build(day, rows, sales, stray, find_alerts(day, rows, sales, acct, camps, ads), err)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--no-send", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    today = dt.datetime.now(TZ).date()
    day = dt.date.fromisoformat(args.date) if args.date else today - dt.timedelta(days=1)
    REPORTS.mkdir(exist_ok=True)
    if not (args.no_send or args.force or args.date) and SENT.exists() and SENT.read_text().strip() == str(day):
        print(f"already sent for {day}")
        return 0
    env = load_env()
    try:
        m = collect(env, day)
        subj, text, page = subject(m), render_text(m), render_html(m)
    except Exception as e:                       # a silent failure is worse than an ugly email
        why = str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}"
        print(f"FAILED: {why}", file=sys.stderr)
        if not args.no_send:
            notify("Daily ad report failed", why, True)
            print(send_email(env, "Daily ad report FAILED", f"The ad report for {day} could not be built.\n\n{why}"))
        return 1
    (REPORTS / f"meta-daily-{day}.html").write_text(page)
    print(text)
    if args.no_send:
        return 0
    ok, info = send_email(env, subj, text, page)
    print(f"\nemail {'sent' if ok else 'FAILED'}: {info}")
    notify(subj, "\n".join(m["alerts"][:3]) or "No major problems found.", bool(m["alerts"]))
    if ok and not args.date:
        SENT.write_text(str(day))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
