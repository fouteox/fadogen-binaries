"""A major Homebrew stops maintaining is retired once, never reported as a failure."""

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.common import read_json, write_json
from native_packages.homebrew import FormulaAPI, Retired, Unavailable
from native_packages.lifecycle import LABEL, IssueTracker, issue_title, report_retired
from native_packages.planning import reconcile_catalogue
from test_planning import formula, package
from test_storage import MemoryStore, catalogue_key, entry

spec = importlib.util.spec_from_file_location("package_services", SCRIPTS / "package-services.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

TODAY = date(2026, 12, 6)
POSTGRESQL = ["postgresql@13", "postgresql@14", "postgresql@15", "postgresql@16", "postgresql@17"]


def postgresql(major, version, **lifecycle):
    """A versioned PostgreSQL formula: Homebrew publishes no unversioned one."""
    name = f"postgresql@{major}"
    document = formula(name, version, siblings=[other for other in POSTGRESQL if other != name])
    document.update(lifecycle)
    return document


def disabled_14():
    return postgresql(
        "14",
        "14.25",
        deprecated=True,
        deprecation_date="2025-11-12",
        deprecation_reason="unsupported",
        disabled=True,
        disable_date="2026-11-30",
        disable_reason="unsupported",
    )


def maintained_15():
    return postgresql("15", "15.20", deprecation_date="2027-11-11", disable_date="2028-11-11")


class ResolutionTests(unittest.TestCase):
    def test_a_major_whose_formulae_are_all_disabled_is_retired_with_homebrew_dates(self):
        api = FormulaAPI(documents={"postgresql@14": disabled_14(), "postgresql@15": maintained_15()})
        with self.assertRaises(Retired) as raised:
            api.resolve("postgresql", "14", ["14", "15"])
        self.assertEqual(raised.exception.formula, "postgresql@14")
        self.assertEqual(raised.exception.deprecation_date, date(2025, 11, 12))
        self.assertEqual(raised.exception.disable_date, date(2026, 11, 30))
        self.assertEqual(raised.exception.reason, "unsupported")

    def test_retired_is_not_an_unavailable_target(self):
        self.assertFalse(issubclass(Retired, Unavailable))

    def test_a_deprecated_formula_still_maintained_keeps_being_packaged(self):
        deprecated = postgresql("15", "15.20", deprecated=True, deprecation_date="2026-11-11")
        api = FormulaAPI(documents={"postgresql@15": deprecated})
        self.assertEqual(api.resolve("postgresql", "15", ["15"])["name"], "postgresql@15")

    def test_a_maintained_formula_of_the_major_wins_over_a_deprecated_one(self):
        api = FormulaAPI(
            documents={
                "mysql": formula("mysql", "9.7.4", siblings=["mysql@8.0", "mysql@8.4"]),
                "mysql@8.0": {**formula("mysql@8.0", "8.0.46"), "deprecated": True, "disabled": True},
                "mysql@8.4": formula("mysql@8.4", "8.4.13.1"),
            }
        )
        self.assertEqual(api.resolve("mysql", "8", ["8", "9"])["name"], "mysql@8.4")

    def test_a_removed_formula_is_retired_when_a_sibling_lists_a_newer_maintained_major(self):
        # postgresql@14.json answers 404 once Homebrew deletes it, and there is
        # no unversioned postgresql formula: the configured siblings name the family.
        api = FormulaAPI(documents={"postgresql@15": maintained_15()})
        with self.assertRaises(Retired) as raised:
            api.resolve("postgresql", "14", ["14", "15"])
        self.assertIsNone(raised.exception.formula)
        self.assertIsNone(raised.exception.disable_date)

    def test_a_major_above_every_maintained_formula_is_unavailable_not_retired(self):
        api = FormulaAPI(documents={"postgresql@15": maintained_15()})
        with self.assertRaisesRegex(Unavailable, "postgresql@20"):
            api.resolve("postgresql", "20", ["15", "20"])

    def test_a_formula_disabled_without_deprecation_has_only_its_disable_date(self):
        retired = postgresql("13", "13.23", disabled=True, disable_date="2026-03-01")
        api = FormulaAPI(documents={"postgresql@13": retired})
        with self.assertRaises(Retired) as raised:
            api.resolve("postgresql", "13", ["13"])
        self.assertIsNone(raised.exception.deprecation_date)
        self.assertEqual(raised.exception.disable_date, date(2026, 3, 1))

    def test_a_missing_formula_is_requested_from_the_network_once(self):
        api = FormulaAPI()
        api.missing.add("postgresql")
        with patch("native_packages.homebrew.urlopen") as network, self.assertRaises(Unavailable):
            api.get("postgresql")
        network.assert_not_called()


class PlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.config = self.directory / "services.json"
        write_json(
            self.config,
            {
                "services": {"postgresql": ["14", "15"]},
                "targets": [
                    {
                        "os": "darwin",
                        "arch": "arm64",
                        "runner": "macos-26",
                        "tags": ["arm64_sonoma"],
                        "engine": "homebrew",
                    }
                ],
            },
        )
        (self.directory / "metadata").mkdir()
        (self.directory / "api").mkdir()
        write_json(self.directory / "api/postgresql@15.json", maintained_15())

    def plan(self):
        arguments = cli.parser().parse_args(
            [
                "plan",
                "--output",
                str(self.directory / "plan.json"),
                "--metadata",
                str(self.directory / "metadata"),
                "--api-directory",
                str(self.directory / "api"),
            ]
        )
        with patch.object(cli, "CONFIG", self.config), redirect_stdout(io.StringIO()):
            cli.plan(arguments, today=TODAY)
        return read_json(self.directory / "plan.json")

    def lifecycle(self, document, major):
        [row] = [row for row in document["lifecycle"] if row["major"] == major]
        return row

    def test_a_retired_major_is_recorded_without_a_package_or_a_failure(self):
        write_json(self.directory / "api/postgresql@14.json", disabled_14())
        document = self.plan()
        self.assertEqual(document["unavailable"], [])
        self.assertEqual([row["major"] for row in document["packages"]], ["15"])
        self.assertEqual(
            self.lifecycle(document, "14"),
            {
                "service": "postgresql",
                "major": "14",
                "formula": "postgresql@14",
                "deprecationDate": "2025-11-12",
                "disableDate": "2026-11-30",
                "retired": True,
                "reason": "unsupported",
            },
        )

    def test_a_maintained_major_carries_the_dates_homebrew_announces(self):
        write_json(self.directory / "api/postgresql@14.json", disabled_14())
        self.assertEqual(
            self.lifecycle(self.plan(), "15"),
            {
                "service": "postgresql",
                "major": "15",
                "formula": "postgresql@15",
                "deprecationDate": "2027-11-11",
                "disableDate": "2028-11-11",
                "retired": False,
                "reason": None,
            },
        )

    def test_a_removed_formula_keeps_the_dates_its_archives_were_published_with(self):
        dates = {"deprecationDate": "2025-11-12", "disableDate": "2026-11-30"}
        write_json(
            self.directory / "metadata" / catalogue_key("darwin-arm64"),
            {"postgresql": {"14": {**entry("postgresql-14.25-darwin-arm64.tar.gz"), **dates}}},
        )
        row = self.lifecycle(self.plan(), "14")
        self.assertEqual({field: row[field] for field in dates}, dates)

    def test_a_removed_formula_nobody_dated_is_disabled_on_the_day_it_is_observed(self):
        row = self.lifecycle(self.plan(), "14")
        self.assertTrue(row["retired"])
        self.assertIsNone(row["formula"])
        self.assertIsNone(row["deprecationDate"])
        self.assertEqual(row["disableDate"], TODAY.isoformat())

    def test_a_retirement_never_announces_a_disable_date_after_the_run(self):
        # Disabled ahead of the date it announced: no update reaches the
        # archive from now on, so the published day is the observed one.
        early = {**disabled_14(), "disable_date": "2027-06-30"}
        write_json(self.directory / "api/postgresql@14.json", early)
        self.assertEqual(self.lifecycle(self.plan(), "14")["disableDate"], TODAY.isoformat())


def plan_with(lifecycle, packages=()):
    return {"packages": list(packages), "lifecycle": lifecycle}


def row(service, major, deprecated, disabled, *, retired=False):
    return {
        "service": service,
        "major": major,
        "formula": f"{service}@{major}",
        "deprecationDate": deprecated,
        "disableDate": disabled,
        "retired": retired,
        "reason": "unsupported" if retired else None,
    }


class CatalogueTests(unittest.TestCase):
    config = {
        "services": {"postgresql": ["14", "15"], "redis": ["8"]},
        "targets": [{"os": "darwin", "arch": "arm64"}, {"os": "windows", "arch": "x86_64"}],
    }
    retired_14 = row("postgresql", "14", "2025-11-12", "2026-11-30", retired=True)

    def test_a_retired_major_keeps_its_archives_on_every_platform_with_its_dates(self):
        frozen = {
            "darwin-arm64": {"postgresql": {"14": entry("postgresql-14.25-darwin-arm64.tar.gz")}},
            "windows-x86_64": {"postgresql": {"14": entry("postgresql-14.20-windows-x86_64.zip")}},
        }
        after = reconcile_catalogue(frozen, [], plan_with([self.retired_14]), self.config)
        for target, catalogue in frozen.items():
            self.assertEqual(
                after[target]["postgresql"]["14"],
                {
                    **catalogue["postgresql"]["14"],
                    "deprecationDate": "2025-11-12",
                    "disableDate": "2026-11-30",
                },
            )

    def test_a_planned_entry_keeps_only_the_archive_record_and_the_dates(self):
        stale = {**entry("postgresql-14.25-darwin-arm64.tar.gz"), "endOfLife": "2025-11-12"}
        after = reconcile_catalogue(
            {"darwin-arm64": {"postgresql": {"14": stale}}}, [], plan_with([self.retired_14]), self.config
        )
        self.assertEqual(
            set(after["darwin-arm64"]["postgresql"]["14"]),
            {"latest", "sha256", "filename", "deps", "deprecationDate", "disableDate"},
        )

    def test_a_rebuilt_major_publishes_its_announced_dates_and_an_undated_one_publishes_none(self):
        built = package()
        receipt = {**built, "sha256": "c" * 64, "verified_sha256": "c" * 64}
        after = reconcile_catalogue(
            {"darwin-arm64": {"postgresql": {"15": entry("postgresql-15.20-darwin-arm64.tar.gz")}}},
            [receipt],
            plan_with(
                [row("redis", "8", None, None), row("postgresql", "15", "2027-11-11", "2028-11-11")],
                [built],
            ),
            self.config,
        )
        redis = after["darwin-arm64"]["redis"]["8"]
        self.assertEqual((redis["deprecationDate"], redis["disableDate"]), (None, None))
        self.assertEqual(redis["sha256"], "c" * 64)
        self.assertEqual(after["darwin-arm64"]["postgresql"]["15"]["disableDate"], "2028-11-11")

    def test_a_major_outside_a_filtered_plan_keeps_what_it_was_published_with(self):
        dated = {**entry("postgresql-14.25-darwin-arm64.tar.gz"), "disableDate": "2026-11-30"}
        after = reconcile_catalogue(
            {"darwin-arm64": {"postgresql": {"14": dated}}}, [], plan_with([]), self.config
        )
        self.assertEqual(after["darwin-arm64"]["postgresql"]["14"], dated)

    def test_publication_keeps_a_retired_archive_and_republishes_its_dated_entry(self):
        frozen = "postgresql-14.25-darwin-arm64.tar.gz"
        store = MemoryStore(
            {
                catalogue_key("darwin-arm64"): json.dumps({"postgresql": {"14": entry(frozen)}}),
                catalogue_key("windows-x86_64"): "{}",
                frozen: "archive",
            }
        )
        store.reconcile_metadata(self.config, plan_with([self.retired_14]), [])
        self.assertIn(frozen, store.objects)
        self.assertEqual(store.deleted_batches, [])
        self.assertEqual(
            store.opened(catalogue_key("darwin-arm64"))["postgresql"]["14"]["disableDate"],
            "2026-11-30",
        )


class FakeTracker(IssueTracker):
    """Exercise the real reporting orchestration against an in-memory GitHub API."""

    def __init__(self, titles=(), *, label=True, label_error=None):
        super().__init__("fouteox/fadogen-binaries")
        self.issues = [{"title": title, "state": "closed"} for title in titles]
        self.label, self.label_error = label, label_error
        self.calls = []

    def invoke(self, arguments):
        self.calls.append(arguments)

        def answer(value, code=0, error=""):
            return subprocess.CompletedProcess(arguments, code, json.dumps(value), error)

        def fields():
            return [arguments[index + 1] for index, item in enumerate(arguments) if item == "-f"]

        endpoint = next(item for item in arguments if item.startswith("repos/"))
        if endpoint.endswith(f"/labels/{LABEL}"):
            if self.label_error:
                return answer(None, 1, self.label_error)
            return answer({"name": LABEL}) if self.label else answer(None, 1, "gh: Not Found (HTTP 404)")
        if endpoint.endswith("/labels"):
            self.label = True
            return answer({"name": LABEL})
        if endpoint.endswith("/issues"):
            values = dict(field.split("=", 1) for field in fields())
            self.issues.append({"title": values["title"], "body": values["body"], "state": "open"})
            return answer({"number": len(self.issues)})
        if "/issues?" in endpoint:
            page = int(endpoint.rsplit("page=", 1)[1])
            return answer(self.issues[(page - 1) * 100 : page * 100])
        raise AssertionError(f"Unexpected GitHub call: {arguments}")


class ReportTests(unittest.TestCase):
    retired_14 = row("postgresql", "14", "2025-11-12", "2026-11-30", retired=True)
    maintained_15 = row("postgresql", "15", "2027-11-11", "2028-11-11")

    def test_each_retired_major_opens_one_issue_with_the_published_date(self):
        tracker = FakeTracker()
        opened = report_retired([self.retired_14, self.maintained_15], tracker)
        self.assertEqual(opened, ["End of life: postgresql@14"])
        [issue] = tracker.issues
        self.assertIn('"disableDate": "2026-11-30"', issue["body"])
        self.assertIn("`postgresql@14`, is disabled, for the reason `unsupported`.", issue["body"])
        self.assertIn('remove `"14"` from `postgresql`', issue["body"])

    def test_an_issue_already_opened_and_closed_is_never_opened_again(self):
        tracker = FakeTracker([issue_title(self.retired_14)])
        self.assertEqual(report_retired([self.retired_14], tracker), [])
        self.assertEqual(len(tracker.issues), 1)

    def test_titles_are_read_past_the_first_page(self):
        tracker = FakeTracker(
            [f"Unrelated {number}" for number in range(100)] + [issue_title(self.retired_14)]
        )
        self.assertEqual(report_retired([self.retired_14], tracker), [])

    def test_the_label_is_created_once_when_missing(self):
        tracker = FakeTracker(label=False)
        report_retired([self.retired_14], tracker)
        self.assertTrue(tracker.label)
        self.assertEqual(sum(1 for call in tracker.calls if call[-1].startswith("description=")), 1)

    def test_an_unreadable_label_opens_no_issue(self):
        tracker = FakeTracker(label_error="gh: Bad credentials (HTTP 401)")
        with self.assertRaisesRegex(RuntimeError, "401"):
            report_retired([self.retired_14], tracker)
        self.assertEqual(tracker.issues, [])

    def test_nothing_retired_reaches_no_github_endpoint(self):
        tracker = FakeTracker()
        self.assertEqual(report_retired([self.maintained_15], tracker), [])
        self.assertEqual(tracker.calls, [])

    def test_a_removed_formula_explains_the_newer_major(self):
        tracker = FakeTracker()
        report_retired([{**self.retired_14, "formula": None, "reason": None}], tracker)
        self.assertIn("removed its formula and maintains a newer major", tracker.issues[0]["body"])

    def test_the_command_reports_the_plan_lifecycle(self):
        tracker = FakeTracker()
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.json"
            write_json(plan, plan_with([self.retired_14]))
            arguments = cli.parser().parse_args(
                ["report-retired", "--plan", str(plan), "--repository", "fouteox/fadogen-binaries"]
            )
            with patch.object(cli, "tracker", return_value=tracker), redirect_stdout(io.StringIO()):
                arguments.handler(arguments)
        self.assertEqual([issue["title"] for issue in tracker.issues], ["End of life: postgresql@14"])

    def test_an_invalid_repository_is_refused(self):
        with self.assertRaises(ValueError):
            IssueTracker("fouteox/fadogen-binaries; rm -rf")


if __name__ == "__main__":
    unittest.main()
