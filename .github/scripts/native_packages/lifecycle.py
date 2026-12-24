"""Date how Homebrew retires each configured major and report retirements once."""

import json
import re
import subprocess
from copy import deepcopy
from datetime import date

from .homebrew import homebrew_date

LABEL = "end-of-life"
RECORD = ["latest", "sha256", "filename", "deps", "emulated", "sources"]
DATES = ["deprecationDate", "disableDate"]


def iso(day):
    return day.isoformat() if day else None


def maintained(service, major, formula):
    """A major Homebrew still maintains, with the deprecation and disable dates it announces."""
    return {
        "service": service,
        "major": major,
        "formula": formula["name"],
        "deprecationDate": iso(homebrew_date(formula, "deprecation_date")),
        "disableDate": iso(homebrew_date(formula, "disable_date")),
        "retired": False,
        "reason": None,
    }


def published_dates(metadata, service, major):
    """The earliest of each lifecycle date already published for the major, on any platform."""
    found = {}
    for catalogue in metadata.values():
        versions = catalogue.get(service, {}) if isinstance(catalogue, dict) else {}
        entry = versions.get(major) if isinstance(versions, dict) else None
        if not isinstance(entry, dict):
            continue
        for field in DATES:
            if entry.get(field):
                day = date.fromisoformat(entry[field])
                found[field] = min(found.get(field, day), day)
    return found


def retired(error, metadata, today):
    """A major Homebrew stopped maintaining, disabled no later than today.

    Homebrew's own dates come first. A formula Homebrew has since deleted
    keeps the dates its archives were published with, and a retirement
    nobody dated is disabled on the day it is observed, then keeps that day.
    """
    published = published_dates(metadata, error.service, error.major)
    disabled = next(
        day for day in [error.disable_date, published.get("disableDate"), today] if day and day <= today
    )
    return {
        "service": error.service,
        "major": error.major,
        "formula": error.formula,
        "deprecationDate": iso(error.deprecation_date or published.get("deprecationDate")),
        "disableDate": iso(disabled),
        "retired": True,
        "reason": error.reason,
    }


def apply_lifecycle(metadata, lifecycle):
    """Rewrite every published entry of a planned major with its lifecycle dates.

    A planned entry keeps only the archive record, whose sources stay with the
    archive they belong to, and the dates, so the catalogue schema follows the
    plan. Entries of majors outside the plan,
    such as a run filtered by service, keep what they were published with.
    """
    rows = {(row["service"], row["major"]): row for row in lifecycle}
    stamped = deepcopy(metadata)
    for catalogue in stamped.values():
        for service, versions in catalogue.items():
            for major, entry in versions.items():
                row = rows.get((service, major))
                if row:
                    versions[major] = {
                        **{key: entry[key] for key in RECORD if key in entry},
                        **{field: row[field] for field in DATES},
                    }
    return stamped


def issue_title(row):
    return f"End of life: {row['service']}@{row['major']}"


def issue_body(row):
    service, major = row["service"], row["major"]
    if row["formula"]:
        cause = f"Its last formula, `{row['formula']}`, is disabled"
        cause += f", for the reason `{row['reason']}`." if row["reason"] else "."
    else:
        cause = "Homebrew removed its formula and maintains a newer major."
    return "\n\n".join(
        [
            f"Homebrew no longer maintains {service} {major}. {cause}",
            "The daily packaging run stopped rebuilding this major and does not report it as a failure. "
            "Every archive already published stays served, frozen at its last version, and its "
            f'catalogue entry carries `"disableDate": "{row["disableDate"]}"`, the day it stopped '
            "receiving updates. Fadogen reads that date: it no longer offers the major for a new "
            "installation, marks existing installations as end of life, and can still install it for "
            "a project whose data needs that major.",
            f'Nothing else is required. To withdraw the archives, remove `"{major}"` from `{service}` '
            "in `.github/config/services.json`: the next run deletes them. This issue is opened once "
            "and closing it does not bring it back.",
        ]
    )


class IssueTracker:
    """GitHub issues of the repository, reached through the runner's `gh api`."""

    def __init__(
        self,
        repository,
        *,
        label=LABEL,
        description="A configured major that upstream no longer maintains",
        color="b60205",
    ):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
            raise ValueError(f"Invalid repository: {repository}")
        self.repository = repository
        self.labelled, self.description, self.color = label, description, color

    def invoke(self, arguments):
        return subprocess.run(["gh", "api", *arguments], capture_output=True, text=True)

    def call(self, arguments):
        result = self.invoke(arguments)
        if result.returncode:
            raise RuntimeError(f"GitHub API call failed: {result.stderr.strip()}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def ensure_label(self):
        result = self.invoke([f"repos/{self.repository}/labels/{self.labelled}"])
        if not result.returncode:
            return
        if "HTTP 404" not in result.stderr:
            raise RuntimeError(f"Cannot read the {self.labelled} label: {result.stderr.strip()}")
        self.call(
            [
                "--method",
                "POST",
                f"repos/{self.repository}/labels",
                "-f",
                f"name={self.labelled}",
                "-f",
                f"color={self.color}",
                "-f",
                f"description={self.description}",
            ]
        )

    def titles(self):
        """Titles of every labelled issue, closed ones included, page by page."""
        titles, page = set(), 1
        while True:
            issues = self.call(
                [f"repos/{self.repository}/issues?labels={self.labelled}&state=all&per_page=100&page={page}"]
            )
            if not isinstance(issues, list) or not all(
                isinstance(issue, dict) and isinstance(issue.get("title"), str) for issue in issues
            ):
                raise ValueError("Invalid issue listing response")
            titles.update(issue["title"] for issue in issues)
            if len(issues) < 100:
                return titles
            page += 1

    def open(self, title, body):
        self.call(
            [
                "--method",
                "POST",
                f"repos/{self.repository}/issues",
                "-f",
                f"title={title}",
                "-f",
                f"body={body}",
                "-f",
                f"labels[]={self.labelled}",
            ]
        )


def report_retired(lifecycle, tracker):
    """Open one issue per retired major that never had one, open or closed."""
    rows = [row for row in lifecycle if row["retired"]]
    if not rows:
        return []
    tracker.ensure_label()
    existing = tracker.titles()
    opened = []
    for row in rows:
        title = issue_title(row)
        if title not in existing:
            tracker.open(title, issue_body(row))
            opened.append(title)
    return opened
