#!/usr/bin/env python3
"""
გაერთიანებული EPG (XMLTV) აწყობა მრავალი ღია წყაროდან.

შედეგი:
  epg_full.xml.gz  — დიდი ერთიანი ბაზა (ყველა არხი ყველა წყაროდან)
  epg.xml.gz       — თუ CHANNELS_URL მითითებულია: მხოლოდ თქვენი საიტის არხები (პატარა, აპებისთვის/საიტისთვის)
                     თუ არ არის მითითებული: epg.xml.gz = სრული ბაზა

წყაროები: epg_sources.txt (თითო ხაზზე ერთი URL, # = კომენტარი). რიგი = პრიორიტეტი:
არხის პროგრამას იღებს პირველი წყარო, სადაც ის არის (დროები არ ირევა).

გარემოს ცვლადები (არასავალდებულო): SOURCES_FILE, CHANNELS_URL (secret), KEEP_PAST_DAYS=3,
KEEP_FUTURE_DAYS=5, DESC_MAX=300 (0 = აღწერის გარეშე), MIN_PROGRAMMES=1000, OUT_FILE, FULL_FILE
"""
import gzip, json, os, re, shutil, sys, tempfile, time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape, quoteattr

UA = "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 Chrome/120 Safari/537.36"
MAX_DOWNLOAD = 2_000_000_000
DL_DEADLINE = 900  # წმ ერთ წყაროზე

PAST = int(os.environ.get("KEEP_PAST_DAYS", "3"))
FUTURE = int(os.environ.get("KEEP_FUTURE_DAYS", "5"))
DESC_MAX = int(os.environ.get("DESC_MAX", "300"))
MIN_PROG = int(os.environ.get("MIN_PROGRAMMES", "1000"))
OUT_FILE = os.environ.get("OUT_FILE", "epg.xml.gz")
FULL_FILE = os.environ.get("FULL_FILE", "epg_full.xml.gz")
SOURCES_FILE = os.environ.get("SOURCES_FILE", "epg_sources.txt")

TS_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?\s*([+-]\d{4})?")


def parse_ts(s):
    m = TS_RE.match((s or "").strip())
    if not m:
        return 0
    y, mo, d, h, mi, se, tz = m.groups()
    try:
        ts = int(datetime(int(y), int(mo), int(d), int(h), int(mi), int(se or 0), tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0
    if tz:
        ts -= (-1 if tz[0] == "-" else 1) * (int(tz[1:3]) * 3600 + int(tz[3:5]) * 60)
    return ts


def fmt_ts(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def download(url, dest):
    if url.startswith("/") or url.startswith("file:"):
        shutil.copyfile(url.replace("file://", ""), dest)
        return
    import requests
    last = None
    for attempt in range(3):
        try:
            t0 = time.time()
            with requests.get(url, stream=True, timeout=(15, 120), headers={"User-Agent": UA}) as r:
                r.raise_for_status()
                size = 0
                with open(dest, "wb") as f:
                    for chunk in r.raw.stream(1 << 20, decode_content=False):
                        size += len(chunk)
                        if size > MAX_DOWNLOAD:
                            raise RuntimeError("ფაილი ძალიან დიდია")
                        if time.time() - t0 > DL_DEADLINE:
                            raise RuntimeError("ჩამოტვირთვა ძალიან ნელია")
                        f.write(chunk)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(str(last))


def open_xml(path):
    with open(path, "rb") as f:
        magic = f.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


def norm(s):
    s = (s or "").lower().strip()
    s = re.sub(r"^[a-z]{2,3}\s*:\s*", "", s)
    s = re.sub(r"\s+(hd|fhd|uhd|4k|sd)$", "", s)
    return re.sub(r"[\W_]+", "", s)


def load_wanted(url, work):
    """საიტის არხების სია (M3U / JSON / ტექსტი) -> (raw id-ები, ნორმალიზებული სახელები)."""
    p = os.path.join(work, "wanted.bin")
    try:
        download(url, p)
    except Exception:
        raise RuntimeError("CHANNELS_URL ვერ ჩაიტვირთა")
    data = open(p, "rb").read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    text = data.decode("utf-8", "ignore")
    os.remove(p)
    cand = set()
    try:
        def walk(o):
            if isinstance(o, str):
                cand.add(o)
            elif isinstance(o, dict):
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(json.loads(text))
    except ValueError:
        for m in re.finditer(r'(?:tvg-id|tvg-name)="([^"]*)"', text):
            cand.add(m.group(1))
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXTINF"):
                cand.add(line.rsplit(",", 1)[-1])
            elif line and not line.startswith("#") and not re.match(r"https?://", line) and len(line) < 100:
                cand.add(line)
    ids = {c.strip().lower() for c in cand if c.strip()}
    names = {norm(c) for c in cand if len(norm(c)) >= 3}
    if not ids:
        raise RuntimeError("CHANNELS_URL-იდან არხი ვერ ამოვიკითხე")
    return ids, names


class Out:
    def __init__(self, work, tag):
        self.chan_path = os.path.join(work, f"{tag}_channels.xml")
        self.prog_path = os.path.join(work, f"{tag}_programmes.xml")
        self.chan = open(self.chan_path, "w", encoding="utf-8")
        self.prog = open(self.prog_path, "w", encoding="utf-8")
        self.n_ch = 0
        self.n_pr = 0

    def close(self):
        self.chan.close()
        self.prog.close()

    def assemble(self, dest):
        self.close()
        tmp = dest + ".part"
        with gzip.open(tmp, "wb", compresslevel=9) as out:
            out.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="televizia-epg">\n'.encode())
            for p in (self.chan_path, self.prog_path):
                with open(p, "rb") as f:
                    shutil.copyfileobj(f, out, 1 << 20)
            out.write(b"</tv>\n")
        os.replace(tmp, dest)


def process_source(idx, url, work, st, lo, hi):
    raw = os.path.join(work, f"src{idx}.bin")
    download(url, raw)
    full, filt, wanted = st["full"], st["filt"], st["wanted"]
    owner, chans, wanted_ids = st["owner"], st["chans"], st["wanted_ids"]
    seen = set()  # დუბლიკატები მხოლოდ ამ წყაროს შიგნით (მეხსიერების დასაზოგად)
    c_new = p_new = 0
    with open_xml(raw) as fh:
        root = None
        for ev, el in ET.iterparse(fh, events=("start", "end")):
            if ev == "start":
                if root is None:
                    root = el
                continue
            tag = el.tag
            if tag == "channel":
                cid = (el.get("id") or "").strip()
                key = cid.lower()
                if cid and key not in chans:
                    chans.add(key)
                    dns = [(d.text or "").strip() for d in el.findall("display-name") if (d.text or "").strip()]
                    icon = el.find("icon")
                    xml = f"<channel id={quoteattr(cid)}>" + "".join(f"<display-name>{escape(n)}</display-name>" for n in dns)
                    if icon is not None and icon.get("src"):
                        xml += f"<icon src={quoteattr(icon.get('src'))}/>"
                    xml += "</channel>\n"
                    full.chan.write(xml)
                    c_new += 1
                    if wanted:
                        ids, names = wanted
                        if key in ids or norm(cid) in names or any(norm(n) in names for n in dns):
                            filt.chan.write(xml)
                            wanted_ids.add(key)
                el.clear()
            elif tag == "programme":
                cid = (el.get("channel") or "").strip()
                key = cid.lower()
                s, e = parse_ts(el.get("start")), parse_ts(el.get("stop"))
                if cid and s and e and e >= lo and s <= hi and owner.setdefault(key, idx) == idx and (key, s) not in seen:
                    t = el.find("title")
                    title = escape((t.text or "").strip()) if t is not None else ""
                    if title:
                        seen.add((key, s))
                        out = f"<programme start=\"{fmt_ts(s)}\" stop=\"{fmt_ts(e)}\" channel={quoteattr(cid)}><title>{title}</title>"
                        d = el.find("desc")
                        if DESC_MAX > 0 and d is not None and (d.text or "").strip():
                            out += f"<desc>{escape((d.text or '').strip()[:DESC_MAX])}</desc>"
                        c = el.find("category")
                        if c is not None and (c.text or "").strip():
                            out += f"<category>{escape(c.text.strip()[:60])}</category>"
                        out += "</programme>\n"
                        full.prog.write(out)
                        p_new += 1
                        if wanted and key in wanted_ids:
                            filt.prog.write(out)
                            filt.n_pr += 1
                el.clear()
            if root is not None and len(root) > 500:
                root.clear()
    os.remove(raw)
    return c_new, p_new


def main():
    if os.environ.get("EPG_SOURCES"):
        lines = os.environ["EPG_SOURCES"].splitlines()
    elif os.path.exists(SOURCES_FILE):
        lines = open(SOURCES_FILE, encoding="utf-8").read().splitlines()
    else:
        print(f"{SOURCES_FILE} ვერ ვიპოვე", file=sys.stderr)
        return 1
    sources = [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]
    if not sources:
        print("წყაროების სია ცარიელია", file=sys.stderr)
        return 1

    now = int(time.time())
    lo, hi = now - PAST * 86400, now + FUTURE * 86400
    work = tempfile.mkdtemp(prefix="epg_")

    wanted = None
    if os.environ.get("CHANNELS_URL"):
        try:
            wanted = load_wanted(os.environ["CHANNELS_URL"], work)
            print(f"საიტის არხების სია ჩაიტვირთა: {len(wanted[0])} id, {len(wanted[1])} სახელი")
        except Exception as e:  # noqa: BLE001
            print(str(e), "— ბილდი გაუქმდა (დიდი ფაილი epg.xml.gz-ად არ გამოქვეყნდება)", file=sys.stderr)
            return 1

    st = {"full": Out(work, "full"), "filt": Out(work, "filt") if wanted else None,
          "wanted": wanted, "owner": {}, "chans": set(), "wanted_ids": set()}
    report, tot_c, tot_p = [], 0, 0
    for i, url in enumerate(sources):
        t0 = time.time()
        try:
            c, p = process_source(i, url, work, st, lo, hi)
            tot_c += c
            tot_p += p
            report.append(f"OK    +{c:>6} არხი +{p:>8} გადაც. {time.time() - t0:4.0f}წმ  {url}")
        except Exception as e:  # noqa: BLE001
            report.append(f"FAIL  {url}  ({str(e)[:100]})")
        print(report[-1], flush=True)

    if tot_p < MIN_PROG:
        print(f"გადაცემები მხოლოდ {tot_p} (<{MIN_PROG}) — ბილდი გაუქმდა, ძველი EPG არ იცვლება", file=sys.stderr)
        return 1

    st["full"].n_pr = tot_p
    if wanted:
        if st["filt"].n_pr < 1:
            print("თქვენი არხებიდან არცერთი არ დაემთხვა — ბილდი გაუქმდა", file=sys.stderr)
            return 1
        st["filt"].assemble(OUT_FILE)
        st["full"].assemble(FULL_FILE)
        files = [(OUT_FILE, f"თქვენი არხები: {len(st['wanted_ids'])}, გადაცემა: {st['filt'].n_pr}"),
                 (FULL_FILE, f"სრული ბაზა: {tot_c} არხი, {tot_p} გადაცემა")]
    else:
        st["full"].assemble(OUT_FILE)
        files = [(OUT_FILE, f"სრული ბაზა: {tot_c} არხი, {tot_p} გადაცემა")]

    summary = [f"{n}: {os.path.getsize(n) / 1048576:.1f} MB — {d}" for n, d in files] + [""] + report
    with open("epg_report.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(summary) + "\n")
    print("\n".join(summary))
    sp = os.environ.get("GITHUB_STEP_SUMMARY")
    if sp:
        with open(sp, "a", encoding="utf-8") as f:
            f.write("### EPG\n```\n" + "\n".join(summary) + "\n```\n")
    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
