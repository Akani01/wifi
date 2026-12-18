"""Import educational institution metadata from an authorised URL list.

Only Schema.org JSON-LD institution metadata is imported. This command does
not copy article text, prospectuses, logos, or other third-party media.
"""
import json
import time
from urllib.parse import urlparse, urljoin
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone


USER_AGENT = "TheCMSCollegeSync/1.0 (+https://thecms.co.za)"
SUPPORTED_TYPES = {
    "College", "CollegeOrUniversity", "EducationalOrganization",
    "School", "University", "Organization"
}


def get_model():
    label = getattr(settings, "COLLEGE_SYNC_MODEL", "")
    if not label or "." not in label:
        raise CommandError(
            "Set COLLEGE_SYNC_MODEL in settings.py, for example "
            "COLLEGE_SYNC_MODEL = 'education.CollegeAndUniversities'."
        )
    try:
        model = apps.get_model(label)
    except (LookupError, ValueError) as exc:
        raise CommandError(f"Cannot load COLLEGE_SYNC_MODEL={label!r}: {exc}")
    if model is None:
        raise CommandError(f"Django model {label!r} was not found.")
    required = {"title", "source_url", "source_name", "source_type", "last_synced"}
    missing = required - {field.name for field in model._meta.get_fields()}
    if missing:
        raise CommandError(
            "Your CollegeAndUniversities model is missing fields required by "
            "the importer: " + ", ".join(sorted(missing))
        )
    return model


def safe_url(value, base=None):
    if not value:
        return ""
    value = str(value).strip()
    if base:
        value = urljoin(base, value)
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return value


def walk_jsonld(node):
    if isinstance(node, list):
        for child in node:
            yield from walk_jsonld(child)
    elif isinstance(node, dict):
        graph = node.get("@graph")
        if graph is not None:
            yield from walk_jsonld(graph)
        else:
            yield node


def type_names(item):
    value = item.get("@type", [])
    if isinstance(value, str):
        return {value.rsplit("/", 1)[-1]}
    if isinstance(value, list):
        return {str(v).rsplit("/", 1)[-1] for v in value}
    return set()


def text_value(value):
    if isinstance(value, dict):
        return str(value.get("name") or value.get("@id") or "").strip()
    if isinstance(value, list):
        return ", ".join(filter(None, (text_value(v) for v in value)))
    return str(value or "").strip()


def extract_address(value):
    if isinstance(value, list):
        value = value[0] if value else {}
    if isinstance(value, str):
        return {"address": value}
    if not isinstance(value, dict):
        return {}
    country = value.get("addressCountry", "")
    if isinstance(country, dict):
        country = country.get("name", "")
    return {
        "address": text_value(value.get("streetAddress")),
        "city": text_value(value.get("addressLocality")),
        "province": text_value(value.get("addressRegion")),
        "country": text_value(country),
    }


def institution_type(types):
    if "University" in types or "CollegeOrUniversity" in types:
        return "university"
    if "College" in types:
        return "college"
    if "School" in types:
        return "other"
    return "other"


def extract_institution(page_url, html):
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        for item in walk_jsonld(payload):
            types = type_names(item)
            if not types.intersection(SUPPORTED_TYPES):
                continue
            title = text_value(item.get("name"))
            if not title:
                continue
            address = extract_address(item.get("address"))
            canonical = soup.find("link", rel="canonical")
            source_url = safe_url(
                (canonical.get("href") if canonical else "") or page_url,
                page_url,
            ) or page_url
            official_url = safe_url(text_value(item.get("url")), page_url)
            identifier = text_value(item.get("@id"))
            if identifier and len(identifier) > 150:
                identifier = identifier[-150:]
            return {
                "title": title[:200],
                "summary": "",  # Do not republish third-party page copy.
                "website_url": official_url[:2000],
                "posted_as": institution_type(types),
                "category": "Educational Institution",
                "address": address.get("address", "")[:500],
                "city": address.get("city", "")[:150],
                "province": address.get("province", "")[:150],
                "country": (address.get("country") or "South Africa")[:150],
                "email": text_value(item.get("email"))[:254],
                "phone": text_value(item.get("telephone"))[:50],
                "source_url": source_url[:2000],
                "source_name": urlparse(page_url).netloc[:150],
                "source_type": "directory",
                "source_id": identifier,
            }
    return None


class RobotsCache:
    def __init__(self, session):
        self.session = session
        self.cache = {}

    def allowed(self, url):
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self.cache:
            robots_url = origin + "/robots.txt"
            try:
                response = self.session.get(robots_url, timeout=15)
                if response.status_code == 404:
                    parser = RobotFileParser()
                    parser.parse([])
                elif response.ok:
                    parser = RobotFileParser()
                    parser.parse(response.text.splitlines())
                else:
                    # Fail closed when robots policy cannot be established.
                    self.cache[origin] = None
                    return False
                self.cache[origin] = parser
            except requests.RequestException:
                self.cache[origin] = None
                return False
        parser = self.cache[origin]
        return bool(parser and parser.can_fetch(USER_AGENT, url))


class Command(BaseCommand):
    help = "Synchronise institution metadata from an authorised URL list."

    def add_arguments(self, parser):
        parser.add_argument(
            "--file", required=True,
            help="Text file containing one authorised institution page URL per line."
        )
        parser.add_argument("--dry-run", action="store_true", help="Preview without saving.")
        parser.add_argument("--limit", type=int, default=0, help="Maximum pages; 0 means all.")
        parser.add_argument("--delay", type=float, default=2.0, help="Delay between page requests.")

    def handle(self, *args, **options):
        model = get_model()
        try:
            with open(options["file"], encoding="utf-8") as handle:
                urls = [line.strip() for line in handle if line.strip() and not line.lstrip().startswith("#")]
        except OSError as exc:
            raise CommandError(f"Could not read URL file: {exc}")

        if options["limit"] > 0:
            urls = urls[:options["limit"]]
        if not urls:
            raise CommandError("The URL file contains no URLs.")

        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
        robots = RobotsCache(session)
        created = updated = skipped = errors = 0

        for raw_url in urls:
            page_url = safe_url(raw_url)
            if not page_url:
                self.stderr.write(f"Skipped invalid URL: {raw_url}")
                skipped += 1
                continue
            if not robots.allowed(page_url):
                self.stderr.write(f"Skipped (robots.txt disallows or policy unavailable): {page_url}")
                skipped += 1
                continue
            try:
                response = session.get(page_url, timeout=25, allow_redirects=True)
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" not in content_type:
                    self.stderr.write(f"Skipped non-HTML page: {page_url}")
                    skipped += 1
                    continue
                data = extract_institution(response.url, response.text)
                if not data:
                    self.stderr.write(f"No supported Schema.org institution data: {page_url}")
                    skipped += 1
                    continue
                if options["dry_run"]:
                    self.stdout.write(f"PREVIEW: {data['title']} | {data['posted_as']} | {data['source_url']}")
                    continue

                with transaction.atomic():
                    existing = model.objects.filter(source_url=data["source_url"]).first()
                    if existing and hasattr(existing, "sync_enabled") and not existing.sync_enabled:
                        self.stdout.write(f"Sync disabled; left unchanged: {data['title']}")
                        skipped += 1
                        continue
                    defaults = {k: v for k, v in data.items() if k != "source_url"}
                    defaults["last_synced"] = timezone.now()
                    # Do not overwrite manually curated content with empty source values.
                    for field in ("summary", "website_url", "address", "city", "province", "email", "phone"):
                        if existing and not defaults.get(field):
                            defaults.pop(field, None)
                    obj, was_created = model.objects.update_or_create(
                        source_url=data["source_url"], defaults=defaults
                    )
                if was_created:
                    created += 1
                    self.stdout.write(self.style.SUCCESS(f"Imported: {obj.title}"))
                else:
                    updated += 1
                    self.stdout.write(f"Updated: {obj.title}")
            except requests.RequestException as exc:
                errors += 1
                self.stderr.write(f"Request failed for {page_url}: {exc}")
            except Exception as exc:
                errors += 1
                self.stderr.write(f"Import failed for {page_url}: {exc}")
            time.sleep(max(0, options["delay"]))

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(
            f"Completed. Created: {created}; Updated: {updated}; Skipped: {skipped}; Errors: {errors}"
        ))
