
import html
import json
import re
import time

from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlunparse
from urllib.request import Request, urlopen

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone


DEFAULT_SOURCE = "https://www.zabursaries.co.za"

OPPORTUNITY_KEYWORDS = (
    "bursary",
    "bursaries",
    "scholarship",
    "scholarships",
    "funding",
    "nsfas",
    "student loan",
    "loan",
    "internship",
    "internships",
    "learnership",
    "learnerships",
    "course",
    "courses",
)

GUIDE_KEYWORDS = (
    "how to apply",
    "how to write",
    "motivational letter",
    "reference letter",
    "academic reference",
    "testimonial",
    "bursary interview",
    "scholarship interview",
    "common bursary questions",
    "bursary application",
    "application process",
    "application requirements",
    "writing an essay",
    "career goals",
    "write an affidavit",
    "affidavit for",
    "psychometric test",
    "national benchmark test",
    "nbt for university",
)

ADVICE_KEYWORDS = (
    "tips to",
    "tips for",
    "managing your bursary",
    "manage your bursary",
    "avoid losing your bursary",
    "losing your bursary",
    "expenses does a bursary cover",
    "what expenses",
    "aps score",
    "changing courses",
    "recognition of prior learning",
    "types of qualifications",
    "high school bursaries and scholarships",
    "primary school students",
    "tvet students",
)

CLOSING_LIST_KEYWORDS = (
    "bursaries closing",
    "scholarships closing",
    "funding closing",
    "closing in january",
    "closing in february",
    "closing in march",
    "closing in april",
    "closing in may",
    "closing in june",
    "closing in july",
    "closing in august",
    "closing in september",
    "closing in october",
    "closing in november",
    "closing in december",
)


def clean_html(value):
    value = re.sub(
        r"<\s*br\s*/?\s*>",
        "\n",
        value or "",
        flags=re.I,
    )

    value = re.sub(
        r"</\s*(p|div|li|h[1-6])\s*>",
        "\n",
        value,
        flags=re.I,
    )

    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value)

    return re.sub(r"\s+", " ", value).strip()


def normalise_site(site):
    parsed = urlparse(site)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CommandError(
            "SOURCE_SITE must be a valid http(s) website URL."
        )

    return urlunparse(
        (parsed.scheme, parsed.netloc, "", "", "", "")
    ).rstrip("/")


def fetch_json(url, timeout=25):
    request = Request(
        url,
        headers={
            "User-Agent": (
                "TheCMS-BursarySync/1.0 "
                "(+admin-authorised-import)"
            ),
            "Accept": "application/json",
        },
    )

    try:
        with urlopen(request, timeout=timeout) as response:
            return (
                json.loads(response.read().decode("utf-8")),
                response.headers,
            )

    except HTTPError as exc:
        if exc.code == 400 and "page=" in url:
            return [], exc.headers

        raise CommandError(
            f"Source returned HTTP {exc.code} for {url}."
        ) from exc

    except (
        URLError,
        TimeoutError,
        json.JSONDecodeError,
    ) as exc:
        raise CommandError(
            f"Could not fetch source feed: {exc}"
        ) from exc


def get_categories(post):
    found = []

    embedded = post.get("_embedded", {}) or {}

    for group in embedded.get("wp:term", []) or []:
        for term in group or []:
            if (
                isinstance(term, dict)
                and term.get("taxonomy") == "category"
            ):
                name = clean_html(term.get("name", ""))

                if name:
                    found.append(name)

    return list(dict.fromkeys(found))


def classify_bursary_content(title, categories=None):
    """
    Identify whether a source post is an opportunity,
    guide, advice article, closing list or unrelated post.
    """

    title = (title or "").casefold().strip()
    category_text = " ".join(categories or []).casefold()

    # Exclude article types using their titles.
    if any(keyword in title for keyword in CLOSING_LIST_KEYWORDS):
        return "closing_list"

    if any(keyword in title for keyword in GUIDE_KEYWORDS):
        return "guide"

    if any(keyword in title for keyword in ADVICE_KEYWORDS):
        return "advice"

    # Only accept recognised opportunity types.
    text = f"{title} {category_text}"

    if any(keyword in text for keyword in OPPORTUNITY_KEYWORDS):
        return "opportunity"

    return "other"


def get_post_type(title, categories=None):
    """
    Map an opportunity to an existing Bursary.POST_CHOICES value.
    """

    text = f"{title} {' '.join(categories or [])}".casefold()

    if "internship" in text:
        return "Internship"

    if "learnership" in text:
        return "Learnership"

    if "course" in text:
        return "Course"

    if "scholarship" in text:
        return "Scholarship"

    if "student loan" in text or re.search(r"\bloan\b", text):
        return "Loan"

    if "nsfas" in text or "funding" in text:
        return "funding"

    if "bursary" in text:
        return "Bursary"

    return None


class Command(BaseCommand):

    help = "Import and synchronise genuine external opportunities."

    def add_arguments(self, parser):

        parser.add_argument(
            "--site",
            default=None,
        )

        parser.add_argument(
            "--model",
            default=None,
        )

        parser.add_argument(
            "--dry-run",
            action="store_true",
        )

        parser.add_argument(
            "--limit",
            type=int,
            default=0,
        )

        parser.add_argument(
            "--all-posts",
            action="store_true",
            help=(
                "Check all source posts, but still exclude "
                "articles and unrelated content."
            ),
        )

        parser.add_argument(
            "--include-excerpts",
            action="store_true",
        )

        parser.add_argument(
            "--pages",
            type=int,
            default=0,
        )

        parser.add_argument(
            "--pause",
            type=float,
            default=0.4,
        )

    def handle(self, *args, **options):

        site = normalise_site(
            options["site"]
            or getattr(
                settings,
                "BURSARY_SYNC_SOURCE_SITE",
                DEFAULT_SOURCE,
            )
        )

        model_label = (
            options["model"]
            or getattr(settings, "BURSARY_SYNC_MODEL", None)
        )

        if not model_label or "." not in model_label:
            raise CommandError(
                "Set BURSARY_SYNC_MODEL in Django settings."
            )

        try:
            model = apps.get_model(model_label)

        except (LookupError, ValueError) as exc:
            raise CommandError(
                f"Cannot find Django model '{model_label}'."
            ) from exc

        if model is None:
            raise CommandError(
                f"Cannot find Django model '{model_label}'."
            )

        field_names = {
            field.name
            for field in model._meta.get_fields()
            if getattr(field, "concrete", False)
        }

        required = {
            "title",
            "summary",
            "posted_as",
            "source_url",
            "content_type",
        }

        missing = required - field_names

        if missing:
            raise CommandError(
                "Your Bursary model is missing: "
                + ", ".join(sorted(missing))
            )

        api = f"{site}/wp-json/wp/v2/posts"

        page = 1
        processed = 0
        created = 0
        updated = 0
        skipped = 0

        counts = {
            "opportunity": 0,
            "guide": 0,
            "advice": 0,
            "closing_list": 0,
            "other": 0,
        }

        max_pages = options["pages"]

        self.stdout.write(f"Source: {site}")
        self.stdout.write(f"Destination model: {model_label}")

        self.stdout.write(
            "Mode: PREVIEW ONLY"
            if options["dry_run"]
            else "Mode: DATABASE IMPORT"
        )

        while True:

            if max_pages and page > max_pages:
                break

            url = (
                f"{api}?per_page=100"
                f"&page={page}"
                f"&_embed=1"
                f"&orderby=date"
                f"&order=desc"
            )

            posts, headers = fetch_json(url)

            if not posts:
                break

            if not isinstance(posts, list):
                raise CommandError(
                    "WordPress API response was not a list."
                )

            for post in posts:

                if (
                    not isinstance(post, dict)
                    or post.get("status") != "publish"
                ):
                    skipped += 1
                    continue

                title = clean_html(
                    (post.get("title") or {}).get("rendered", "")
                )

                source_url = (
                    post.get("link") or ""
                ).strip()

                categories = get_categories(post)

                if not title or not source_url:
                    skipped += 1
                    continue

                content_type = classify_bursary_content(
                    title,
                    categories,
                )

                counts[content_type] += 1

                # Never import guides, advice, roundups or unrelated posts.
                if content_type != "opportunity":
                    skipped += 1

                    if options["dry_run"]:
                        self.stdout.write(
                            f"SKIPPED [{content_type}]: {title}"
                        )

                    continue

                posted_as = get_post_type(title, categories)

                if not posted_as:
                    skipped += 1
                    continue

                if options["include_excerpts"]:
                    summary = clean_html(
                        (post.get("excerpt") or {}).get(
                            "rendered",
                            "",
                        )
                    )
                else:
                    summary = (
                        "Listing imported from SA Bursaries. "
                        "Visit the original listing for eligibility "
                        "requirements, closing dates and application "
                        "instructions."
                    )

                summary = summary[:20000]

                if not summary:
                    summary = (
                        "Visit the original listing for eligibility "
                        "requirements, closing dates and application "
                        "instructions."
                    )

                defaults = {
                    "title": title[:200],
                    "summary": summary,
                    "posted_as": posted_as,
                    "content_type": content_type,
                }

                if "website_url" in field_names:
                    defaults["website_url"] = source_url

                if "source_name" in field_names:
                    defaults["source_name"] = "SA Bursaries"

                if "source_type" in field_names:
                    defaults["source_type"] = "zabursaries"

                if "category" in field_names:
                    defaults["category"] = (
                        ", ".join(categories)[:200]
                    )

                if "last_synced" in field_names:
                    defaults["last_synced"] = timezone.now()

                if (
                    "source_id" in field_names
                    and post.get("id") is not None
                ):
                    defaults["source_id"] = str(post["id"])

                processed += 1

                if options["dry_run"]:
                    self.stdout.write(
                        f"PREVIEW [{posted_as}]: "
                        f"{title} | "
                        f"{', '.join(categories) or 'Uncategorised'} | "
                        f"{source_url}"
                    )

                else:

                    try:
                        with transaction.atomic():

                            existing = model.objects.filter(
                                source_url=source_url
                            ).first()

                            if (
                                existing
                                and "sync_enabled" in field_names
                                and not existing.sync_enabled
                            ):
                                skipped += 1
                                self.stdout.write(
                                    f"Sync disabled: {title}"
                                )
                                continue

                            obj, was_created = (
                                model.objects.update_or_create(
                                    source_url=source_url,
                                    defaults=defaults,
                                )
                            )

                        if was_created:
                            created += 1

                            self.stdout.write(
                                self.style.SUCCESS(
                                    f"Imported [{posted_as}]: {title}"
                                )
                            )

                        else:
                            updated += 1

                            self.stdout.write(
                                f"Updated [{posted_as}]: {title}"
                            )

                    except Exception as exc:
                        skipped += 1

                        self.stderr.write(
                            f"Skipped '{title}': {exc}"
                        )

                if (
                    options["limit"]
                    and processed >= options["limit"]
                ):
                    break

            if (
                options["limit"]
                and processed >= options["limit"]
            ):
                break

            total_pages = (
                headers.get("X-WP-TotalPages")
                if headers
                else None
            )

            if total_pages and page >= int(total_pages):
                break

            if len(posts) < 100:
                break

            page += 1
            time.sleep(max(0, options["pause"]))

        self.stdout.write("")
        self.stdout.write("CONTENT CLASSIFICATION")
        self.stdout.write("----------------------")

        for content_type, count in counts.items():
            self.stdout.write(
                f"{content_type}: {count}"
            )

        self.stdout.write("")
        self.stdout.write(
            f"Processed opportunities: {processed}"
        )
        self.stdout.write(
            f"Skipped records: {skipped}"
        )

        if options["dry_run"]:
            self.stdout.write(
                self.style.SUCCESS(
                    "Preview complete. No database changes made."
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Sync complete: {created} created, "
                    f"{updated} updated, {skipped} skipped."
                )
            )
