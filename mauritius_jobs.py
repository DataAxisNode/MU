#!/usr/bin/env python3
"""Mauritius jobs: careers.mu + LinkedIn guest (+ myjob.mu opt-in) -> WordPress posts.

Env: WP_API (.../mauritius/wp-json/wp/v2), WP_USERNAME, WP_APP_PASSWORD
     DRY_RUN=1 scrapes and prints without posting.
     WP_STATUS=draft|publish (default draft), ENABLE_MYJOB=1, MISTRAL_API_KEY (optional rewrite)
"""
import csv, hashlib, html, json, os, re, time
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
SEEN = os.path.join(HERE, "mauritius_seen.json")
LIVE = os.path.join(HERE, "mauritius_live.json")     # post id -> closing date
FLAGGED = os.path.join(HERE, "mauritius_flagged.csv")
EMPLOYER = os.path.join(HERE, "mauritius_bamboo.json")   # job url -> post id
DRY = os.environ.get("DRY_RUN") == "1"
WP = os.environ.get("WP_API", "").rstrip("/")
AUTH = (os.environ.get("WP_USERNAME", ""), os.environ.get("WP_APP_PASSWORD", ""))
STATUS = os.environ.get("WP_STATUS") or "draft"
MISTRAL = os.environ.get("MISTRAL_API_KEY", "")
MAX_PER_SOURCE = int(os.environ.get("MAX_PER_SOURCE") or "25")
MIN_DESC = 400          # shorter than this is treated as incomplete

BOARDS = {}
# Employers' own BambooHR career pages: subdomain -> company name
BAMBOO = {"thebrandhousemu": "The Brand House Ltd",
          "hangar": "Hangar Worldwide"}
# For employers that put the town where the district should be
DISTRICTS = {"Phoenix": "Plaines Wilhems"}
# myjob.mu's terms bar commercial scraping: enable only with their permission.
if os.environ.get("ENABLE_MYJOB") == "1":
    BOARDS["myjob"] = ("https://myjob.mu/jobs", r"myjob\.mu/job/\d+/[\w-]+$",
                       "main, article")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

http = requests.Session()
http.headers["User-Agent"] = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/130 Safari/537.36")


def get(url):
    for attempt in range(3):
        time.sleep(3 + attempt * 10)
        try:
            r = http.get(url, timeout=30)
        except requests.RequestException as e:
            print("  fetch error:", e)
            continue
        if r.status_code == 200:
            return r.text
        print(f"  HTTP {r.status_code}: {url}")
        if r.status_code != 429:
            break
    return None


def jsonld_job(soup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "", strict=False)
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                ids = {n["@id"]: n for n in items if isinstance(n, dict) and "@id" in n}

                def deref(v, depth=0):
                    if depth > 3:
                        return v
                    if isinstance(v, list):
                        return [deref(x, depth) for x in v]
                    if isinstance(v, dict):
                        v = ids.get(v.get("@id"), v)
                        return {k: deref(x, depth + 1) for k, x in v.items()}
                    return v

                return {k: deref(v) for k, v in item.items()}
    return {}


def clean_html(fragment):
    """Keep only simple formatting tags, with no attributes."""
    soup = BeautifulSoup(fragment or "", "html.parser")
    for t in soup(["script", "style", "iframe", "form", "button", "svg", "img"]):
        t.decompose()
    for t in soup.find_all(True):
        if t.name in ("p", "ul", "ol", "li", "br", "strong", "em", "h2", "h3"):
            t.attrs = {}
        else:
            t.unwrap()
    return str(soup).strip()


def text_of(soup, selector):
    el = soup.select_one(selector)
    return el.get_text(" ", strip=True) if el else ""


def external(url, own_host):
    host = urlparse(url).netloc.lower()
    bad = (own_host, "linkedin.com", "facebook.com", "twitter.com", "x.com",
           "whatsapp.com", "t.me", "wa.me", "google.com", "instagram.com")
    return url.startswith("http") and not any(host == b or host.endswith("." + b) for b in bad)


def page_date(text, label):
    """Read 'Closing 29/01/2027' or 'Posted Dec 30, 2026' from page text."""
    m = re.search(label + r"\s*:?\s*(\d{2}/\d{2}/\d{4}|[A-Z][a-z]{2} \d{1,2}, \d{4})", text)
    for fmt in ("%d/%m/%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(m.group(1), fmt).date().isoformat()
        except (ValueError, AttributeError):
            pass
    return ""


def first_email(text):
    for m in EMAIL.findall(text):
        m = m.rstrip(".")
        if not m.lower().endswith(("@careers.mu", "@myjob.mu")):   # the boards' own
            return m
    return ""


def find_apply(soup, description, host):
    """Return an email or external URL, or '' when there is none."""
    code = soup.select_one("code#applyUrl")            # LinkedIn offsite apply
    if code:
        raw = code.decode_contents().replace("<!--", "").replace("-->", "").strip(' "\n')
        url = html.unescape(raw)
        url = parse_qs(urlparse(url).query).get("url", [url])[0]
        if external(unquote(url), "linkedin.com"):
            return unquote(url)
    if "linkedin" not in host:
        for a in soup.find_all("a", href=True):
            if "apply" in a.get_text(" ").lower() and external(a["href"], host):
                return a["href"]
    return first_email(BeautifulSoup(description, "html.parser").get_text(" "))


def parse_job(url, page, desc_selector):
    soup = BeautifulSoup(page, "html.parser")
    ld = jsonld_job(soup)
    org = ld.get("hiringOrganization") or {}
    loc = ld.get("jobLocation") or {}
    places = loc if isinstance(loc, list) else [loc]
    addrs = [p["address"] for p in places
             if isinstance(p, dict) and isinstance(p.get("address"), dict)]
    abroad = bool(addrs) and all(str(a.get("addressCountry") or "MU").upper()
                                 not in ("MU", "MAURITIUS") for a in addrs)
    towns = [str(a.get("addressLocality") or a.get("addressRegion") or "") for a in addrs]
    desc_el = soup.select_one(desc_selector)
    desc = ld.get("description") or (desc_el.decode_contents() if desc_el else "")
    desc = clean_html(html.unescape(desc))
    if "myjob.mu" in url:      # keep only the text between these two headings
        part = re.search(r">\s*Job description\s*</h2>(.*?)<h2[^>]*>\s*Apply for this job",
                         page, re.S | re.I)
        if part:
            desc = clean_html(part.group(1))
    title = ld.get("title") or text_of(soup, "h1, h2.top-card-layout__title")
    company = (org.get("name") if isinstance(org, dict) else org) or \
        text_of(soup, "a.topcard__org-name-link") or \
        text_of(soup, 'h1 ~ * a[href*="/employer/"], h1 ~ * a[href*="/companies/"]')
    if not company and " at " in text_of(soup, "h1"):
        company = text_of(soup, "h1").rsplit(" at ", 1)[1]
    if re.search("anonymous|confidential|reputable|^careers[.]mu$", str(company), re.I):
        company = ""
    towns = towns or [text_of(soup, "span.topcard__flavor--bullet").split(",")[0]
                      or text_of(soup, 'h1 ~ * a[href*="/job-location/"]')]
    towns = [t.strip() for t in towns if t.strip().lower() not in ("", "mauritius")]
    towns = list(dict.fromkeys(towns))
    words = soup.get_text(" ", strip=True)
    return {
        "title": html.unescape(title).strip().removesuffix(" at " + html.unescape(company or "").strip()),
        "company": html.unescape(company or "").strip(),
        "city": ", ".join(towns), "towns": towns, "abroad": abroad,
        "desc": desc,
        "posted": str(ld.get("datePosted") or "")[:10] or page_date(words, "Posted")
                  or date.today().isoformat(),
        "expires": str(ld.get("validThrough") or "")[:10] or page_date(words, "Closing"),
        "type": ld.get("employmentType") or "",
        "apply": find_apply(soup, desc, urlparse(url).netloc.replace("www.", "")),
        "url": url,
    }


def board_urls(start, pattern):
    page = get(start)
    if not page:
        return []
    links = (urljoin(start, a["href"]).split("?")[0]
             for a in BeautifulSoup(page, "html.parser").find_all("a", href=True))
    return list(dict.fromkeys(u for u in links if re.search(pattern, u)))


def linkedin_urls():
    ids = []
    for start in range(0, 100, 25):
        page = get("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/"
                   f"search?location=Mauritius&f_TPR=r604800&start={start}")
        if not page:
            break
        found = re.findall(r"urn:li:jobPosting:(\d+)", page)
        if not found:
            break
        ids += found
    return [f"https://www.linkedin.com/jobs/view/{i}" for i in dict.fromkeys(ids)]


def rewrite(desc):
    r = requests.post("https://api.mistral.ai/v1/chat/completions", timeout=90,
                      headers={"Authorization": f"Bearer {MISTRAL}"},
                      json={"model": "mistral-small-latest", "messages": [{"role": "user", "content":
                            "Rewrite this job description in original wording, same language. Keep every "
                            "fact, requirement, email and figure, and add nothing. Return only HTML "
                            "using p, ul, li, strong and h3.\n\n" + desc}]})
    r.raise_for_status()
    text = r.json()["choices"][0]["message"]["content"]
    return clean_html(re.sub(r"^```\w*|```$", "", text.strip()))


def schema(job):
    data = {
        "@context": "https://schema.org/", "@type": "JobPosting",
        "title": job["title"], "description": job["desc"], "datePosted": job["posted"],
        "hiringOrganization": {"@type": "Organization", "name": job["company"]},
        "jobLocation": [{"@type": "Place", "address": {
            "@type": "PostalAddress", "addressCountry": "MU",
            **({"addressLocality": t} if t else {})}} for t in job["towns"] or [""]],
        "directApply": False,
    }
    if job["expires"]:
        data["validThrough"] = job["expires"] + "T23:59:59+04:00"
    if job["type"]:
        data["employmentType"] = job["type"]
    return data


def tag_ids(towns):
    ids = []
    for town in towns:
        r = requests.post(f"{WP}/tags", auth=AUTH, timeout=30, json={"name": town})
        data = r.json()
        tag = data.get("id") or (data.get("data") or {}).get("term_id")
        if tag:
            ids.append(tag)
    return ids


def category_id(name, parent=0):
    """Find a category by name under a parent, or create it."""
    r = requests.get(f"{WP}/categories", auth=AUTH, timeout=30,
                     params={"parent": parent, "per_page": 100})
    r.raise_for_status()
    for c in r.json():
        if html.unescape(c["name"]).lower() == name.lower():
            return c["id"]
    r = requests.post(f"{WP}/categories", auth=AUTH, timeout=30,
                      json={"name": name, "parent": parent})
    data = r.json()
    found = data.get("id") or (data.get("data") or {}).get("term_id")
    if not found:
        r.raise_for_status()
    return found


def category_ids(district):
    jobs = category_id("Jobs")
    return [jobs, category_id(district or "Mauritius", jobs)]


def save(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=0)


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def post(job, key, live):
    slug = re.sub(r"[^a-z0-9]+", "-", job["title"].lower()).strip("-")[:60] + "-" + key[:8]
    if DRY:
        print("  DRY:", job["title"], "|", job["company"], "|", job["apply"])
        return
    r = requests.get(f"{WP}/posts", params={"slug": slug, "status": "publish,draft"},
                     auth=AUTH, timeout=30)
    r.raise_for_status()
    if r.json():
        return r.json()[0]["id"]
    if MISTRAL:
        job["desc"] = rewrite(job["desc"])
    a = job["apply"]
    href = a if a.startswith("http") else "mailto:" + a
    where = ", ".join(x for x in (job["company"], job["city"], "Mauritius") if x)
    body = (f"<p><strong>{html.escape(where)}</strong></p>{job['desc']}"
            f'<h2>How to apply</h2><p><a href="{html.escape(href)}" rel="nofollow noopener">'
            f"{html.escape(a)}</a></p>")
    r = requests.post(f"{WP}/posts", auth=AUTH, timeout=60, json={
        "title": job["title"], "slug": slug, "tags": tag_ids(job["towns"]), "content": body,
        "categories": category_ids(job.get("district")),
        "status": STATUS, "meta": {"_jk_jobposting": json.dumps(schema(job))}})
    r.raise_for_status()
    made = r.json()
    if not made.get("meta", {}).get("_jk_jobposting"):
        requests.delete(f"{WP}/posts/{made['id']}", params={"force": "true"}, auth=AUTH, timeout=30)
        raise SystemExit("Job markup not saved: check mu-plugins/kenya-jobposting.php covers this site")
    if job["expires"]:
        live[str(made["id"])] = job["expires"]
        save(LIVE, live)
    print(f"  {STATUS}:", made["link"])
    return made["id"]


def expire(live):
    """Trash posts past their closing date."""
    for pid, ends in list(live.items()):
        if ends < date.today().isoformat():
            r = requests.delete(f"{WP}/posts/{pid}", auth=AUTH, timeout=30)
            if r.status_code in (200, 404, 410):
                del live[pid]
                save(LIVE, live)
                print("expired post", pid)


def flag(job, reason):
    new = not os.path.exists(FLAGGED)
    with open(FLAGGED, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "reason", "title", "company", "url"])
        w.writerow([date.today(), reason, job["title"], job["company"], job["url"]])


def bamboo(sub, company, seen, live, posted):
    """Post an employer's open jobs; trash the ones it has taken down."""
    base = f"https://{sub}.bamboohr.com/careers"
    page = get(f"{base}/list")
    if not page:
        return
    try:
        listed = {f"{base}/{j['id']}": j["id"] for j in json.loads(page)["result"]}
    except (ValueError, KeyError, TypeError) as e:
        print(f"  bad list from {sub}: {e}")
        return
    print(f"{company}: {len(listed)} open")
    for url, pid in list(posted.items()):
        if url.startswith(base + "/") and url not in listed and not DRY:
            r = requests.delete(f"{WP}/posts/{pid}", auth=AUTH, timeout=30)
            if r.status_code in (200, 404, 410):
                del posted[url]
                seen.pop(hashlib.sha1(url.encode()).hexdigest(), None)
                save(EMPLOYER, posted)
                print("  closed:", url)
    for url, job_id in listed.items():
        key = hashlib.sha1(url.encode()).hexdigest()
        fix = os.environ.get("FIX_CATEGORIES") == "1" and url in posted and not DRY
        if key in seen and not fix:
            continue
        try:
            detail = get(f"{base}/{job_id}/detail")
            if not detail:
                continue
            o = json.loads(detail)["result"]["jobOpening"]
            loc = o.get("location") or {}
            city = (loc.get("city") or "").strip()
            state = (loc.get("state") or "").strip()
            country = (loc.get("addressCountry") or "").strip()
            local = "Mauritius" in (country, city) and country in ("", "Mauritius")
            # Hangar files the country under "city" and the town under "state"
            town = state if city == "Mauritius" else city
            district = DISTRICTS.get(town) or state
            if fix:
                r = requests.post(f"{WP}/posts/{posted[url]}", auth=AUTH, timeout=60,
                                  json={"categories": category_ids(district)})
                r.raise_for_status()
                print("  recategorised:", posted[url], district)
                continue
            if not local or o["jobOpeningName"].lower().startswith("general application"):
                if not DRY:        # remember it, so it is not fetched again
                    seen[key] = ""
                    save(SEEN, seen)
                continue
            towns = [town] if town and town.lower() != "mauritius" else []
            kind = str(o.get("employmentStatusLabel") or "").lower()
            job = {"title": o["jobOpeningName"].strip(), "company": company,
                   "city": town if towns else "", "towns": towns,
                   "desc": clean_html(o.get("description")),
                   "posted": o.get("datePosted") or date.today().isoformat(),
                   "expires": "",          # open until the employer removes it
                   "type": "PART_TIME" if "part" in kind else "FULL_TIME" if "full" in kind else "",
                   "apply": o.get("jobOpeningShareUrl") or url, "url": url,
                   "district": district}
            if len(job["desc"]) < MIN_DESC:
                flag(job, "incomplete description")
                continue
            made = post(job, key, live)
            if not DRY:
                seen[key] = f"{job['title']}|{company}|{job['city']}".lower()
                save(SEEN, seen)
                posted[url] = made
                save(EMPLOYER, posted)
        except (requests.RequestException, ValueError, KeyError, AttributeError) as e:
            print(f"  failed {url}: {e}")


def main():
    if not DRY and not (WP and all(AUTH)):
        raise SystemExit("Set WP_API, WP_USERNAME and WP_APP_PASSWORD")
    seen, live = load(SEEN), load(LIVE)
    if not DRY:
        expire(live)
    posted = load(EMPLOYER)
    for subdomain, company in BAMBOO.items():
        bamboo(subdomain, company, seen, live, posted)
    sources = [(n, board_urls(s, p), sel) for n, (s, p, sel) in BOARDS.items()]
    sources.append(("linkedin", linkedin_urls(),
                    "div.show-more-less-html__markup, div.description__text"))
    for name, urls, selector in sources:
        fresh = [u for u in urls if hashlib.sha1(u.encode()).hexdigest() not in seen]
        print(f"{name}: {len(urls)} found, {len(fresh)} new")
        for url in fresh[:MAX_PER_SOURCE]:
            key = hashlib.sha1(url.encode()).hexdigest()
            page = get(url)
            if not page:
                continue
            try:
                job = parse_job(url, page, selector)
                reason = ("outside Mauritius" if job["abroad"] else
                          "no title or company" if not (job["title"] and job["company"]) else
                          "incomplete description" if len(job["desc"]) < MIN_DESC else
                          "no public apply method" if not job["apply"] else
                          "expired" if job["expires"] and job["expires"] < date.today().isoformat()
                          else "")
                job["expires"] = job["expires"] or (date.today() + timedelta(days=30)).isoformat()
                same = f"{job['title']}|{job['company']}|{job['city']}".lower()
                if reason:
                    flag(job, reason)
                elif same in seen.values():
                    pass                           # same job on another site
                else:
                    post(job, key, live)
                if not DRY:
                    seen[key] = same if not reason else ""
                    save(SEEN, seen)
            except (requests.RequestException, ValueError, KeyError, AttributeError) as e:
                print(f"  failed {url}: {e}")


if __name__ == "__main__":
    main()
