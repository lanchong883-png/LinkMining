import hashlib
import io
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
from openpyxl import Workbook, load_workbook

from linkmining import cli
from linkmining.collectors import SearchProviders
from linkmining.downloads import CollectionError, Download, public_address
from linkmining.parsers import map_record, normalize_url, parse


def workbook():
    buffer = io.BytesIO()
    book = Workbook()
    for sheet in (book.active, book.create_sheet("Second")):
        sheet.append(["Website", "Category"])
        sheet.append(["https://listing.example", "directory"])
    book.save(buffer)
    return buffer.getvalue()


class ParsingTest(unittest.TestCase):
    def test_formats_and_locators(self):
        cases = {
            "csv": (b"Website,Category\nhttps://listing.example,directory\n", "2", 1),
            "json": (b'{"nested":[{"website":"https://listing.example","category":"directory"}]}', '$["nested"][0]', 1),
            "markdown": (b"| website | category |\n| --- | --- |\n| [Listing](https://listing.example) | directory |\n", "3", 1),
            "html": (b'<main><ul><li><a href="https://listing.example">Listing</a></li></ul></main>', "list:0", 1),
            "xlsx": (workbook(), "Sheet!2", 2),
        }
        for kind, (contents, locator, count) in cases.items():
            with self.subTest(kind=kind):
                records, _ = parse(contents, kind, "https://source.example/file")
                self.assertEqual(len(records), count)
                self.assertEqual(records[0][0], locator)
                record, issue = map_record(records[0][1], "https://source.example/file")
                self.assertIsNone(issue)
                self.assertEqual(record[1], "listing.example")

    def test_configurable_json_mapping_preserves_original(self):
        contents = b'{"data":{"entries":[{"links":{"site":"https://nested.example"},"fee":"free"}]}}'
        records, _ = parse(contents, "json", "https://source.example/file", "data.entries")
        self.assertEqual(records[0][0], "data.entries[0]")
        self.assertEqual(records[0][1]["links"]["site"], "https://nested.example")
        resource, issue = map_record(records[0][1], "https://source.example/file",
                                     field_paths={"website_url": "links.site"})
        self.assertIsNone(issue)
        self.assertEqual(resource[1], "nested.example")

    def test_filtering(self):
        self.assertEqual(normalize_url("https://EXAMPLE.com:443/a?utm_source=test&item=1#submit"),
                         "https://example.com/a?item=1#submit")
        for address in ("https://127.0.0.1", "http://[::1]", "https://169.254.169.254", "http://[::ffff:127.0.0.1]"):
            with self.assertRaisesRegex(CollectionError, "non_public_address"):
                public_address(address)
        with self.assertRaisesRegex(CollectionError, "unsupported_format_pdf"):
            parse(b"%PDF", "pdf", "https://source.example/doc.pdf")
        self.assertEqual(cli.safe_cell(" =danger"), "' =danger")

    def test_provider_timeout_is_retriable(self):
        def timeout(request):
            raise httpx.ReadTimeout("fixture timeout", request=request)

        with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
            with self.assertRaisesRegex(CollectionError, "provider_transport_failure") as failure:
                SearchProviders(client).github("fixture", 0, {"results_per_page": 10})
        self.assertTrue(failure.exception.retry)

    def test_config(self):
        settings, _ = cli.configuration(Path("config/queries.toml"))
        self.assertGreaterEqual(len(set(settings["google"])), 30)
        self.assertGreaterEqual(len(set(settings["github"])), 20)


@unittest.skipUnless(os.environ.get("LINKMINING_TEST_URL"), "requires local Wrangler")
class CloudIntegrationTest(unittest.TestCase):
    def test_both_channels_recovery_provenance_and_exports(self):
        with httpx.Client(timeout=15) as client:
            worker = cli.Worker(client, os.environ["LINKMINING_TEST_URL"], os.environ["LINKMINING_TOKEN"])
            self.assertTrue(worker.request("GET", "/health")["ok"])
            self.assertEqual(client.get(worker.url + "/health").status_code, 401)
            _, config = cli.configuration(Path("config/queries.toml"))
            fixture_csv = b"Website,Category,Submit URL,Pricing,Dofollow\nhttps://listing.example,directory,/submit,free,yes\nhttps://listing.example,directory,/other,,\ninvalid,directory,,,\n"
            fixtures = {
                "https://index.example/list.csv": fixture_csv,
                "https://raw.githubusercontent.com/example/demo/commit/data.csv": fixture_csv,
                "https://index.example/broken.json": b"not valid json",
            }

            def fake_download(url, cached):
                if cached and cached["etag"] == '"v1"':
                    return Download(b"", url, "", unchanged=True)
                return Download(fixtures[url], url, "application/octet-stream", etag='"v1"')

            def fake_api(request):
                path = request.url.path
                if request.url.host == "serpapi.com":
                    return httpx.Response(200, json={"organic_results": [
                        {"link": "https://index.example/list.csv", "position": 1},
                        {"link": "https://index.example/broken.json", "position": 2},
                    ]})
                if path == "/search/repositories":
                    return httpx.Response(200, json={"items": [{"id": 42, "full_name": "example/demo", "html_url": "https://github.com/example/demo"}]})
                if path.endswith("/commits/main"):
                    return httpx.Response(200, json={"sha": "commit", "commit": {"tree": {"sha": "tree"}}})
                if path.endswith("/git/trees/tree"):
                    return httpx.Response(200, json={"tree": [{"path": "data.csv", "type": "blob"}]})
                if path.endswith("/releases"):
                    return httpx.Response(200, json=[])
                if path == "/repos/example/demo":
                    return httpx.Response(200, json={"full_name": "example/demo", "default_branch": "main"})
                raise AssertionError(path)

            with httpx.Client(transport=httpx.MockTransport(fake_api)) as upstream:
                providers = SearchProviders(upstream)
                jobs = [cli.job("search", {"channel": name, "query": "directory list"}) for name in ("google", "github")]
                run = cli.start(worker, "all", config, jobs)
                real_batch = cli.batch

                def interrupt(*args, **kwargs):
                    real_batch(*args, **kwargs)
                    if kwargs.get("payload", {}).get("snapshot"):
                        raise KeyboardInterrupt

                with patch.dict(os.environ, {"SERPAPI_KEY": "test-key"}), patch("linkmining.cli.fetch", side_effect=fake_download):
                    with patch("linkmining.cli.batch", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                        cli.work(worker, providers, run)
                    report = cli.work(worker, providers, run)
                    again = cli.start(worker, "all", config, jobs)
                    rerun = cli.work(worker, providers, again)
            self.assertEqual(report["metrics"], rerun["metrics"])
            self.assertEqual(report["metrics"], {"discoveries": 3, "assets": 3, "records": 6, "isolated": 2, "resources": 2, "resource_observations": 4})
            self.assertIn("invalid_asset", {entry["error"] for entry in report["errors"]})
            resources = list(cli.rows(worker, {"domain": "listing.example", "source": "github"}))
            self.assertEqual(len(resources), 2)
            self.assertTrue(all(len(item["sources"]) == 2 for item in resources))
            expected_entries = {"https://listing.example/submit", "https://listing.example/other"}
            self.assertEqual({item["submission_url"] for item in resources}, expected_entries)
            covered = sum(len({entry["source_id"] for entry in item["sources"]}) for item in resources)
            self.assertEqual(covered, len(expected_entries) * 2)
            self.assertEqual(report["metrics"]["resource_observations"] - len(resources), 2)
            self.assertEqual(sum(error["error"] == "invalid_asset" for error in report["errors"]), 1)
            payload = worker.request("GET", f"/assets/{hashlib.sha256(fixture_csv).hexdigest()}", raw=True)
            self.assertEqual(payload, fixture_csv)
            with tempfile.TemporaryDirectory() as tmp:
                for kind in ("csv", "xlsx"):
                    output = Path(tmp) / f"resources.{kind}"
                    cli.export(worker, {"domain": "listing.example"}, output, kind)
                    if kind == "csv":
                        self.assertEqual(len(output.read_text().splitlines()), 3)
                    else:
                        book = load_workbook(output, read_only=True)
                        self.assertEqual(len(list(book.active.values)), 3)
                        book.close()

    def test_upload_before_registration_and_new_asset_version(self):
        with httpx.Client(timeout=15) as client:
            worker = cli.Worker(client, os.environ["LINKMINING_TEST_URL"], os.environ["LINKMINING_TOKEN"])
            _, config = cli.configuration(Path("config/queries.toml"))
            unique = uuid.uuid4().hex
            host = f"{unique}.example"
            url = f"https://index.example/{unique}.csv"
            v1 = f"Website,Price\nhttps://{host},free\n".encode()
            v2 = f"Website,Price\nhttps://{host},paid\n".encode()
            queued = [cli.job("import", {"channel": "google", "query": "example",
                                         "results": [{"link": url}]})]
            providers = SearchProviders(client)
            run = cli.start(worker, "import", config, queued)
            real_batch = cli.batch

            def interrupt_registration(*args, **kwargs):
                if kwargs.get("payload", {}).get("snapshot"):
                    raise KeyboardInterrupt
                return real_batch(*args, **kwargs)

            with patch("linkmining.cli.fetch", return_value=Download(v1, url, "text/csv", etag='"version1"')):
                with patch("linkmining.cli.batch", side_effect=interrupt_registration), self.assertRaises(KeyboardInterrupt):
                    cli.work(worker, providers, run)
                self.assertEqual(worker.request("GET", f"/runs/{run}")["metrics"]["assets"], 0)
                self.assertEqual(worker.request("GET", f"/assets/{hashlib.sha256(v1).hexdigest()}", raw=True), v1)
                self.assertEqual(cli.work(worker, providers, run)["metrics"]["resources"], 1)
            run2 = cli.start(worker, "import", config, queued)
            with patch("linkmining.cli.fetch", return_value=Download(v2, url, "text/csv", etag='"version2"')) as downloader:
                self.assertEqual(cli.work(worker, providers, run2)["metrics"]["resources"], 1)
                self.assertEqual(downloader.call_args.args[1]["etag"], '"version1"')
            resource, = list(cli.rows(worker, {"domain": host}))
            self.assertEqual({entry["asset_hash"] for entry in resource["sources"]},
                             {hashlib.sha256(body).hexdigest() for body in (v1, v2)})
            self.assertEqual({entry["claims"]["pricing"] for entry in resource["sources"]}, {"free", "paid"})

    def test_retry_state(self):
        with httpx.Client(timeout=15) as client:
            worker = cli.Worker(client, os.environ["LINKMINING_TEST_URL"], os.environ["LINKMINING_TOKEN"])
            _, config = cli.configuration(Path("config/queries.toml"))
            run = cli.start(worker, "github", config, [cli.job("search", {"channel": "github", "query": "quota"})])
            provider = SearchProviders(client)
            with patch.object(provider, "github", side_effect=CollectionError("provider_http_429", retry=True, delay=60)):
                report = cli.work(worker, provider, run)
            self.assertEqual(report["jobs"], [{"kind": "search", "state": "retry", "count": 1}])
            self.assertEqual(report["errors"][0]["attempts"], 1)
            self.assertIsNone(worker.request("GET", f"/runs/{run}/jobs")["job"])


if __name__ == "__main__":
    unittest.main()
