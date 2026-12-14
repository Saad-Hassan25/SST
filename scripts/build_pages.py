"""Build Prompter's static content pages and shared site files into docs/.

GitHub Pages serves docs/ as-is, so this script runs locally before committing:

    python scripts/build_pages.py          # write the files
    python scripts/build_pages.py --check  # exit 1 if docs/ is out of date

It keeps site-wide settings in one place:
  * ADSENSE_CLIENT below is the only copy of the AdSense publisher ID. It is written
    into every generated page, into the marked blocks of the hand-written pages
    (index.html, all-tools.html, tools/index.html, download.html) and into ads.txt.
  * The Google Analytics Measurement ID lives in docs/site/analytics.js, which every
    public page includes.

Page bodies are HTML fragments in site-src/. The media downloader (download.html) is
deliberately excluded from AdSense and from the sitemap; see ADS_ON below.
"""
import html
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
SRC = ROOT / "site-src"

SITE = "https://prompter.neuralforge.tech"
SITE_NAME = "Prompter"
ADSENSE_CLIENT = "ca-pub-7634267603477310"
ORG = {"name": "NeuralForge", "url": "https://neuralforge.tech", "email": "contact@neuralforge.tech"}
OG_IMAGE = SITE + "/og-image.png"
CSS_VERSION = "video-links-20261108b"
UPDATED = "2026-11-27"          # content date: legal pages, structured data, sitemap
ASSET_VERSION = "2026-12-14"    # cache-busting for /site assets; bump when they change

ADSENSE_TAG = (
    '<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client='
    + ADSENSE_CLIENT + '" crossorigin="anonymous"></script>'
)
ADS_TXT = "google.com, " + ADSENSE_CLIENT.replace("ca-pub-", "pub-") + ", DIRECT, f08c47fec0942fa0\n"

# Hand-written pages: path in docs/ -> whether AdSense may load there.
# The downloader stays ad-free: its main use is fetching other sites' videos, which
# sits against AdSense's copyright policies.
HAND_WRITTEN = {
    "index.html": True,
    "all-tools.html": True,
    "tools/index.html": True,
    "download.html": False,
    "editor.html": True,
}

GUIDES = [
    {
        "slug": "make-srt-vtt-subtitles",
        "title": "How to Make Accurate SRT and VTT Subtitles from a Recording",
        "short": "Accurate SRT and VTT subtitles from a recording",
        "meta_title": "How to Make Accurate SRT and VTT Subtitles | Prompter",
        "description": "A practical walkthrough for turning a video or audio recording into accurate SRT and VTT subtitle files: transcribe, check timing, fix words and export.",
        "summary": "Transcribe a recording, check timing and wording, then export SRT, VTT or a captioned MP4.",
    },
    {
        "slug": "speaker-diarization-explained",
        "title": "What Speaker Diarization Is and When It Helps",
        "short": "Speaker diarization explained",
        "meta_title": "Speaker Diarization Explained: When Labels Help | Prompter",
        "description": "Speaker diarization labels who spoke when in a transcript. Learn how it works, when Speaker 1 and Speaker 2 labels help, and where they go wrong.",
        "summary": "How Speaker 1 and Speaker 2 labels are produced, what they are good for and their limits.",
    },
    {
        "slug": "transcribe-interviews-and-meetings",
        "title": "How to Transcribe Interviews and Meetings You Recorded",
        "short": "Transcribing interviews and meetings",
        "meta_title": "Transcribe Recorded Interviews and Meetings | Prompter",
        "description": "Prepare, transcribe and review interview and meeting recordings, split long files, get results by email and turn transcripts into notes and action items.",
        "summary": "From consent and recording quality to email delivery, review and meeting notes.",
    },
    {
        "slug": "translate-subtitles",
        "title": "How to Translate Subtitles Without Breaking the Timing",
        "short": "Translating subtitles",
        "meta_title": "How to Translate Subtitles and Keep the Timing | Prompter",
        "description": "Translate an SRT or VTT subtitle file into another language while keeping every cue's timing, then review the result and export translated captions.",
        "summary": "Translate cue by cue, review line length and meaning, and export the translated track.",
    },
]

PAGES = [
    {
        "out": "about/index.html", "src": "about.html", "path": "/about/",
        "title": "About Prompter: Who Runs It, Why and How It Is Funded",
        "description": "Prompter is a free AI media workspace built and run by Saad at NeuralForge for turning recordings into transcripts, subtitles and translations, funded by ads.",
        "h1": "About Prompter", "crumb": "About", "org": True,
    },
    {
        "out": "contact/index.html", "src": "contact.html", "path": "/contact/",
        "title": "Contact Prompter: Questions, Bugs and Privacy Requests",
        "description": "Contact the Prompter team at contact@neuralforge.tech or use the form to report a bug, ask about a result, make a privacy request or report misuse.",
        "h1": "Contact", "crumb": "Contact", "scripts": ["/site/contact.js"],
    },
    {
        "out": "privacy/index.html", "src": "privacy.html", "path": "/privacy/",
        "title": "Privacy Policy: What Prompter Sends, Stores and Shares",
        "description": "What Prompter sends where: audio for transcription, text for translation, temporary job storage, result links, email delivery, ads and analytics cookies.",
        "h1": "Privacy Policy", "crumb": "Privacy Policy",
    },
    {
        "out": "terms/index.html", "src": "terms.html", "path": "/terms/",
        "title": "Terms of Use: Acceptable Use and Copyright | Prompter",
        "description": "Rules for using Prompter: only process media you own or may use, no copyright infringement, AI output can be wrong, no warranty and limited liability.",
        "h1": "Terms of Use", "crumb": "Terms",
    },
    {
        "out": "guides/index.html", "src": "guides-index.html", "path": "/guides/",
        "title": "Guides: Transcripts, Subtitles and Translation | Prompter",
        "description": "Practical guides for transcripts and subtitles: accurate SRT and VTT files, speaker labels, recorded interviews and meetings, and subtitle translation.",
        "h1": "Guides", "crumb": "Guides",
    },
    {
        "out": "404.html", "src": "404.html", "path": "/404.html",
        "title": "Page Not Found | Prompter",
        "description": "This page does not exist. Open the Prompter workspace, browse all tools or read the transcription and subtitle guides instead.",
        "h1": "Page not found", "crumb": None, "noindex": True, "ads": False,
    },
]
for guide in GUIDES:
    PAGES.append({
        "out": "guides/%s/index.html" % guide["slug"], "src": "guides/%s.html" % guide["slug"],
        "path": "/guides/%s/" % guide["slug"], "title": guide["meta_title"],
        "description": guide["description"], "h1": guide["title"], "crumb": guide["short"],
        "article": True, "guides_parent": True,
    })

# Public pages for the sitemap, in priority order. download.html is left out on purpose.
SITEMAP_EXTRA = [("/", "1.0"), ("/all-tools.html", "0.8"), ("/tools/", "0.7")]

NAV = [("/", "Subtitle a video"), ("/editor.html", "Advanced editor"), ("/guides/", "Guides"), ("/all-tools.html", "All tools")]
FOOTER_LINKS = [
    ("/", "Subtitle a video"), ("/editor.html", "Advanced editor"), ("/all-tools.html", "All tools"), ("/guides/", "Guides"), ("/about/", "About"),
    ("/contact/", "Contact"), ("/privacy/", "Privacy Policy"), ("/terms/", "Terms"),
]


def esc(value):
    return html.escape(value, quote=True)


def shared_head(ads):
    parts = ['<link rel="stylesheet" href="/site/site.css?v=%s">' % ASSET_VERSION,
             '<script src="/site/analytics.js?v=%s" defer></script>' % ASSET_VERSION]
    if ads:
        parts.append(ADSENSE_TAG)
    return "<!-- prompter:head (generated by scripts/build_pages.py) -->" + "".join(parts) + "<!-- /prompter:head -->"


def site_links():
    links = "".join('<a href="%s">%s</a>' % (href, label) for href, label in FOOTER_LINKS)
    return ('<!-- prompter:links (generated by scripts/build_pages.py) --><div class="site-legal">'
            '<nav class="site-links" aria-label="Site links">%s</nav>'
            '<p>&copy; 2026 Prompter, a product of <a href="%s">NeuralForge</a>. '
            'Contact: <a href="mailto:%s">%s</a></p></div><!-- /prompter:links -->'
            % (links, ORG["url"], ORG["email"], ORG["email"]))


def organization():
    return {"@type": "Organization", "@id": ORG["url"] + "/#organization", "name": ORG["name"], "url": ORG["url"],
            "email": ORG["email"], "logo": SITE + "/logo.svg",
            "founder": {"@type": "Person", "name": "Saad"}}


def breadcrumbs(page):
    items = [("Home", SITE + "/")]
    if page.get("guides_parent"):
        items.append(("Guides", SITE + "/guides/"))
    items.append((page["crumb"], SITE + page["path"]))
    return items


def json_ld(page):
    graph = []
    if page.get("crumb"):
        graph.append({"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "name": name, "item": url}
            for i, (name, url) in enumerate(breadcrumbs(page))]})
    if page.get("article"):
        graph.append({"@type": "Article", "headline": page["h1"], "description": page["description"],
                      "mainEntityOfPage": SITE + page["path"], "image": OG_IMAGE,
                      "datePublished": UPDATED, "dateModified": UPDATED,
                      "author": {"@type": "Person", "name": "Saad", "url": SITE + "/about/"},
                      "publisher": {"@type": "Organization", "name": ORG["name"], "url": ORG["url"],
                                    "logo": {"@type": "ImageObject", "url": SITE + "/logo.svg"}}})
    if page.get("org"):
        graph.append(organization())
    if not graph:
        return ""
    data = json.dumps({"@context": "https://schema.org", "@graph": graph}, ensure_ascii=False, indent=None)
    return '<script type="application/ld+json">%s</script>' % data.replace("</", "<\\/")


def breadcrumb_html(page):
    if not page.get("crumb"):
        return ""
    items = breadcrumbs(page)
    lis = []
    for i, (name, url) in enumerate(items):
        if i == len(items) - 1:
            lis.append('<li aria-current="page">%s</li>' % esc(name))
        else:
            lis.append('<li><a href="%s">%s</a></li>' % (url.replace(SITE, ""), esc(name)))
    return '<nav class="breadcrumb" aria-label="Breadcrumb"><ol>%s</ol></nav>' % "".join(lis)


def guide_cards(heading_tag="h2"):
    cards = []
    for g in GUIDES:
        cards.append('<a class="card" href="/guides/%s/"><%s>%s</%s><p>%s</p><span class="card-more">Read the guide</span></a>'
                     % (g["slug"], heading_tag, esc(g["title"]), heading_tag, esc(g["summary"])))
    return '<div class="card-grid">%s</div>' % "".join(cards)


def render(page):
    body = (SRC / page["src"]).read_text(encoding="utf-8")
    body = body.replace("{{GUIDE_CARDS}}", guide_cards()).replace("{{GUIDE_CARDS_H3}}", guide_cards("h3"))
    body = body.replace("{{UPDATED}}", "27 November 2026")
    url = SITE + page["path"]
    ads = page.get("ads", True)
    nav = "".join('<a href="%s"%s>%s</a>' % (href, ' class="active" aria-current="page"' if href == page["path"] else "", label)
                  for href, label in NAV)
    scripts = "".join('<script src="%s?v=%s" defer></script>' % (s, ASSET_VERSION) for s in page.get("scripts", []))
    robots = '<meta name="robots" content="noindex">' if page.get("noindex") else ""
    canonical = "" if page.get("noindex") else '<link rel="canonical" href="%s">' % url
    og_type = "article" if page.get("article") else "website"
    head = (
        '<!doctype html>\n<html lang="en"><head>\n'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="theme-color" content="#142c3d"><meta name="color-scheme" content="light">\n'
        '<title>%(title)s</title>\n<meta name="description" content="%(desc)s">\n%(canonical)s%(robots)s\n'
        '<meta property="og:type" content="%(og_type)s"><meta property="og:site_name" content="Prompter">'
        '<meta property="og:title" content="%(title)s"><meta property="og:description" content="%(desc)s">'
        '<meta property="og:url" content="%(url)s"><meta property="og:image" content="%(image)s">'
        '<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">'
        '<meta property="og:image:alt" content="Prompter: transcripts, subtitles and translation for your recordings">\n'
        '<meta name="twitter:card" content="summary_large_image"><meta name="twitter:title" content="%(title)s">'
        '<meta name="twitter:description" content="%(desc)s"><meta name="twitter:image" content="%(image)s">\n'
        '<link rel="icon" href="/logo.svg" type="image/svg+xml">'
        '<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
        '<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Manrope:wght@500;600;700;800&display=swap" rel="stylesheet">'
        '<link rel="stylesheet" href="/studio/studio.css?v=%(css)s">\n%(shared)s\n%(ld)s%(scripts)s\n</head><body>\n'
    ) % {"title": esc(page["title"]), "desc": esc(page["description"]), "canonical": canonical, "robots": robots,
         "og_type": og_type, "url": url, "image": OG_IMAGE, "css": CSS_VERSION, "shared": shared_head(ads),
         "ld": json_ld(page), "scripts": scripts}
    return head + (
        '<a class="skip" href="#content">Skip to content</a>\n'
        '<header class="site-header"><a class="brand" href="/"><img src="/logo.svg" width="36" height="36" alt="">prompter<span>studio</span></a>'
        '<nav aria-label="Main navigation">%s</nav></header>\n'
        '<main class="page-main" id="content">\n%s\n%s\n</main>\n'
        '<footer class="page-main page-foot">%s</footer>\n</body></html>\n'
    ) % (nav, breadcrumb_html(page), body.strip(), site_links())


def replace_block(text, name, block, path):
    pattern = re.compile(r"<!-- prompter:%s\b.*?<!-- /prompter:%s -->" % (name, name), re.S)
    if not pattern.search(text):
        raise SystemExit("%s is missing the <!-- prompter:%s --> marker block" % (path, name))
    return pattern.sub(lambda _: block, text, count=1)


def sitemap():
    entries = SITEMAP_EXTRA + [(p["path"], "0.7" if p.get("article") else "0.5") for p in PAGES if not p.get("noindex")]
    rows = "".join("  <url><loc>%s%s</loc><lastmod>%s</lastmod><priority>%s</priority></url>\n" % (SITE, path, UPDATED, prio)
                   for path, prio in entries)
    return '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n%s</urlset>\n' % rows


def robots():
    return ("# Prompter public site. The processing relay runs on a separate host.\n"
            "User-agent: *\nAllow: /\n\nSitemap: %s/sitemap.xml\n" % SITE)


def outputs():
    files = {}
    for page in PAGES:
        files[page["out"]] = render(page)
    for path, ads in HAND_WRITTEN.items():
        text = (DOCS / path).read_bytes().decode("utf-8")
        text = replace_block(text, "head", shared_head(ads), path)
        text = replace_block(text, "links", site_links(), path)
        files[path] = text
    files["ads.txt"] = ADS_TXT
    files["robots.txt"] = robots()
    files["sitemap.xml"] = sitemap()
    return files


def main():
    check = "--check" in sys.argv
    stale = []
    for rel, content in outputs().items():
        target = DOCS / rel
        current = target.read_bytes().decode("utf-8") if target.exists() else None
        if current == content:
            continue
        stale.append(rel)
        if not check:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))
    if check and stale:
        print("Out of date (run python scripts/build_pages.py): " + ", ".join(stale))
        return 1
    print(("Up to date." if check else "Wrote %d file(s): %s" % (len(stale), ", ".join(stale) or "none")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
