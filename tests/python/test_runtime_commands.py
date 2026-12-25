"""The commands only a publication runs, which no pull request build reaches."""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.common import write_json
from runtime_packages.catalogues import catalogue_name
from runtime_packages.php import source_key
from test_runtime_catalogues import CORRESPONDING, package
from test_storage import MemoryStore, built

spec = importlib.util.spec_from_file_location("package_runtimes", SCRIPTS / "package-runtimes.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class RuntimeCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def invoke(self, *arguments):
        printed = io.StringIO()
        with (
            chdir(self.directory),
            patch.object(sys, "argv", ["package-runtimes.py", *arguments]),
            redirect_stdout(printed),
        ):
            cli.main()
        return json.loads(printed.getvalue())

    def test_a_php_build_stages_the_sources_the_bucket_does_not_serve(self):
        for entry in CORRESPONDING:
            source = self.directory / ".cache/php-build/corresponding" / source_key(entry)
            source.parent.mkdir(parents=True)
            source.write_bytes(entry["file"].encode())
        served, *lacking = map(source_key, CORRESPONDING)
        row = package("php") | {"id": "php-8.5-linux-arm64", "engine": "spc"}
        write_json(self.directory / "runtime-plan.json", {"packages": [row], "catalogues": {}})
        write_json(
            self.directory / f"dist/runtimes/{row['id']}.json", {"corresponding_sources": CORRESPONDING}
        )

        with (
            patch.object(cli, "validate_php_receipt", side_effect=lambda row, *_, **__: row),
            patch(
                "native_packages.storage._open_public", lambda key, _: io.BytesIO() if key == served else None
            ),
        ):
            printed = self.invoke("stage-sources", "--id", row["id"])

        self.assertEqual(printed, {"staged": lacking})
        staged = self.directory / "dist/php-sources"
        for key in lacking:
            self.assertEqual((staged / key).read_bytes(), Path(key).name.encode())
        self.assertFalse((staged / served).exists())

    def test_a_publication_uploads_the_archives_then_switches_the_catalogue(self):
        row = package() | {"id": "composer"}
        receipts = self.directory / "dist/runtimes"
        receipts.mkdir(parents=True)
        receipt = built(row, receipts, "archive")
        write_json(receipts / f"{row['id']}.json", receipt)
        write_json(self.directory / "runtime-plan.json", {"packages": [row], "tools": ["composer"]})
        bucket = MemoryStore({catalogue_name(row): "{}"})
        bucket.objects[catalogue_name(row)] = "{}"

        with patch.object(cli, "store", return_value=bucket):
            printed = self.invoke("publish-metadata")

        self.assertEqual(printed["failed"], {})
        self.assertIn(receipt["filename"], bucket.objects)
        # One that is not sealed goes with the retired catalogues.
        self.assertNotIn(catalogue_name(row), bucket.objects)
        published = bucket.opened(catalogue_name(row))
        self.assertEqual(published["filename"], receipt["filename"])


if __name__ == "__main__":
    unittest.main()
