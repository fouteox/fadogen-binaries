"""Publication uses the complete remote catalogue even with a filtered local plan."""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.common import read_json, write_json
from native_packages.signature import PREFIX
from test_planning import package
from test_storage import MemoryStore, built, catalogue_key, entry

spec = importlib.util.spec_from_file_location("package_services", SCRIPTS / "package-services.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.config = self.directory / "services.json"
        write_json(
            self.config,
            {
                "services": {"redis": ["8"]},
                "targets": [{"os": "darwin", "arch": "arm64"}, {"os": "linux", "arch": "arm64"}],
            },
        )
        write_json(self.directory / "plan.json", {"packages": [package()], "lifecycle": []})
        (self.directory / "receipts").mkdir()

    def invoke(self, arguments):
        with chdir(self.directory), patch.object(cli, "CONFIG", self.config), redirect_stdout(io.StringIO()):
            args = cli.parser().parse_args(arguments)
            args.handler(args)

    def test_publication_reads_all_remote_targets_despite_an_incomplete_local_directory(self):
        retained = "redis-8.0.1-linux-arm64.tar.gz"
        remote = MemoryStore(
            {
                catalogue_key("darwin-arm64"): "{}",
                catalogue_key("linux-arm64"): json.dumps({"redis": {"8": entry(retained)}}),
                retained: "archive",
            }
        )
        incomplete = self.directory / catalogue_key("darwin-arm64")
        write_json(incomplete, {})
        with patch.object(cli, "store", return_value=remote):
            self.invoke(["publish-metadata", "--plan", "plan.json", "--receipts", "receipts"])
        self.assertIn(retained, remote.objects)
        # Read, read back after publication, then read again by the source cleanup.
        self.assertEqual(remote.get_counts[PREFIX + catalogue_key("linux-arm64")], 3)
        self.assertEqual(read_json(incomplete), {})
        self.assertFalse((self.directory / catalogue_key("linux-arm64")).exists())

    def test_publication_uploads_the_archives_beside_their_receipts(self):
        receipt = built(package(), self.directory / "receipts", "archive")
        write_json(self.directory / "receipts/redis-8-darwin-arm64.json", receipt)
        remote = MemoryStore({catalogue_key("darwin-arm64"): "{}", catalogue_key("linux-arm64"): "{}"})
        with patch.object(cli, "store", return_value=remote):
            self.invoke(["publish-metadata", "--plan", "plan.json", "--receipts", "receipts"])
        self.assertEqual(remote.objects[receipt["filename"]], "archive")
        published = json.loads(remote.objects[catalogue_key("darwin-arm64")])
        self.assertEqual(published["redis"]["8"]["filename"], receipt["filename"])

    def test_an_archive_that_does_not_upload_keeps_the_published_entry_and_fails_the_run(self):
        receipt = built(package(), self.directory / "receipts", "archive")
        write_json(self.directory / "receipts/redis-8-darwin-arm64.json", receipt)
        old = "redis-8.0.1-darwin-arm64.tar.gz"
        before = {"redis": {"8": entry(old)}}
        remote = MemoryStore(
            {
                catalogue_key("darwin-arm64"): json.dumps(before),
                catalogue_key("linux-arm64"): "{}",
                old: "archive",
            }
        )
        remote.failed_upload = receipt["filename"]
        with (
            patch.object(cli, "store", return_value=remote),
            self.assertRaisesRegex(RuntimeError, "not published: redis-8-darwin-arm64"),
        ):
            self.invoke(["publish-metadata", "--plan", "plan.json", "--receipts", "receipts"])
        self.assertEqual(json.loads(remote.objects[catalogue_key("darwin-arm64")]), before)
        self.assertIn(old, remote.objects)

    def test_publication_requires_both_plan_and_receipts(self):
        for arguments in [["publish-metadata"], ["publish-metadata", "--plan", "plan.json"]]:
            with (
                self.subTest(arguments=arguments),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                cli.parser().parse_args(arguments)

    def test_a_missing_receipt_directory_is_an_error_before_remote_access(self):
        remote = MemoryStore({})
        with (
            patch.object(cli, "store", return_value=remote),
            self.assertRaisesRegex(ValueError, "Receipt directory"),
        ):
            self.invoke(["publish-metadata", "--plan", "plan.json", "--receipts", "missing"])
        self.assertEqual(remote.calls, [])

    def test_local_preview_prunes_scope_without_remote_access(self):
        keep = entry("redis-8.0.1-linux-arm64.tar.gz")
        write_json(self.directory / catalogue_key("linux-arm64"), {"redis": {"7": {}, "8": keep}})
        retired = self.directory / catalogue_key("darwin-x86_64")
        write_json(retired, {"redis": {"8": keep}})
        with patch.object(cli, "store") as remote:
            self.invoke(["update-metadata", "--plan", "plan.json", "--receipts", "receipts"])
        remote.assert_not_called()
        self.assertFalse(retired.exists())
        self.assertEqual(read_json(self.directory / catalogue_key("linux-arm64")), {"redis": {"8": keep}})


if __name__ == "__main__":
    unittest.main()
