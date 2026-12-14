#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Televizia — ერთიანი EPG-ის აგება (GitHub Actions-ისთვის).

რას აკეთებს:
  1) იღებს ბევრ საჯარო XMLTV წყაროს (პრიორიტეტის მიხედვით);
  2) ტოვებს მხოლოდ იმ არხებს, რომლებიც თქვენს საიტზეა (CHANNELS_URL = api/epg_channels.php?key=...),
     ამიტომ ფაილი პატარა რჩება;
  3) ერთი არხისთვის მოქმედებს "პირველი წყარო იმარჯვებს" — დუბლიკატები არ იქმნება;
  4) ერთი წყაროს შეცდომა დანარჩენს არ აფერხებს;
  5) წერს epg.xml.gz-ს (workflow მას Release "EPG"-ზე ტვირთავს).

გარემოს ცვლადები (ყველა არასავალდებულოა):
  CHANNELS_URL      საიტის არხების სია (secret). თუ არ არის — იღებს ყველა არხს მხოლოდ EPG_SOURCES-იდან.
  EPG_SOURCES       თქვენი წყაროები, თითო ხაზზე (მაღალი პრიორიტეტი). # ხაზი იგნორირდება.
  EPG_NO_DEFAULTS   =1 — sources.txt-ის წყაროები არ გამოიყენოს (მხოლოდ EPG_SOURCES + საიტის წყაროები).
  EPG_SOURCES_FILE  წყაროების ფაილი (ნაგულისხმევი: sources.txt სკრიპტის გვერდით).
  EPG_REPORT        ანგარიშის ფაილი (ნაგულისხმევი report.txt).
  EPG_DAYS          რამდენი დღით წინ შეინახოს პროგრამა (ნაგულისხმევი 4).
  EPG_PAST_H        რამდენი საათის წინანდელი პროგრამა შეინახოს (ნაგულისხმევი 6).
  EPG_MAX_SRC_MB    ერთი წყაროს მაქს. ზომა ჩამოტვირთვისას (ნაგულისხმევი 1500).
  EPG_ALLOW_UNFILTERED  =1 — არხების სიის გარეშეც ააგოს (ფაილი დიდი იქნება).
  EPG_OUT           გამოსავალი ფაილი (ნაგულისხმევი epg.xml.gz).
"""
import gzip
import os
import re
import shutil
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

UA = {"User-Agent": "Mozilla/5.0 (TeleviziaEPG; +github-actions)"}

E = os.environ.get
OUT = E("EPG_OUT", "epg.xml.gz")
DAYS = float(E("EPG_DAYS", "4") or 4)
PAST_H = float(E("EPG_PAST_H", "6") or 6)
MAX_SRC = int(float(E("EPG_MAX_SRC_MB", "1500") or 1500) * 1024 * 1024)

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES_FILE = E("EPG_SOURCES_FILE", os.path.join(HERE, "sources.txt"))
REPORT = E("EPG_REPORT", "report.txt")

# თუ sources.txt ვერ მოიძებნა — მინიმალური ჩაშენებული სია
FALLBACK_SOURCES = [
    "https://epg.it999.ru/epg.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_TR1.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_DE1.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_UK1.xml.gz",
]


def read_list(text):
    out = []
    for line in text.splitlines():
        line = line.split(" #")[0].strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def load_file_sources():
    try:
        with open(SOURCES_FILE, encoding="utf-8") as f:
            return read_list(f.read())
    except OSError:
        return list(FALLBACK_SOURCES)


def log(*a):
    print(*a, flush=True)


# ── არხის სახელების ნორმალიზაცია (იგივე წესი, რაც საიტზეა: wepg_variants) ─────────────
def norm(n):
    n = (n or "").strip().lower()
    return re.sub(r"^[a-z]{2,3}\s*:\s*", "", n).strip()


def variants(n):
    a = norm(n)
    if not a:
        return set()
    b = re.sub(r"\s+(hd|fhd|uhd|4k|sd)$", "", a, flags=re.I).strip()
    c = re.sub(r"[\W_]+", "", b)
    return {x for x in (a, b, c) if x}


_TIME = re.compile(r"(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?\s*([+-]\d{4})?")


def xt(s):
    m = _TIME.match((s or "").strip())
    if not m:
        return None
    y, mo, d, h, mi, se, tz = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(se or 0), tzinfo=timezone.utc)
    except ValueError:
        return None
    if tz:
        off = (int(tz[1:3]) * 60 + int(tz[3:5])) * (1 if tz[0] == "+" else -1)
        dt -= timedelta(minutes=off)
    return dt


# ── არხების სია საიტიდან ───────────────────────────────────────────────────────────
CACHE_FILE = E("EPG_CHANNELS_CACHE", "channels.json")


def _parse_channels(j):
    ids = {str(x).lower() for x in j.get("ids", [])}
    names = {str(x) for x in j.get("names", [])}
    srcs = [str(x) for x in j.get("sources", []) if str(x).startswith("http")]
    return ids, names, srcs


def load_wanted():
    """არხების სია საიტიდან. თუ საიტი ვერ პასუხობს — ბოლოს წარმატებული სია Release-იდან (channels.json)."""
    url = (E("CHANNELS_URL") or "").strip()
    j = None
    if url:
        try:
            r = requests.get(url, timeout=60, headers=UA)
            if r.status_code != 200:
                log("⚠ არხების სია: საიტმა HTTP %s დააბრუნა" % r.status_code)
                if r.status_code == 403:
                    log("   (403 = არასწორი გასაღები ან Cloudflare აჩერებს GitHub-ის მოთხოვნას)")
                elif r.status_code >= 500:
                    log("   (5xx = საიტზე PHP შეცდომა ან Cloudflare-ის SSL შეცდომა)")
            else:
                j = r.json()
                try:
                    with open(CACHE_FILE, "w", encoding="utf-8") as f:
                        import json as _json
                        _json.dump(j, f, ensure_ascii=False)
                except OSError:
                    pass
        except Exception as e:  # URL-ს არ ვბეჭდავთ (შეიცავს გასაღებს)
            log("⚠ არხების სია ვერ ჩამოიტვირთა (%s)" % type(e).__name__)
    else:
        log("⚠ CHANNELS_URL არ არის მითითებული")

    if j is None:                                   # ვცდით ბოლო წარმატებულ სიას
        repo = E("GITHUB_REPOSITORY", "")
        if repo:
            try:
                r = requests.get("https://github.com/%s/releases/download/epg/channels.json" % repo, timeout=60, headers=UA)
                if r.status_code == 200:
                    j = r.json()
                    log("ℹ გამოყენებულია ბოლო წარმატებული არხების სია (Release-იდან)")
            except Exception:
                pass
    if j is None:
        log("⚠ არხების სია არ არის — ფილტრი გამორთულია")
        return None, None, []
    ids, names, srcs = _parse_channels(j)
    log("არხების სია: %d id, %d სახელის ვარიანტი, %d წყარო საიტიდან" % (len(ids), len(names), len(srcs)))
    if not ids and not names:
        log("⚠ სია ცარიელია — ფილტრი გამორთულია")
        return None, None, srcs
    return ids, names, srcs


# ── ჩამოტვირთვა ───────────────────────────────────────────────────────────────────
def fetch(url, dest):
    if not re.match(r"^https?://", url, re.I):      # ლოკალური ფაილი (ტესტისთვის)
        try:
            shutil.copyfile(url, dest)
            return True
        except OSError:
            return False
    for attempt in range(3):
        try:
            with requests.get(url, stream=True, timeout=(15, 120), headers=UA) as r:
                r.raise_for_status()
                total = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        total += len(chunk)
                        if total > MAX_SRC:
                            raise RuntimeError("ძალიან დიდი ფაილი")
                        f.write(chunk)
            return True
        except Exception as e:
            if isinstance(e, RuntimeError):          # ზომის ლიმიტი — განმეორებას აზრი არ აქვს
                log("   ✗ %s (ლიმიტი %d MB; გაზარდეთ EPG_MAX_SRC_MB)" % (e, MAX_SRC // 1048576))
                return False
            log("   ცდა %d ვერ შედგა: %s" % (attempt + 1, type(e).__name__))
            time.sleep(3 * (attempt + 1))
    return False


def open_any(path):
    with open(path, "rb") as f:
        magic = f.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


def short(url):
    return re.sub(r"^https?://", "", url)[:70]


# ── ერთი წყაროს დამუშავება ────────────────────────────────────────────────────────
def process(path, wanted_ids, wanted_names, cov_ids, cov_names, chan_out, prog_f, lo, hi):
    accepted = set()
    new_ids, new_names = set(), set()
    n_ch = n_pr = seen = 0
    root = None
    try:
        with open_any(path) as fh:
            for ev, el in ET.iterparse(fh, events=("start", "end")):
                if ev == "start":
                    if root is None:
                        root = el
                    continue
                tag = el.tag
                if tag == "channel":
                    cid = el.get("id") or ""
                    low = cid.lower()
                    vs = set()
                    for d in el.findall("display-name"):
                        vs |= variants(d.text or "")
                    ok = wanted_ids is None or low in wanted_ids or bool(vs & wanted_names)
                    if ok and (low in cov_ids or (vs & cov_names)):
                        ok = False                       # უკვე აქვს უფრო მაღალი პრიორიტეტის წყაროს
                    if ok and cid:
                        accepted.add(cid)
                        chan_out.append(ET.tostring(el, encoding="unicode").strip())
                        new_ids.add(low)
                        new_names |= vs
                        n_ch += 1
                    el.clear()
                elif tag == "programme":
                    if el.get("channel") in accepted:
                        st, sp = xt(el.get("start")), xt(el.get("stop"))
                        if not ((sp and sp < lo) or (st and st > hi)):
                            prog_f.write(ET.tostring(el, encoding="unicode").strip() + "\n")
                            n_pr += 1
                    el.clear()
                    seen += 1
                    if seen % 5000 == 0 and root is not None:
                        root.clear()
    except (EOFError, OSError, ET.ParseError) as e:
        log("   ⚠ ფაილი ბოლომდე ვერ წაიკითხა (%s) — რაც წაიკითხა, ის რჩება" % type(e).__name__)
    cov_ids |= new_ids
    cov_names |= new_names
    return n_ch, n_pr


def main():
    wanted_ids, wanted_names, site_srcs = load_wanted()

    user = read_list(E("EPG_SOURCES") or "")
    if wanted_ids is None and E("EPG_ALLOW_UNFILTERED") != "1":
        log("✗ არხების სია არ არის — არაფილტრული ფაილი უზარმაზარი იქნებოდა, ამიტომ ძველი EPG რჩება უცვლელი.")
        log("  გამოასწორეთ საიტის api/epg_channels.php (HTTP 200 + JSON) ან დროებით დააყენეთ EPG_ALLOW_UNFILTERED=1")
        return 1
    sources = user + site_srcs
    if E("EPG_NO_DEFAULTS") != "1" and wanted_ids is not None:
        sources += load_file_sources()
    elif wanted_ids is None:
        log("sources.txt-ის წყაროები გამოტოვებულია (არხების ფილტრის გარეშე ფაილი უზარმაზარი გახდებოდა)")
    seen_u, ordered = set(), []
    for s in sources:
        if s not in seen_u:
            seen_u.add(s)
            ordered.append(s)
    log("წყაროები: %d" % len(ordered))

    now = datetime.now(timezone.utc)
    lo, hi = now - timedelta(hours=PAST_H), now + timedelta(days=DAYS)

    tmp = tempfile.mkdtemp(prefix="epg_")
    prog_path = os.path.join(tmp, "prog.xml")
    chan_out, cov_ids, cov_names = [], set(), set()
    tot_ch = tot_pr = ok_src = 0
    report = []
    try:
        with open(prog_path, "w", encoding="utf-8") as prog_f:
            for i, url in enumerate(ordered, 1):
                log("[%d/%d] %s" % (i, len(ordered), short(url)))
                dest = os.path.join(tmp, "src_%d.bin" % i)
                if not fetch(url, dest):
                    log("   ✗ ვერ ჩამოიტვირთა — გამოტოვებულია")
                    report.append("FAIL  %s" % short(url))
                    continue
                t0 = time.time()
                n_ch, n_pr = process(dest, wanted_ids, wanted_names, cov_ids, cov_names, chan_out, prog_f, lo, hi)
                try:
                    os.remove(dest)
                except OSError:
                    pass
                log("   ✓ ახალი არხი: %d, პროგრამა: %d (%.0f წმ)" % (n_ch, n_pr, time.time() - t0))
                report.append("%-4s  %5d არხი %8d პროგრამა  %s" % ("OK" if (n_ch or n_pr) else "0", n_ch, n_pr, short(url)))
                if n_ch or n_pr:
                    ok_src += 1
                tot_ch += n_ch
                tot_pr += n_pr

        if tot_ch == 0 or tot_pr == 0:
            log("✗ შედეგი ცარიელია — ფაილი არ იცვლება")
            return 1

        with gzip.open(OUT, "wb", compresslevel=6) as out:
            out.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="televizia-epg">\n')
            for c in chan_out:
                out.write(c.encode("utf-8") + b"\n")
            with open(prog_path, "rb") as pf:
                shutil.copyfileobj(pf, out, 1 << 20)
            out.write(b"</tv>\n")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    try:
        with open(REPORT, "w", encoding="utf-8") as rf:
            rf.write("დრო (UTC): %s\n" % now.strftime("%Y-%m-%d %H:%M"))
            rf.write("OK = წყარომ დაამატა; 0 = ჩამოიტვირთა, მაგრამ ახალი არხი არ ჰქონდა (უკვე დაფარულია/არ ემთხვევა); FAIL = ვერ ჩამოიტვირთა\n\n")
            rf.write("\n".join(report) + "\n")
    except OSError:
        pass
    mb = os.path.getsize(OUT) / 1048576
    log("\nდასრულდა: %d არხი, %d პროგრამა, %d სამუშაო წყარო → %s (%.1f MB)" % (tot_ch, tot_pr, ok_src, OUT, mb))
    return 0


if __name__ == "__main__":
    sys.exit(main())
