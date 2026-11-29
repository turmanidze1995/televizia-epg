#!/usr/bin/env python3
"""
TELEVIZIA.STORE — პატარა EPG-ის მწარმოებელი (GitHub Actions-ზე მუშაობს, ჰოსტინგი არ იტვირთება).

1) საიტიდან იღებს არხების სიას (tvg-id + სახელის ვარიანტები) — CHANNELS_URL
2) დიდ გარე XMLTV-ებს (EPG_SOURCES) ნაკადად კითხულობს (დისკზე/RAM-ში მთლიანად არ ინახავს)
3) ტოვებს მხოლოდ საიტის არხებს და მხოლოდ საჭირო დროს (−3 დღე … +2 დღე), აღწერა მაქს. 160 სიმბოლო
4) წერს ერთ პატარა epg.xml.gz-ს
თუ რამე ჩავარდა (ცარიელი შედეგი) — გამოდის შეცდომით და ძველი გამოქვეყნებული ფაილი უცვლელი რჩება.
"""
import calendar, gzip, json, os, re, sys, time, zlib, urllib3
import xml.etree.ElementTree as ET
import requests

urllib3.disable_warnings()
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
BACK_S = int(os.environ.get("BACK_H", "72")) * 3600
AHEAD_S = int(os.environ.get("AHEAD_H", "48")) * 3600
OUT = os.environ.get("OUT", "epg.xml.gz")
MIN_PROG = int(os.environ.get("MIN_PROG", "50"))
DEFAULT_SRC = "http://epg.team/tvteam.xml.7.2"

RE_PREFIX = re.compile(r"^[a-z]{2,3}\s*:\s*", re.I)
RE_QUAL = re.compile(r"\s+(hd|fhd|uhd|4k|sd)$", re.I)
RE_NON = re.compile(r"[\W_]+", re.U)
RE_CTRL = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F]")
RE_TIME = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?\s*([+-]\d{4})?")


def variants(name):
    a = RE_PREFIX.sub("", (name or "").strip().lower()).strip()
    if not a:
        return []
    b = RE_QUAL.sub("", a).strip()
    c = RE_NON.sub("", b)
    out = []
    for x in (a, b, c):
        if x and x not in out:
            out.append(x)
    return out


def xtime(s):
    m = RE_TIME.match((s or "").strip())
    if not m:
        return 0
    y, mo, d, h, mi, se, tz = m.groups()
    ts = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(se or 0)))
    if tz:
        sign = -1 if tz[0] == "-" else 1
        ts -= sign * (int(tz[1:3]) * 3600 + int(tz[3:5]) * 60)
    return ts


def esc(s):
    s = RE_CTRL.sub("", s or "")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def chunks(url):
    """ჩამოტვირთვა ნაწილებად (1MB); .gz-ს მყისიერად ვშლით — მთლიანი ფაილი არსად ინახება"""
    r = requests.get(url, headers=UA, stream=True, timeout=(20, 120), verify=False)
    r.raise_for_status()
    dec = None
    first = True
    try:
        for part in r.iter_content(chunk_size=1 << 20):
            if not part:
                continue
            if first:
                first = False
                if part[:2] == b"\x1f\x8b":
                    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            yield dec.decompress(part) if dec else part
        if dec:
            tail = dec.flush()
            if tail:
                yield tail
    finally:
        r.close()


def process(url, want_ids, want_names, found, now, progs, chans):
    lo, hi = now - BACK_S, now + AHEAD_S
    keep = set()
    root = None
    n_prog = 0
    parser = ET.XMLPullParser(events=("start", "end"))

    def handle():
        nonlocal root, n_prog
        for ev, el in parser.read_events():
            if ev == "start":
                if root is None:
                    root = el
                continue
            tag = el.tag
            if tag == "channel":
                cid = (el.get("id") or "").strip().lower()
                dns = [(d.text or "").strip() for d in el.findall("display-name")]
                hit = cid in want_ids or any(v in want_names for d in dns for v in variants(d))
                if hit and cid and cid not in found:
                    keep.add(cid)
                    found.add(cid)
                    chans[cid] = ((el.get("id") or "").strip(), dns)
                root.clear()
            elif tag == "programme":
                cid = (el.get("channel") or "").strip().lower()
                if cid in keep:
                    s, e = xtime(el.get("start")), xtime(el.get("stop"))
                    if s and e and e >= lo and s <= hi:
                        t = el.find("title")
                        d = el.find("desc")
                        progs.setdefault(cid, []).append(
                            (s, e, (t.text or "").strip() if t is not None else "",
                             ((d.text or "").strip()[:160]) if d is not None else ""))
                        n_prog += 1
                root.clear()

    for data in chunks(url):
        parser.feed(data)
        handle()
    parser.close()
    handle()
    return len(keep), n_prog


def main():
    ch_url = os.environ.get("CHANNELS_URL", "").strip()
    if not ch_url:
        sys.exit("CHANNELS_URL (secret EPG_CHANNELS_URL) არ არის მითითებული")
    r = requests.get(ch_url, headers=UA, timeout=180)
    r.raise_for_status()
    j = r.json()
    want_ids = {str(x).lower() for x in j.get("ids", [])}
    want_names = {str(x) for x in j.get("names", [])}
    print(f"საიტის არხები: {len(want_ids)} tvg-id, {len(want_names)} სახელის ვარიანტი")
    if not want_ids and not want_names:
        sys.exit("არხების სია ცარიელია")

    srcs = [u.strip() for u in re.split(r"[\s,]+", os.environ.get("EPG_SOURCES", "") or DEFAULT_SRC) if u.strip()]
    for u in j.get("sources", []):          # საიტზე playlist-ებში მითითებული EPG წყაროები — ავტომატურად ემატება
        u = str(u).strip()
        if u.startswith("http") and u not in srcs and "televizia-epg" not in u:
            srcs.append(u)
    print(f"წყაროები: {len(srcs)}")
    now = int(time.time())
    found, progs, chans = set(), {}, {}
    ok_any = False
    for u in srcs:
        t0 = time.time()
        try:
            nc, npg = process(u, want_ids, want_names, found, now, progs, chans)
            ok_any = True
            print(f"OK   {u}: +{nc} არხი, +{npg} გადაცემა ({time.time() - t0:.0f} წმ)")
        except Exception as ex:   # ერთი წყაროს ჩავარდნა სხვებს არ აჩერებს (ნაწილობრივი შედეგიც გვარგა)
            print(f"FAIL {u}: {type(ex).__name__}: {ex}")
    total = sum(len(v) for v in progs.values())
    if not ok_any or total < MIN_PROG:
        sys.exit(f"შედეგი ძალიან მცირეა ({total} გადაცემა) — ფაილი არ იცვლება")

    with gzip.open(OUT, "wt", encoding="utf-8", compresslevel=9) as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="televizia.store epg-build">\n')
        for cid, (orig, dns) in chans.items():
            if cid not in progs:
                continue
            f.write(f'<channel id="{esc(orig)}">' + "".join(f"<display-name>{esc(d)}</display-name>" for d in dns if d) + "</channel>\n")
        for cid, lst in progs.items():
            orig = chans[cid][0]
            for s, e, t, d in sorted(lst):
                f.write(f'<programme start="{time.strftime("%Y%m%d%H%M%S", time.gmtime(s))} +0000" '
                        f'stop="{time.strftime("%Y%m%d%H%M%S", time.gmtime(e))} +0000" channel="{esc(orig)}">'
                        f'<title>{esc(t)}</title>' + (f"<desc>{esc(d)}</desc>" if d else "") + "</programme>\n")
        f.write("</tv>\n")
    print(f"მზადაა: {OUT}, {os.path.getsize(OUT) / 1024:.0f} KB, {len(progs)} არხი, {total} გადაცემა")


if __name__ == "__main__":
    main()
