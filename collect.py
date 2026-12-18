"""Build a public scoreboard, lineup and injury snapshot using only public sports data."""
import hashlib
import io
import json
import re
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pdfplumber
import requests

ET = ZoneInfo("America/New_York")
NOW = datetime.now(timezone.utc).replace(microsecond=0)
TODAY = NOW.astimezone(ET)
CHECK = NOW.isoformat()
FILE = Path("feed.json")
BOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
PDF = "https://ak-static.cms.nba.com/referee/injury/"
INDEX = "https://www.nba.com/players/injury-report"
CODES = dict(zip(
    "Hawks Celtics Nets Hornets Bulls Cavaliers Mavericks Nuggets Pistons Warriors Rockets Pacers Clippers Lakers Grizzlies Heat Bucks Timberwolves Pelicans Knicks Thunder Magic 76ers Suns Blazers Kings Spurs Raptors Jazz Wizards".split(),
    "ATL BOS BKN CHA CHI CLE DAL DEN DET GSW HOU IND LAC LAL MEM MIA MIL MIN NOP NYK OKC ORL PHI PHX POR SAC SAS TOR UTA WAS".split(),
    strict=True))
ALIASES = dict(GS="GSW", NY="NYK", SA="SAS", NO="NOP", WSH="WAS", UTAH="UTA", PHO="PHX")


def read(url):
    response = requests.get(url, timeout=18, headers={"User-Agent":"Mozilla/5.0 (NBA public feed)", "Referer":"https://www.nba.com/"})
    response.raise_for_status()
    return response


def schedule(old):
    first = (TODAY - timedelta(hours=5)).date()
    archive = dict(old["prior_games"])
    days = {}
    for offset in range(-1, 4):
        day = first + timedelta(days=offset)
        rows = []
        for event in read(f"{BOARD}?dates={day:%Y%m%d}").json()["events"]:
            tip = datetime.fromisoformat(event["date"]).astimezone(ET)
            if tip.date() != day:
                continue
            game = event["competitions"][0]
            sides = {x["homeAway"]:x for x in game["competitors"]}
            status = event["status"]["type"]
            row = dict(date=str(day), tip_utc=event["date"], t=tip.strftime("%I:%M %p").lstrip("0"),
                       venue=game.get("venue", {}).get("fullName","NBA game"), state=status["state"],
                       postponed=status["name"] in ("STATUS_CANCELED","STATUS_POSTPONED"),
                       final=[sides[k]["score"] for k in ("away","home")] if status["completed"] else None)
            for side, item in sides.items():
                name = item["team"]["abbreviation"]
                row[side[0]] = ALIASES.get(name, name)
                row[side[0]+"_name"] = item["team"]["displayName"]
            rows.append(row)
        (archive if offset < 0 else days)[str(day)] = rows
    return dict(date=str(first), games=days[str(first)], by_date=days, prior_games=archive, source_url=BOARD)


def lineups(old):
    saved = {k:dict(v) for k,v in old.items() if k[:10] >= str(TODAY.date()-timedelta(days=1))}
    url = f"https://stats.nba.com/js/data/leaders/00_daily_lineups_{TODAY:%Y%m%d}.json"
    for game in read(url).json()["games"]:
        pair = [game[k+"Team"] for k in ("away","home")]
        matchup = "@".join(t["teamAbbreviation"] for t in pair)
        key = f"{TODAY.date()} {matchup}"
        for team in pair:
            abbr = team["teamAbbreviation"]
            starters = [p for p in team.get("players",[]) if p.get("position") in ("G","F","C","PG","SF","PF","SG")]
            names = [p.get("playerName") for p in starters]
            if len(names)!=5 or len(set(names))!=5 or not all(names):
                continue
            state = starters[0].get("lineupStatus")
            if state not in ("Expected","Confirmed") or any(p.get("lineupStatus")!=state for p in starters):
                continue
            entry = saved.setdefault(key,{})
            if state=="Confirmed" or entry.get(abbr,{}).get("status")!="Confirmed":
                entry[abbr] = dict(names=names,status=state)
    return saved


def table(doc):
    labels = "GameDate GameTime Matchup Team PlayerName CurrentStatus Reason".lower().split()
    starts = {}
    for word in doc.pages[0].extract_words():
        key = word["text"].lower()
        if key in labels:
            starts.setdefault(key,word["x0"])
    edges = [starts[x] for x in labels]
    if sorted(set(edges))!=edges:
        raise ValueError("Unrecognized column layout")
    for page in doc.pages:
        words = sorted(page.extract_words(x_tolerance=2),key=lambda w:w["top"])
        while words:
            end = 1
            while end<len(words) and words[end]["top"]-words[0]["top"]<=3.5:
                end+=1
            cells = [""]*7
            for w in sorted(words[:end],key=lambda x:x["x0"]):
                j = max(0,bisect_right(edges,w["x0"])-1)
                cells[j] += " "+w["text"]
            yield [c.strip() for c in cells]
            words = words[end:]


def normalize_family(name):
    return re.sub(r"(?<=[a-z])(III|II|IV|Jr|Sr)$",r" \1",name.strip())


def extract(raw, stamp, url):
    pending, clubs, players = [], [], {}
    team = day = game = None
    with pdfplumber.open(io.BytesIO(raw)) as doc:
        header = re.sub(r"\s+", "", doc.pages[0].extract_text()).lower()
        if not any("injuryreport:"+stamp.strftime(fmt).lower() in header
                   for fmt in ("%m/%d/%Y%I:%M%p","%m/%d/%y%I:%M%p","%m/%d/%Y%-I:%M%p","%m/%d/%y%-I:%M%p")):
            raise ValueError("Report timestamp mismatch")
        for cells in table(doc):
            date, _, match, club, name, status, reason = cells
            if re.fullmatch(r"\d\d/\d\d/\d{4}",date):
                day = str(datetime.strptime(date,"%m/%d/%Y").date())
            if "@" in match:
                game, team = match, None
                if len(match.split("@"))!=2 or not all(x in CODES.values() for x in match.split("@")):
                    raise ValueError("Unexpected matchup")
            cleaned = re.sub("[^a-z0-9]","",club.lower())
            code = next((v for k,v in sorted(CODES.items(),key=lambda pair:-len(pair[0])) if cleaned.endswith(k.lower())),None)
            waiting = "NOTYETSUBMITTED" in "".join(cells).replace(" ","").upper()
            if code:
                team = code
            if not (code or waiting or "," in name):
                continue
            if not day or not game or team not in game.split("@") or (cleaned and not code):
                raise ValueError(f"Invalid club assignment {day} {game} {club}")
            row = dict(team=team, game_date=day, matchup=game)
            if row not in clubs:
                clubs.append(row)
            if waiting:
                if row not in pending:
                    pending.append(row)
            elif "," in name:
                state = status.split()[0].title()
                if state not in ("Out","Questionable","Doubtful","Available","Probable"):
                    raise ValueError("Unrecognized status")
                family, given = name.split(",",1)
                family = normalize_family(family)
                players.setdefault(team,[]).append(dict(name=given.strip()+" "+family,status=state,
                    reason=reason,game_date=day,matchup=game))
    if not clubs or not (players or pending):
        raise ValueError("Empty report")
    return dict(report_url=url,index_url=INDEX,report_as_of_et=stamp.isoformat(),timestamp_verified=True,
                collected_at_utc=CHECK,teams=players,not_submitted=pending,reported_teams=clubs,
                records=sum(map(len,players.values())),pdf_sha256=hashlib.sha256(raw).hexdigest())


def changes(old, new):
    def groups(report, field):
        return {(x["game_date"],x["matchup"],x["team"]) for x in report[field]}
    def statuses(report):
        return {(p["game_date"],p["matchup"],t," ".join(p["name"].split())):p["status"]
                for t,rows in report["teams"].items() for p in rows}
    waiting = groups(new,"not_submitted")
    prior = groups(old,"not_submitted")
    current = groups(new,"reported_teams")-waiting
    for day, match, t in waiting:
        keep = lambda p: (p["game_date"],p["matchup"])==(day,match)
        saved = [p for p in old["teams"].get(t,[]) if keep(p)]
        if saved or t in new["teams"]:
            new["teams"][t] = [p for p in new["teams"].get(t,[]) if not keep(p)]+saved
    before, after = statuses(old), statuses(new)
    events = []
    def add(key, name, a, b):
        events.append(dict(date=key[0],matchup=key[1],team=key[2],name=name,before=a,after=b,
                           timestamp=new["report_as_of_et"]))
    for key in sorted(before.keys()|after.keys()):
        if key[:3] in current and before.get(key)!=after.get(key):
            add(key,key[-1],before.get(key),after.get(key,"Removed"))
    for key in sorted(current & prior):
        add(key,key[2],"Not Yet Submitted","Submitted")
    for key in sorted(waiting & (groups(old,"reported_teams")-prior)):
        add(key,key[2],"Submitted","Not Yet Submitted")
    new["changes"] = (events+old.get("changes",[]))[:250]
    return len(events)


def reports(feed):
    old = feed["report"]
    last = datetime.fromisoformat(old["report_as_of_et"])
    quarter = TODAY.replace(minute=TODAY.minute//15*15,second=0)
    slots = {quarter-timedelta(minutes=15*i) for i in range(5)}
    slots.add(last.astimezone(ET))
    yr = TODAY.year - int(TODAY.month<9)
    for page in (INDEX, f"https://official.nba.com/nba-injury-report-{yr}-{(yr+1)%100:02d}-season/"):
        try:
            names = re.findall(r"Injury-Report_(\d{4}-\d\d-\d\d_\d\d_\d\d[AP]M)\.pdf",read(page).text)
            slots.update(datetime.strptime(n,"%Y-%m-%d_%I_%M%p").replace(tzinfo=ET) for n in names)
        except Exception as exc:
            print("Index unavailable",type(exc).__name__)
    verified = None
    count = 0
    for stamp in sorted(x for x in slots if last<=x<=quarter)[-24:]:
        url = PDF+stamp.strftime("Injury-Report_%Y-%m-%d_%I_%M%p.pdf")
        try:
            raw = read(url).content
            if stamp==last and hashlib.sha256(raw).hexdigest()==old["pdf_sha256"]:
                extract(raw, stamp, url)
                print("Revalidated",stamp)
                verified=stamp
                continue
            report = extract(raw, stamp, url)
            count += changes(feed["report"],report)
            feed["report"] = report
            verified=stamp
            print("Verified",stamp,report["records"])
        except Exception as exc:
            print("Skipped",stamp,type(exc).__name__,str(exc)[:120])
    ok = verified is not None and (verified>last or quarter-last<=timedelta(minutes=45))
    feed["health"] = dict(last_check=CHECK,last_success=CHECK if ok else feed["health"].get("last_success"),
                          changes_detected=count,ok=ok)
    if not ok:
        feed["health"]["error"]="No recent verified PDF. Retaining the last report."


if __name__=="__main__":
    assert normalize_family("Butler III") == normalize_family("ButlerIII") == "Butler III"
    data = json.loads(FILE.read_text())
    reports(data)
    try:
        data["lineups"]=lineups(data["lineups"])
    except Exception as exc:
        print("Keeping previous starting fives",type(exc).__name__)
    if not data.get("schedule_checked") or NOW-datetime.fromisoformat(data["schedule_checked"])>=timedelta(hours=3):
        try:
            data["schedule"]=schedule(data["schedule"])
            data["schedule_checked"]=CHECK
        except Exception as exc:
            print("Keeping previous schedule",type(exc).__name__)
    print(data["health"],data["report"]["report_as_of_et"])
    FILE.write_text(json.dumps(data,separators=(",",":"))+"\n")
