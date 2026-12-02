import gzip
import hashlib
import io
import json
import os
import ssl
import tempfile
import time
import unittest
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from openpyxl import Workbook, load_workbook

import linkmining.conditions as conditions
import linkmining.downloads as downloads
import linkmining.entries as entries
import linkmining.evaluation as evaluation
import linkmining.health as health
import linkmining.merge as merge
import linkmining.plan as plan
import linkmining.verify as verify
from linkmining import cli
from linkmining.collectors import SearchProviders
from linkmining.downloads import (
    CollectionError,
    Download,
    parse_robots,
    public_address,
    robots_allowed,
    set_request_delay,
    throttle,
)
from linkmining.parsers import infer_category, map_record, normalize_url, parse


def workbook():
    buffer = io.BytesIO()
    book = Workbook()
    for sheet in (book.active, book.create_sheet("Second")):
        sheet.append(["Website", "Category"])
        sheet.append(["https://listing-site.com", "directory"])
    book.save(buffer)
    return buffer.getvalue()


class ParsingTest(unittest.TestCase):
    def test_formats_and_locators(self):
        cases = {
            "csv": (b"Website,Category\nhttps://listing-site.com,directory\n", "2", 1),
            "json": (b'{"nested":[{"website":"https://listing-site.com","category":"directory"}]}', '$["nested"][0]', 1),
            "markdown": (b"| website | category |\n| --- | --- |\n| [Listing](https://listing-site.com) | directory |\n", "3", 1),
            "html": (b'<main><ul><li><a href="https://listing-site.com">Listing</a></li></ul></main>', "list:0", 1),
            "xlsx": (workbook(), "Sheet!2", 2),
        }
        for kind, (contents, locator, count) in cases.items():
            with self.subTest(kind=kind):
                records, _ = parse(contents, kind, "https://source.example/file")
                self.assertEqual(len(records), count)
                self.assertEqual(records[0][0], locator)
                record, issue = map_record(records[0][1], "https://source.example/file")
                self.assertIsNone(issue)
                self.assertEqual(record[1], "listing-site.com")

    def test_configurable_json_mapping_preserves_original(self):
        contents = b'{"data":{"entries":[{"links":{"site":"https://nested-site.com"},"fee":"free"}]}}'
        records, _ = parse(contents, "json", "https://source.example/file", "data.entries")
        self.assertEqual(records[0][0], "data.entries[0]")
        self.assertEqual(records[0][1]["links"]["site"], "https://nested-site.com")
        resource, issue = map_record(records[0][1], "https://source.example/file",
                                     field_paths={"website_url": "links.site"})
        self.assertIsNone(issue)
        self.assertEqual(resource[1], "nested-site.com")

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

    def test_page_relevance_separates_lists_from_articles(self):
        config = {"min_page_hosts": 8, "min_page_host_ratio": 0.25}

        def prepared(hosts):
            return [[str(index), str(index), "{}",
                     ("id", host, "unknown", "https://site.example/", None, None, None, {}), None]
                    for index, host in enumerate(hosts)]

        listing = prepared([f"site{index}.example" for index in range(20)])
        self.assertTrue(cli.page_relevant("html", listing, config))
        article = prepared(["a.example", "b.example", "c.example"] * 40)
        self.assertFalse(cli.page_relevant("html", article, config))
        self.assertFalse(cli.page_relevant("markdown", article, config))
        self.assertTrue(cli.page_relevant("csv", article, config))
        self.assertTrue(cli.page_relevant("html", prepared([]), config))

    def test_category_inference(self):
        self.assertEqual(infer_category("guest post sites list"), "guest_post")
        self.assertEqual(infer_category("free backlink sites list"), "backlink_list")
        self.assertEqual(infer_category("startup directories list"), "directory")
        self.assertEqual(infer_category("profile creation sites list"), "profile")
        self.assertEqual(infer_category("forum posting sites list"), "forum")
        self.assertEqual(infer_category(""), "unknown")
        self.assertEqual(infer_category("", "https://source.example/guest-posting-sites"), "guest_post")

    def test_source_category_text_is_normalized(self):
        """A source `category` column holds free text; it must never become the category verbatim."""
        record, issue = map_record(
            {"Website": "https://marketing-tools.com", "Category": "ai tool directory"},
            "https://source.example/list.csv",
        )
        self.assertIsNone(issue)
        self.assertEqual(record[2], "directory")

        record, issue = map_record(
            {
                "Website": "https://agency-blog.com",
                "Category": "marketing seo branding digital marketing content strategy",
            },
            "https://source.example/list.csv",
        )
        self.assertIsNone(issue)
        # No rule matches a pure domain description, so it degrades to unknown instead of a sentence.
        self.assertEqual(record[2], "unknown")
        self.assertLessEqual(len(record[2].split()), 2)

    def test_resource_identity_ignores_category(self):
        """One site found through two queries is one opportunity, not one per query."""
        forum, _ = map_record(
            {"Website": "https://dev-community.com"}, "https://source.example/a.csv", category="forum"
        )
        profile, _ = map_record(
            {"Website": "https://dev-community.com"}, "https://source.example/b.csv", category="profile"
        )
        self.assertEqual(forum[0], profile[0])

    def test_www_and_bare_hosts_share_one_identity(self):
        with_www, _ = map_record({"Website": "https://www.site-name.com"}, "https://source.example/a.csv")
        bare, _ = map_record({"Website": "https://site-name.com"}, "https://source.example/b.csv")
        self.assertEqual(with_www[0], bare[0])
        self.assertEqual(with_www[1], "site-name.com")

    def test_placeholder_and_telegram_hosts_are_rejected(self):
        """Template rows and Telegram channels are not link opportunities."""
        for host in ("https://example2.com", "https://listing.example", "https://t.me/somebot"):
            with self.subTest(host=host):
                record, issue = map_record({"Website": host}, "https://source.example/list.csv")
                self.assertIsNone(record)
                self.assertIn(issue, {"placeholder_host", "source_or_platform_link"})

    def test_platform_stores_and_marketplaces_are_not_opportunities(self):
        """A thread, a store listing, a blob and a product page are noise, not submission targets."""
        for host in (
            "https://reddit.com/r/IMadeThis/",
            "https://nick-nolan.medium.com/a-growing-list",
            "https://chrome.google.com/webstore/detail/redux-devtools/abcdef",
            "https://ghcr.io/v2/homebrew/core/imagemagick/blobs/sha256:8811",
            "https://amazon.com/dp/1942788002",
            "https://rapidapi.com/someuser/api/some-api",
        ):
            with self.subTest(host=host):
                record, issue = map_record({"Website": host}, "https://source.example/list.csv")
                self.assertIsNone(record)
                self.assertEqual(issue, "non_opportunity_host")

    def test_lookalike_hosts_are_not_swallowed_by_the_suffix_rule(self):
        """Suffix matching must not reject sites that merely end with a blocked name."""
        for host in ("https://notamazon.com", "https://myreddit.com", "https://google.com"):
            with self.subTest(host=host):
                record, issue = map_record({"Website": host}, "https://source.example/list.csv")
                self.assertIsNotNone(record, issue)

    def test_xlsx_sources_are_compacted_within_excel_limit(self):
        """A site listed by hundreds of sources still has to produce a valid XLSX cell."""
        entries = [
            {"locator": f"source-file-{index}/row-{index}", "claims": {"pricing": "free", "dr": 50}}
            for index in range(600)
        ]
        raw = json.dumps(entries)
        self.assertGreater(len(raw), 32_767)

        compacted = cli.compact_sources(raw)
        self.assertLessEqual(len(compacted), 32_767)
        parsed = json.loads(compacted)
        self.assertEqual(parsed["total"], 600)
        self.assertLessEqual(parsed["shown"], 5)
        self.assertTrue(parsed["entries"])

        small = json.dumps(entries[:2])
        self.assertEqual(cli.compact_sources(small), small)

    def test_robots_rules(self):
        rules = parse_robots("User-agent: *\nDisallow: /private\nAllow: /private/ok\n")
        downloads._ROBOTS["https://robots.example"] = rules
        self.addCleanup(downloads._ROBOTS.pop, "https://robots.example", None)
        self.assertFalse(robots_allowed("https://robots.example/private/x"))
        self.assertTrue(robots_allowed("https://robots.example/private/ok"))
        self.assertTrue(robots_allowed("https://robots.example/public"))
        downloads._ROBOTS["https://agent.example"] = parse_robots("User-agent: Googlebot\nDisallow: /\n")
        self.addCleanup(downloads._ROBOTS.pop, "https://agent.example", None)
        self.assertTrue(robots_allowed("https://agent.example/anything"))

    def test_request_throttle_waits_between_same_host(self):
        set_request_delay(0.05)
        self.addCleanup(set_request_delay, 0)
        start = time.monotonic()
        throttle("throttle.example")
        throttle("throttle.example")
        self.assertGreaterEqual(time.monotonic() - start, 0.045)

    def test_host_header_omits_the_default_port(self):
        """Host 带 `:443` 会被 nginx 301 回规范域名，而 Location 又是自己——原地打转。"""
        connection = downloads.PublicConnection("example.com", 443, "93.184.216.34", True)
        self.assertEqual(connection.default_port, 443)
        connection.putrequest("GET", "/", skip_accept_encoding=True)
        request = "\r\n".join(
            item.decode() if isinstance(item, bytes) else item for item in connection._buffer
        )
        self.assertIn("Host: example.com", request)
        self.assertNotIn("example.com:443", request)

    def test_compressed_body_is_decoded_instead_of_failing(self):
        """服务器无视 Accept-Encoding: identity 时仍会压缩，内容本身是好的。"""
        raw = b"<html>hello</html>"
        self.assertEqual(downloads._decode_body(gzip.compress(raw), "gzip"), raw)
        self.assertEqual(downloads._decode_body(raw, "identity"), raw)
        self.assertEqual(downloads._decode_body(raw, ""), raw)
        with self.assertRaises(CollectionError):
            downloads._decode_body(raw, "br")

    def test_redirect_to_the_same_url_is_a_loop_not_a_limit(self):
        class FakeHeaders:
            @staticmethod
            def get_all(name):
                return []

        class FakeResponse:
            status = 301
            headers = FakeHeaders()

            def getheader(self, name, default=None):
                return "https://loop.example/" if name == "Location" else default

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=0):
                return b""

        class FakeConnection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return FakeResponse()

            def close(self):
                pass

        target = urlsplit("https://loop.example/")
        with patch.object(downloads, "public_address", return_value=(target, 443, "1.2.3.4")), \
                patch.object(downloads, "PublicConnection", FakeConnection):
            with self.assertRaises(CollectionError) as caught:
                downloads.fetch("https://loop.example/", robots=False)
        self.assertEqual(str(caught.exception), "redirect_loop")

    def test_non_ascii_redirect_location_is_repaired(self):
        """`Location` 里的 UTF-8 被 Latin-1 解成乱码时，要还原再跳。

        `chrome.google.com` 的 301 把标题里的 `–` 放进 Location，按 Latin-1 解出来
        是 `â`；拿这串去请求要么 404、要么在 `encode('ascii')` 上崩掉，整条链被记成
        `invalid_url`——一个活得好好的站，因为我们读不懂一个破折号。
        """
        mojibake = "–".encode().decode("latin-1")
        self.assertEqual(downloads._header_text(mojibake), "–")
        # 本来就是 ASCII 的原样返回
        self.assertEqual(downloads._header_text("https://a.example/x"), "https://a.example/x")
        self.assertIsNone(downloads._header_text(None))

    def test_request_target_percent_encodes_non_ascii(self):
        """请求行最后要 `encode('ascii')`，非 ASCII 必须先百分号编码。"""
        target = downloads._request_target(urlsplit("https://a.example/路径/x?q=值&a=1"))
        self.assertIn("%E8%B7%AF%E5%BE%84", target)
        self.assertIn("q=%E5%80%BC", target)
        # 已经编码过的不许二次编码
        again = downloads._request_target(urlsplit("https://a.example/a%20b?x=%2F"))
        self.assertIn("/a%20b", again)
        self.assertIn("x=%2F", again)

    def test_request_headers_look_like_a_client(self):
        """请求头不能太"裸"——否则某些 WAF 直接挂起不应答。

        `www.canada.ca` 实测：只发 `Host` + `User-Agent` + `Accept-Encoding: identity`
        时连 30 秒不吐一个字，最后被记成 `transport_failure`（"连不上"）；补上
        `Accept` / `Connection` 并把编码声明改成 `gzip, deflate` 就立刻 200。
        这不是"站点坏了"，是我们的请求不像客户端。
        """
        seen = {}

        class FakeHeaders:
            @staticmethod
            def get_all(name):
                return []

        class FakeResponse:
            status = 200
            headers = FakeHeaders()

            def getheader(self, name, default=None):
                return "text/html" if name == "Content-Type" else default

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=0):
                return b"<html>ok</html>"

        class FakeConnection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path, headers=None):
                seen.update(headers or {})

            def getresponse(self):
                return FakeResponse()

            def close(self):
                pass

        target = urlsplit("https://plain.example/")
        with patch.object(downloads, "public_address", return_value=(target, 443, "1.2.3.4")), \
                patch.object(downloads, "PublicConnection", FakeConnection):
            downloads.fetch("https://plain.example/", robots=False)
        self.assertEqual(seen["Accept"], "*/*")
        self.assertEqual(seen["Connection"], "keep-alive")
        # 不能声明解不了的编码：br/zstd 会变成 unsupported_content_encoding
        self.assertEqual(seen["Accept-Encoding"], "gzip, deflate")

    def test_compressed_body_is_decoded_within_the_size_cap(self):
        """声明了 gzip 就得能解，而且解压结果不能无限膨胀。"""
        import gzip as _gzip
        import zlib as _zlib
        payload = b"<html>" + b"x" * 5000 + b"</html>"
        # gzip 是带头的流，zlib 是裸 deflate 包装——两者不能混用 wbits
        self.assertEqual(downloads._decode_body(_gzip.compress(payload), "gzip"), payload)
        self.assertEqual(downloads._decode_body(_zlib.compress(payload), "deflate"), payload)
        # 压缩炸弹：解压后超过上限就停手，不把内存吃光
        bomb = _gzip.compress(b"\0" * (downloads.MAX_BYTES + 1024))
        with self.assertRaises(CollectionError) as caught:
            downloads._decode_body(bomb, "gzip")
        self.assertEqual(caught.exception.code, "asset_too_large")

    def test_tls_failure_retries_without_verification_once(self):
        """证书有问题的站内容仍是公开的，降级重试一次，而不是直接放弃。"""
        attempts = []

        class FakeHeaders:
            @staticmethod
            def get_all(name):
                return []

        class FakeResponse:
            status = 200
            headers = FakeHeaders()

            def getheader(self, name, default=None):
                return "text/html" if name == "Content-Type" else default

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=0):
                return b"<html>ok</html>"

        class FakeConnection:
            def __init__(self, host, port, address, tls, timeout=15, insecure=False):
                attempts.append(insecure)

            def request(self, *args, **kwargs):
                if not attempts[-1]:
                    raise ssl.SSLCertVerificationError(1, "certificate verify failed")

            def getresponse(self):
                return FakeResponse()

            def close(self):
                pass

        target = urlsplit("https://cert.example/")
        with patch.object(downloads, "public_address", return_value=(target, 443, "1.2.3.4")), \
                patch.object(downloads, "PublicConnection", FakeConnection):
            page = downloads.fetch("https://cert.example/", robots=False)
        self.assertEqual(page.body, b"<html>ok</html>")
        self.assertEqual(attempts, [False, True])
        # 降级必须留痕：静默降级等于我们对一批站悄悄不校验证书，
        # 谁也不知道哪些结论是在这个前提下得出的。
        self.assertTrue(page.tls_unverified)

    def test_verified_fetch_is_not_flagged(self):
        """正常校验通过的抓取不能被标成降级——否则这个标记就没有区分力。"""
        class FakeHeaders:
            @staticmethod
            def get_all(name):
                return []

        class FakeResponse:
            status = 200
            headers = FakeHeaders()

            def getheader(self, name, default=None):
                return "text/html" if name == "Content-Type" else default

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=0):
                return b"<html>ok</html>"

        class FakeConnection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return FakeResponse()

            def close(self):
                pass

        target = urlsplit("https://good.example/")
        with patch.object(downloads, "public_address", return_value=(target, 443, "1.2.3.4")), \
                patch.object(downloads, "PublicConnection", FakeConnection):
            page = downloads.fetch("https://good.example/", robots=False)
        self.assertFalse(page.tls_unverified)

    def test_github_web_search_and_repository(self):
        def respond(request):
            if request.url.path == "/search":
                return httpx.Response(200, text='{"hl_name":"owner/repo-a"}')
            if request.url.path == "/owner/repo-a":
                return httpx.Response(200, text='<a href="/owner/repo-a/blob/main/README.md">R</a>'
                                                '<a href="/owner/repo-a/blob/main/data.csv">D</a>'
                                                '<a href="/owner/repo-a/blob/main/logo.png">P</a>')
            raise AssertionError(str(request.url))

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            providers = SearchProviders(client)
            items, has_next = providers.github_web("backlink", 0, {"results_per_page": 10})
            metadata, files = providers.repository_web({"full_name": "owner/repo-a"}, 10)
        self.assertEqual(items, [{"id": "owner/repo-a", "full_name": "owner/repo-a",
                                  "html_url": "https://github.com/owner/repo-a"}])
        self.assertFalse(has_next)
        self.assertEqual(metadata["method"], "public_web")
        self.assertEqual([item["identity"] for item in files], ["README.md", "data.csv"])
        self.assertEqual(files[0]["url"], "https://raw.githubusercontent.com/owner/repo-a/HEAD/README.md")

    def test_relative_links_resolve_against_source(self):
        record, issue = map_record({"Website": "/directories/example"}, "https://source.example/list")
        self.assertIsNone(record)
        self.assertEqual(issue, "source_or_platform_link")
        record, issue = map_record({"Website": "https://other-site.com", "Submit URL": "/apply"},
                                   "https://source.example/list")
        self.assertIsNone(issue)
        self.assertEqual(record[4], "https://other-site.com/apply")

    def test_xlsx_sheets_without_url_column_are_skipped(self):
        buffer = io.BytesIO()
        book = Workbook()
        sheet = book.active
        sheet.title = "Codes"
        sheet.append(["Commodity Code", "Description"])
        for index in range(50):
            sheet.append([f"C{index}", f"Item {index}"])
        book.save(buffer)
        records, _ = parse(buffer.getvalue(), "xlsx", "https://source.example/codes.xlsx")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][0], "Codes!header")

    def test_xlsx_keeps_sheets_with_urls_under_unusual_headers(self):
        buffer = io.BytesIO()
        book = Workbook()
        sheet = book.active
        sheet.title = "List"
        sheet.append(["Home Page", "Note"])
        sheet.append(["https://kept-site.com", "ok"])
        book.save(buffer)
        records, _ = parse(buffer.getvalue(), "xlsx", "https://source.example/list.xlsx")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][0], "List!2")

    def test_markdown_links_to_data_files_are_followed(self):
        body = b"# List\n\n- [Sites](https://files-site.com/sites.csv)\n- [Site](https://example.com)\n"
        _, related = parse(body, "markdown", "https://source.example/README.md")
        self.assertEqual(related, ["https://files-site.com/sites.csv"])


class EntryDiscoveryTest(unittest.TestCase):
    """站点性质判定与按能力发现入口。

    性质不能来自发现它的查询：从 "guest post sites list" 里找到的医疗企业站并不接受投稿。

    能力分两类，判定逻辑不同：
    - 投稿类（article/directory/product/forum）看路径，路径本身就点名了动作
    - 自建类（blog/page/promo）和 profile 必须看锚文本，因为 `/signup` 每个 SaaS 都有
    """

    def test_directory_entry_is_found(self):
        html = """
        <html><body>
          <a href="/startups/alpha">Alpha</a>
          <a href="/startups/beta">Beta</a>
          <a href="/submit">Submit Startup</a>
          <a href="/newsletter">Newsletter</a>
        </body></html>
        """
        kind, capability, entry, score, capabilities = entries.discover(html, "https://betalist.com/")
        self.assertEqual(kind, "directory")
        self.assertEqual(entry, "https://betalist.com/submit")
        self.assertEqual(score, 3)
        self.assertIn(capability, {"product", "directory"})
        self.assertIn("directory", capabilities)

    def test_get_listed_counts_as_directory_entry(self):
        html = """
        <html><body>
          <a href="/get-listed">Get Listed</a>
          <a href="/about">About</a>
        </body></html>
        """
        kind, capability, entry, _, _ = entries.discover(html, "https://bbb.org/")
        self.assertEqual(kind, "directory")
        self.assertEqual(capability, "directory")
        self.assertEqual(entry, "https://bbb.org/get-listed")

    def test_article_entry_is_found(self):
        html = """
        <html><body>
          <a href="/blog/write-for-us/">Write for us</a>
          <a href="/about">About</a>
        </body></html>
        """
        kind, capability, entry, _, _ = entries.discover(html, "https://acodez.in/")
        self.assertEqual(kind, "editorial")
        self.assertEqual(capability, "article")
        self.assertEqual(entry, "https://acodez.in/blog/write-for-us/")

    def test_product_entry_is_found(self):
        html = """
        <html><body>
          <a href="/submit-product">Submit your product</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://launch-list.com/")
        self.assertEqual(capability, "product")
        self.assertEqual(entry, "https://launch-list.com/submit-product")

    def test_one_url_is_one_entry_even_when_two_capabilities_match(self):
        """`directory` 和 `product` 的词表重叠，同一个 URL 不能记两行。

        "Submit a Tool" 同时命中两边（`directory.anchor` 收 tool、`product.anchor` 也收 tool），
        以前会按两个能力各存一行。库里实测 1448 行有 431 行是这种重复，`directory` 583 行
        里 393 行是 product 那行的影子——"这个站有几个入口"会被算成两个，实际只有一个表单。
        完整能力列表由 `resources.capabilities` 保存，所以去重不丢信息。
        """
        html = """
        <html><body>
          <a href="/submit">Submit a Tool</a>
          <a href="/about">About</a>
        </body></html>
        """
        verdict = entries.analyze(html, "https://tooldirs.example.com/")
        urls = [row["url"] for row in verdict["entries"]]
        self.assertEqual(urls, ["https://tooldirs.example.com/submit"])
        self.assertEqual(len(urls), len(set(urls)))
        # 只留一行，但两个能力都还在 resources.capabilities 里。
        self.assertEqual(verdict["entries"][0]["capability"], "product")
        self.assertEqual(json.loads(verdict["capabilities"]), ["product", "directory"])

    def test_self_serve_capabilities_need_anchor_text(self):
        """`/signup` 每个 SaaS 都有，不能凭它断定能建博客。"""
        signup_only = """
        <html><body>
          <a href="/signup">Sign up</a>
          <a href="/pricing">Pricing</a>
        </body></html>
        """
        _, capability, entry, _, capabilities = entries.discover(signup_only, "https://tool.example.net/")
        # 注册本身只说明能建资料，不能推断能建博客/网页。
        self.assertNotIn("blog", capabilities)
        self.assertNotIn("page", capabilities)
        self.assertNotIn("promo", capabilities)
        self.assertIn(capability, {"profile", "none"})

        blog_anchor = """
        <html><body>
          <a href="/signup">Start your blog</a>
        </body></html>
        """
        kind, capability, entry, _, capabilities = entries.discover(blog_anchor, "https://medium.com/")
        self.assertEqual(capability, "blog")
        self.assertIn("blog", capabilities)
        self.assertEqual(kind, "platform")

    def test_self_serve_capability_needs_a_real_platform(self):
        """测评页、联盟页上的 "Create a free website" 是广告文案，不是这个站的能力。"""
        html = """
        <html><body>
          <a href="/tools/hostinger-ai-website-builder">Create a free website</a>
        </body></html>
        """
        _, capability, entry, _, capabilities = entries.discover(html, "https://aitoolsaver.com/")
        self.assertEqual(capability, "none")
        self.assertIsNone(entry)
        self.assertNotIn("page", capabilities)

    def test_page_and_promo_capabilities(self):
        page_html = """
        <html><body><a href="/new">Create a free website</a></body></html>
        """
        _, capability, entry, _, _ = entries.discover(page_html, "https://wix.com/")
        self.assertEqual(capability, "page")
        self.assertEqual(entry, "https://wix.com/new")

        promo_html = """
        <html><body><a href="/create">Create a design</a></body></html>
        """
        _, capability, _, _, _ = entries.discover(promo_html, "https://canva.com/")
        self.assertEqual(capability, "promo")

    def test_comment_capability_requires_comment_system(self):
        """评论区在具体文章页上，首页只能确认"有评论系统"。"""
        html = """
        <html><body>
          <a href="/blog/post-one">Post</a>
          <div id="respond"><form class="comment-form"></form></div>
        </body></html>
        """
        _, capability, entry, _, capabilities = entries.discover(html, "https://some-blog.example.net/")
        self.assertIn("comment", capabilities)
        self.assertIsNone(entry)

    def test_known_platform_capabilities(self):
        """已知平台的创建流程在登录后，靠白名单给能力。"""
        html = "<html><body><a href='/about'>About</a></body></html>"
        kind, capability, entry, _, capabilities = entries.discover(html, "https://medium.com/")
        self.assertEqual(kind, "platform")
        self.assertEqual(capability, "blog")
        self.assertEqual(set(capabilities), {"blog", "article"})
        self.assertIsNone(entry)

    def test_article_headline_is_not_an_entry(self):
        """`/submit-website-chatgpt/596785/` 是文章，不是提交入口。"""
        html = """
        <html><body>
          <a href="/submit-website-chatgpt/596785/">How to Submit Your Website to ChatGPT</a>
          <a href="/category/seo">SEO</a>
        </body></html>
        """
        _, _, entry, _, _ = entries.discover(html, "https://www.searchenginejournal.com/")
        self.assertIsNone(entry)

    def test_phpbb_forum_is_detected_by_path_fingerprint(self):
        html = """
        <html><body>
          <a href="/ucp.php?mode=register">Register</a>
          <a href="/viewtopic.php?t=1">Topic</a>
          <a href="/viewforum.php?f=1">Forum</a>
          <a href="/memberlist.php">Members</a>
        </body></html>
        """
        kind, capability, entry, _, _ = entries.discover(html, "https://forums.gentoo.org/")
        self.assertEqual(kind, "forum")
        self.assertEqual(capability, "forum")
        self.assertIn("/ucp.php", entry)

    def test_discourse_forum_is_detected_by_single_letter_segments(self):
        html = """
        <html><body>
          <a href="/u/alice">alice</a><a href="/u/bob">bob</a><a href="/u/carol">carol</a>
          <a href="/t/topic-one/1">one</a><a href="/t/topic-two/2">two</a><a href="/t/topic-three/3">three</a>
          <a href="/c/general">g1</a><a href="/c/news">g2</a><a href="/c/meta">g3</a>
        </body></html>
        """
        kind, _, _, _, _ = entries.discover(html, "https://community.example-forum.com/")
        self.assertEqual(kind, "forum")

    def test_saas_signup_is_not_a_forum(self):
        """`/signup` 是所有 SaaS 都有的，非论坛站不能走 forum。"""
        html = """
        <html><body>
          <a href="https://login.buffer.com/signup">Sign up</a>
          <a href="/pricing">Pricing</a>
          <a href="/integrations/slack">Slack</a>
          <a href="/features/analytics">Analytics</a>
        </body></html>
        """
        kind, _, _, _, _ = entries.discover(html, "https://buffer.com/")
        self.assertNotEqual(kind, "forum")

    def test_classified_site_signup_is_not_an_entry_by_itself(self):
        """分类广告站的 `/register` 光凭路径不算入口，锚文本要点名"挂条目"才行。

        2026-12-01 第一版把这类注册页记成 directory（而不是 profile），抽 40 条一量：
        9 条是注册页，**没有一条是入口**——锚文本全是 `Register`、`Sign up`、
        `No account? Sign up!`。放宽只是把 profile 的误命中搬到了 directory。
        现在要求锚文本（`List your company`、`Add your business`）才认。
        """
        html = """
        <html><body>
          <a href="/register">Register</a>
          <a href="/ads/electronics">Electronics</a>
          <a href="/ads/furniture">Furniture</a>
          <a href="/ads/jobs">Jobs</a>
          <p>Post an ad for free and reach local buyers.</p>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://freeadstime.org/")
        self.assertEqual(capability, "none")
        self.assertIsNone(entry)

    def test_classified_site_signup_with_a_listing_anchor_is_a_profile_entry(self):
        """路径是 `/register` 但锚文本写着 `List your company`，这算入口——归 profile。

        删掉分类广告站那个分支之后，这类锚文本靠 profile 自己的规则收（路径命中
        `/register`、锚文本命中 `List your company`，得 3 分），比 directory 只靠
        锚文本的 2 分高。同一批 URL 记一次就够，问「这站几个入口」不该算成两个。
        """
        html = """
        <html><body>
          <a href="/register">List your company</a>
          <a href="/ads/electronics">Electronics</a>
          <a href="/ads/furniture">Furniture</a>
          <a href="/ads/jobs">Jobs</a>
          <p>Post an ad for free and reach local buyers.</p>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://freeadstime.org/")
        self.assertEqual(capability, "profile")
        self.assertEqual(entry, "https://freeadstime.org/register")

    def test_saas_signup_is_not_a_profile_opportunity(self):
        """`/join`、`/signup` 是产品开户，不是"能挂资料"。"""
        html = """
        <html><body>
          <a href="/join">Join</a>
          <a href="/login">Log in</a>
          <a href="/pricing">Pricing</a>
          <a href="/models/bert">BERT</a>
          <a href="/models/gpt2">GPT-2</a>
        </body></html>
        """
        kind, capability, entry, _, capabilities = entries.discover(html, "https://huggingface.co/")
        self.assertEqual(capability, "none")
        self.assertIsNone(entry)
        self.assertNotIn("profile", capabilities)
        self.assertNotEqual(kind, "profile_site")

    def test_bare_business_directory_link_is_not_a_profile_entry(self):
        """导航里的 "Business Directory" 是去逛目录，不是去建资料。

        抽样 81 条 profile 里 7 条是这种导航链接——锚文本规则原来不带动词，
        任何一条 "Business Directory" 都能过线。见 docs/entry-evaluation.md。
        """
        html = """
        <html><body>
          <a href="/business-directory">Business Directory</a>
          <a href="/login">Log in</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://chamber-site.example.net/")
        self.assertIsNone(entry)
        self.assertNotEqual(capability, "profile")

    def test_join_our_community_is_not_a_profile_entry(self):
        """"Join our community" 是订阅，不是挂资料。这类锚文本曾占 10 条 profile。"""
        html = """
        <html><body>
          <a href="/join">Join our community</a>
          <a href="/login">Log in</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://dev-community.example.net/")
        self.assertIsNone(entry)
        self.assertNotEqual(capability, "profile")

    def test_member_directory_signup_is_a_profile_opportunity(self):
        html = """
        <html><body>
          <a href="/register">Create your free profile</a>
          <a href="/members">Member directory</a>
        </body></html>
        """
        kind, capability, entry, _, _ = entries.discover(html, "https://weddingvendors.com/")
        self.assertEqual(capability, "profile")
        self.assertEqual(kind, "profile_site")
        self.assertEqual(entry, "https://weddingvendors.com/register")

    def test_crawl_targets_prefers_footer_and_stays_on_site(self):
        """首页找不到入口时要下探子页：页脚优先，且绝不跨站。"""
        html = """
        <html><body>
          <nav><a href="/about-us">About</a></nav>
          <footer>
            <a href="/contact">Contact us</a>
            <a href="/write-for-us/">Write for us</a>
            <a href="https://elsewhere.com/submit">Submit your post</a>
          </footer>
        </body></html>
        """
        targets = entries.crawl_targets(html, "https://site.example/")
        self.assertIn("https://site.example/contact", targets)
        self.assertIn("https://site.example/write-for-us/", targets)
        self.assertFalse([t for t in targets if "elsewhere.com" in t])

    def test_crawl_targets_ignores_plain_homepage_links(self):
        """没有任何投稿语义的导航链接不该被当成深挖目标。"""
        html = """
        <html><body>
          <footer>
            <a href="/privacy">Privacy</a>
            <a href="/pricing">Pricing</a>
          </footer>
        </body></html>
        """
        self.assertEqual(entries.crawl_targets(html, "https://site.example/"), [])

    def test_sitemap_candidates_only_match_leading_segment(self):
        """sitemap 没有锚文本，只能认路径首段——文章 slug 里出现 advertise 不算投稿页。"""
        xml = """<?xml version="1.0"?>
        <urlset>
          <url><loc>https://site.example/write-for-us/</loc></url>
          <url><loc>https://site.example/advertise</loc></url>
          <url><loc>https://site.example/buzz/the-advertising-paradox/</loc></url>
          <url><loc>https://site.example/blog/how-to-submit-an-app</loc></url>
          <url><loc>https://other.example/write-for-us/</loc></url>
        </urlset>"""
        got = entries.sitemap_candidates(xml, "https://site.example/")
        self.assertIn("https://site.example/write-for-us/", got)
        self.assertIn("https://site.example/advertise", got)
        self.assertFalse([u for u in got if "buzz" in u or "how-to-submit" in u])
        self.assertFalse([u for u in got if "other.example" in u])

    def test_sitemap_children_prefers_page_sitemaps(self):
        xml = """<sitemapindex>
          <sitemap><loc>https://site.example/post-sitemap.xml</loc></sitemap>
          <sitemap><loc>https://site.example/page-sitemap.xml</loc></sitemap>
        </sitemapindex>"""
        self.assertTrue(entries.sitemap_is_index(xml))
        self.assertEqual(entries.sitemap_children(xml)[0], "https://site.example/page-sitemap.xml")

    def test_entry_must_live_on_the_same_site(self):
        """锚文本和路径都像注册入口，但指向别的域名——不是这个站的入口。"""
        html = """
        <html><body>
          <a href="https://signin.other-site.com/sign-up">Sign Up</a>
          <a href="/pricing">Pricing</a>
          <a href="/features/keyword-explorer">Keyword Explorer</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://ahrefs.com/")
        self.assertIsNone(entry)
        self.assertEqual(capability, "none")

    def test_login_endpoint_is_not_a_register_entry(self):
        """论坛的登录和注册常是同一个文件，只差查询参数。"""
        html = """
        <html><body>
          <a href="/forum/member.php?action=login">Register</a>
          <a href="/forum/member.php?action=register">Register</a>
          <a href="/forum/forumdisplay.php?fid=1">Forum</a>
          <a href="/forum/showthread.php?tid=2">Thread</a>
          <a href="/forum/memberlist.php">Members</a>
          <a href="/forum/viewforum.php?fid=3">View forum</a>
        </body></html>
        """
        kind, capability, entry, _, _ = entries.discover(html, "https://wattes.nl/")
        self.assertEqual(kind, "forum")
        self.assertEqual(capability, "forum")
        self.assertEqual(entry, "https://wattes.nl/forum/member.php?action=register")

    def test_cms_account_creation_is_not_a_page_entry(self):
        """政府站 CMS 模板的 "Create a Website Account" 是开后台账号。"""
        html = """
        <html><body>
          <a href="/MyAccount/ProfileCreate">Create a Website Account</a>
          <a href="/government/departments">Departments</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://flagstaff.az.gov/")
        self.assertIsNone(entry)
        self.assertEqual(capability, "none")

    def test_launch_day_template_is_not_a_product_entry(self):
        """`/launch-day` 是模板名，不是发布入口。"""
        html = """
        <html><body>
          <a href="/en/templates/launch-day">Launch Day</a>
          <a href="/en/templates/product-hunt">Product Hunt</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://shareglint.com/")
        self.assertIsNone(entry)
        self.assertEqual(capability, "none")

    def test_submitting_files_help_page_is_not_an_entry(self):
        """`/submitting-your-files/` 是帮助文档，`/submit` 只是它的前缀。"""
        html = """
        <html><body>
          <a href="/help-center/submitting-your-files/">Submitting Your Files</a>
          <a href="/products/banners">Banners</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://baileyprintinginc.com/")
        self.assertIsNone(entry)
        self.assertEqual(capability, "none")

    def test_corporate_site_has_no_opportunity(self):
        html = """
        <html><body>
          <a href="/about/">About</a>
          <a href="/services/medical-billing/">Medical Billing</a>
          <a href="/services/revenue-cycle-management/">Revenue Cycle</a>
          <a href="/contact-us/">Contact</a>
        </body></html>
        """
        kind, capability, entry, _, capabilities = entries.discover(html, "https://a1caresolutions.com/")
        self.assertIn(kind, {"corporate", "unknown"})
        self.assertEqual(capability, "none")
        self.assertEqual(capabilities, [])
        self.assertIsNone(entry)

    def test_docs_site_signup_is_not_an_opportunity(self):
        """文档站上指向产品子域的 "Create a free account" 不是这个站的外链机会。"""
        html = """
        <html><body>
          <a href="/docs/getting-started">Getting started</a>
          <a href="/docs/api/reference">API reference</a>
          <a href="https://dash.example-product.ai/auth/sign-up">Create a free account</a>
        </body></html>
        """
        kind, capability, entry, _, capabilities = entries.discover(html, "https://docs.example-product.ai/")
        self.assertEqual(kind, "docs")
        self.assertEqual(capability, "none")
        self.assertEqual(capabilities, [])
        self.assertIsNone(entry)

        verdict = entries.analyze(html, "https://docs.example-product.ai/")
        self.assertEqual(verdict["entry_status"], "no_entry")
        self.assertEqual(verdict["status"], "dropped")

    def test_webinar_registration_is_not_an_entry(self):
        html = """
        <html><body>
          <a href="/webinar-lp-2027-local-search/">Register Now</a>
          <a href="/newsletter-sign-up/">Subscribe</a>
        </body></html>
        """
        _, _, entry, _, _ = entries.discover(html, "https://www.searchenginejournal.com/")
        self.assertIsNone(entry)

    def test_analyze_marks_no_entry_only_for_hopeless_kinds(self):
        """只有结构上没有机会的站才放弃；抓不到或没找到都不能放弃。"""
        corporate = """
        <html><body>
          <a href="/about/">About</a><a href="/services/audit/">Audit</a>
          <a href="/contact-us/">Contact</a><a href="/pricing/">Pricing</a>
        </body></html>
        """
        verdict = entries.analyze(corporate, "https://corp-site.example.net/")
        self.assertEqual(verdict["entry_status"], "no_entry")
        self.assertEqual(verdict["status"], "dropped")

        blocked = entries.blocked("ProxyError")
        self.assertEqual(blocked["entry_status"], "blocked")
        self.assertEqual(blocked["status"], "initial")
        self.assertNotEqual(blocked["status"], "dropped")

    def test_fetch_failure_is_three_different_conclusions(self):
        """抓取失败不是一种状态：站点没了、站点不许抓、暂时不知道。"""
        dead = entries.blocked("dns_failure")
        self.assertEqual(dead["entry_status"], "dead")
        self.assertEqual(dead["status"], "dropped")

        gone = entries.blocked("download_http_404")
        self.assertEqual(gone["entry_status"], "dead")

        disallowed = entries.blocked("robots_disallowed")
        self.assertEqual(disallowed["entry_status"], "disallowed")
        self.assertEqual(disallowed["status"], "initial")

        unknown = entries.blocked("download_http_403")
        self.assertEqual(unknown["entry_status"], "blocked")
        self.assertEqual(unknown["status"], "initial")

    def test_path_tokens_need_a_boundary(self):
        """`/wiki/Joint-stock_company` 命中了 `/join`，维基词条被判成资料注册页。"""
        html = """
        <html><body>
          <a href="/wiki/Joint-stock_company">2 Early joint-stock companies</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://en.wikipedia.org/wiki/Joint-stock_company")
        self.assertIsNone(entry)
        self.assertNotIn(capability, {"profile", "forum"})

        # 连字符算收尾：`/register-institute` 是真的资料注册页
        self.assertTrue(entries.ENTRY_RULES["profile"]["path"].search("/register-institute"))

    def test_bare_list_your_is_not_a_listing_site(self):
        """`list your` 不带宾语会出现在任何营销文案里，不能据此放宽 profile。"""
        html = """
        <html><body>
          <p>List your favorite trails, then invite your friends.</p>
          <a href="/signup">Sign up</a>
        </body></html>
        """
        _, capability, entry, _, _ = entries.discover(html, "https://trail-app.example.net/")
        self.assertIsNone(entry)
        self.assertNotEqual(capability, "profile")

        listing = """
        <html><body>
          <p>List your agency in our directory.</p>
          <a href="/signup">Sign up</a>
        </body></html>
        """
        # 列表站的正文写着 "List your agency" 也不行：正文不是锚文本，注册页本身
        # 也没说自己是提交入口。2026-12-01 第二轮测量就是这么判的（9 条注册页 0 条入口）。
        _, capability, entry, _, _ = entries.discover(listing, "https://agency-directory.example.net/")
        self.assertEqual(capability, "none")
        self.assertIsNone(entry)

    def test_forum_suggestions_thread_is_not_a_directory_entry(self):
        html = """
        <html><body>
          <a href="/forums/suggestions-feedback.3674/">Suggestions &amp; Feedback</a>
          <a href="/api/suggested-posts">Suggested posts</a>
        </body></html>
        """
        _, _, entry, _, _ = entries.discover(html, "https://forum.example.net/")
        self.assertIsNone(entry)

    def test_article_about_guest_posting_is_not_an_entry(self):
        """`/blog/guest-blogging/` 是一篇讲客座博客的文章，不是投稿页。"""
        html = """
        <html><body>
          <a href="/blog/guest-blogging/">Guest blogging</a>
          <a href="/blog/write-for-us/">Write for us</a>
        </body></html>
        """
        _, _, entry, _, _ = entries.discover(html, "https://seo-blog.example.net/")
        self.assertEqual(entry, "https://seo-blog.example.net/blog/write-for-us/")

    def test_confirm_entry_requires_evidence_on_the_entry_page(self):
        """首页锚文本只是候选，入口页必须自己证明。"""
        article = """
        <html><head><title>Guest blogging: a complete guide</title></head>
        <body><p>Guest blogging is a way to build links.</p></body></html>
        """
        ok, why = entries.confirm_entry(article, "https://site.example.net/blog/guest-blogging/")
        self.assertFalse(ok)
        self.assertIn("无表单", why)

        form = """
        <html><head><title>Submit your post</title></head>
        <body><form><input name="title"><textarea name="body"></textarea></form></body></html>
        """
        ok, _ = entries.confirm_entry(form, "https://site.example.net/submit")
        self.assertTrue(ok)

        login = """
        <html><head><title>Log in</title></head>
        <body><form><input name="email"><input type="password" name="pw"></form></body></html>
        """
        ok, why = entries.confirm_entry(login, "https://site.example.net/login")
        self.assertFalse(ok)
        self.assertIn("登录", why)

    def test_browse_pages_are_not_entries(self):
        """会员名录第一页、搜索结果、别人的资料页都不是入口。"""
        html = """
        <html><body>
          <a href="/members/index.asp?sort=A">Member directory</a>
          <a href="/directory-search-results">Business directory</a>
          <a href="/u/hasan">Hasan Fransson</a>
        </body></html>
        """
        _, _, entry, _, _ = entries.discover(html, "https://trade-association.example.net/")
        self.assertIsNone(entry)

        # /members 下面明确是注册动作的，仍然是入口
        self.assertEqual(
            entries._score(
                "Create your profile", "/members/register", entries.ENTRY_RULES["profile"]
            ),
            3,
        )

    def test_homepage_and_files_are_not_entries(self):
        html = """
        <html><body>
          <a href="/">Member directory</a>
          <a href="/blog/submit-guest-post.md">Submit guest post</a>
        </body></html>
        """
        _, _, entry, _, _ = entries.discover(html, "https://doc-site.example.net/")
        self.assertIsNone(entry)

    def test_confirm_entry_rejects_login_wall_with_signup_text(self):
        """`icma.org` 标题是 Login Required，正文却写 Sign In or Create an Account。"""
        html = """
        <html><head><title>Login Required</title></head>
        <body>
          <h1>Sign In or Create an Account</h1>
          <form><input name="email"><input type="password" name="pw"></form>
        </body></html>
        """
        ok, why = entries.confirm_entry(html, "https://members.example.net/eWeb/login")
        self.assertFalse(ok)
        self.assertIn("登录", why)

    def test_forum_control_panel_is_not_registration(self):
        """`ucp.php` 不带 mode=register 时是控制面板/登录页。"""
        rule = entries.ENTRY_RULES["forum"]
        self.assertEqual(entries._score("Register", "/forum/ucp.php", rule, "sid=efed7703"), 0)
        self.assertEqual(entries._score("Register", "/forum/ucp.php", rule, "mode=register&sid=95"), 3)
        self.assertEqual(entries._score("Register", "/member.php", rule, "action=login"), 0)
        self.assertEqual(entries._score("Register", "/member.php", rule, "action=register"), 3)

    def test_content_section_is_not_an_entry_for_any_capability(self):
        """`/blog/online-wedding-vendor-directory` 是文章，锚文本写着 vendor directory 也不算。"""
        html = """
        <html><body>
          <a href="/blog/online-wedding-vendor-directory">Vendor directory</a>
          <a href="/help/policies/submission_agreement.html">Submission agreement</a>
        </body></html>
        """
        _, _, entry, _, _ = entries.discover(html, "https://wedding-site.example.net/")
        self.assertIsNone(entry)

    def test_unconfirmed_candidate_stays_in_the_library(self):
        verdict = {
            "site_kind": "editorial",
            "opportunity": "article",
            "capabilities": '["article"]',
            "entry_status": "found",
            "entry_reason": "editorial 首页发现 article 入口",
            "submission_url": "https://site.example.net/blog/guest-blogging/",
            "status": "active",
        }
        downgraded = entries.unconfirmed(verdict, "无表单也无提交语义")
        self.assertEqual(downgraded["entry_status"], "not_found")
        self.assertEqual(downgraded["status"], "initial")
        self.assertIsNone(downgraded["submission_url"])
        self.assertEqual(downgraded["site_kind"], "editorial")


@unittest.skipUnless(os.environ.get("LINKMINING_TEST_URL"), "requires local Wrangler")
class CloudIntegrationTest(unittest.TestCase):
    def test_both_channels_recovery_provenance_and_exports(self):
        with httpx.Client(timeout=15, trust_env=False) as client:
            worker = cli.Worker(client, os.environ["LINKMINING_TEST_URL"], os.environ["LINKMINING_TOKEN"])
            self.assertTrue(worker.request("GET", "/health")["ok"])
            self.assertEqual(client.get(worker.url + "/health").status_code, 401)
            _, config = cli.configuration(Path("config/queries.toml"))
            config = {**config, "github_api": True}
            fixture_csv = b"Website,Category,Submit URL,Pricing,Dofollow\nhttps://listing-site.com,directory,/submit,free,yes\nhttps://listing-site.com,directory,/other,,\ninvalid,directory,,,\n"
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
            resources = list(cli.rows(worker, {"domain": "listing-site.com", "source": "github"}))
            self.assertEqual(len(resources), 2)
            self.assertTrue(all(len(item["sources"]) == 2 for item in resources))
            expected_entries = {"https://listing-site.com/submit", "https://listing-site.com/other"}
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
                    cli.export(worker, {"domain": "listing-site.com"}, output, kind)
                    if kind == "csv":
                        self.assertEqual(len(output.read_text().splitlines()), 3)
                    else:
                        book = load_workbook(output, read_only=True)
                        self.assertEqual(len(list(book.active.values)), 3)
                        book.close()

    def test_upload_before_registration_and_new_asset_version(self):
        with httpx.Client(timeout=15, trust_env=False) as client:
            worker = cli.Worker(client, os.environ["LINKMINING_TEST_URL"], os.environ["LINKMINING_TOKEN"])
            _, config = cli.configuration(Path("config/queries.toml"))
            unique = uuid.uuid4().hex
            host = f"{unique}.com"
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

    def test_rerun_reports_only_what_is_new(self):
        """增量发现：重跑同一批 URL 时新增数必须是 0，而不是"又采到一条"。

        资源身份是 `stable(hostname, 入口或站点, 来源页, 目标)`，跟资产版本无关。
        所以同一份清单再采一次，`INSERT OR IGNORE` 会忽略掉已经有的行——
        "这次采到 1 条"和"这次新增 0 条"是两件事，报告里分开报。
        """
        with httpx.Client(timeout=15, trust_env=False) as client:
            worker = cli.Worker(client, os.environ["LINKMINING_TEST_URL"], os.environ["LINKMINING_TOKEN"])
            _, config = cli.configuration(Path("config/queries.toml"))
            unique = uuid.uuid4().hex
            host = f"{unique}.com"
            url = f"https://index.example/{unique}.csv"
            body = f"Website,Price\nhttps://{host},free\n".encode()
            queued = [cli.job("import", {"channel": "google", "query": "example",
                                         "results": [{"link": url}]})]
            providers = SearchProviders(client)

            first = cli.start(worker, "import", config, queued)
            with patch("linkmining.cli.fetch", return_value=Download(body, url, "text/csv", etag='"v1"')):
                report = cli.work(worker, providers, first)
            self.assertEqual(report["ingest"], {"created": 1, "linked": 1})
            self.assertEqual(report["metrics"]["resources"], 1)

            # 同一份内容再采一次：资源、记录、来源关联的主键全都没变，三条都是忽略。
            again = cli.start(worker, "import", config, queued)
            with patch("linkmining.cli.fetch", return_value=Download(body, url, "text/csv", etag='"v1"')):
                rerun = cli.work(worker, providers, again)
            self.assertEqual(rerun["ingest"], {"created": 0, "linked": 0})
            self.assertEqual(rerun["metrics"]["resources"], 1)

            # 内容改了：资产是新的、记录是新的、来源关联也是新的，但资源还是同一个。
            changed = f"Website,Price\nhttps://{host},paid\n".encode()
            third = cli.start(worker, "import", config, queued)
            with patch("linkmining.cli.fetch", return_value=Download(changed, url, "text/csv", etag='"v2"')):
                updated = cli.work(worker, providers, third)
            self.assertEqual(updated["ingest"], {"created": 0, "linked": 1})
            self.assertEqual(updated["metrics"]["resources"], 1)

            # 新增的资源默认就是 pending（进分析队列）。
            resource, = list(cli.rows(worker, {"domain": host}))
            self.assertEqual(resource["entry_status"], "pending")

            # 分析过之后再采一次，结论不能被重置回 pending——否则每重跑一次查询，
            # 已经花过请求的站都要重抓一遍。`INSERT OR IGNORE` 命中已有行时整行不动，
            # 这里把这个性质钉住。
            base = os.environ["LINKMINING_TEST_URL"]
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}
            analysed = client.post(base + "/v1/resources/analysis", headers=headers, json={"items": [{
                "id": resource["id"], "entry_status": "found",
                "entries": [{"url": f"https://{host}/submit", "capability": "directory"}],
            }]})
            self.assertEqual(analysed.status_code, 200)
            fourth = cli.start(worker, "import", config, queued)
            with patch("linkmining.cli.fetch", return_value=Download(changed, url, "text/csv", etag='"v2"')):
                again_report = cli.work(worker, providers, fourth)
            self.assertEqual(again_report["ingest"], {"created": 0, "linked": 0})
            resource, = list(cli.rows(worker, {"domain": host}))
            self.assertEqual(resource["entry_status"], "found")

    def test_retry_state(self):
        with httpx.Client(timeout=15, trust_env=False) as client:
            worker = cli.Worker(client, os.environ["LINKMINING_TEST_URL"], os.environ["LINKMINING_TOKEN"])
            _, config = cli.configuration(Path("config/queries.toml"))
            run = cli.start(worker, "github", config, [cli.job("search", {"channel": "github", "query": "quota"})])
            provider = SearchProviders(client)
            with patch.object(provider, "github", side_effect=CollectionError("provider_http_429", retry=True, delay=60)):
                report = cli.work(worker, provider, run)
            self.assertEqual(report["jobs"], [{"kind": "search", "state": "retry", "count": 1}])
            self.assertEqual(report["errors"][0]["attempts"], 1)
            self.assertIsNone(worker.request("GET", f"/runs/{run}/jobs")["job"])

    def test_analysis_only_drops_on_confirmed_conclusions(self):
        """放弃资源必须有依据：只有 no_entry / dead 能置 dropped。"""
        with httpx.Client(timeout=15, trust_env=False) as client:
            url = os.environ["LINKMINING_TEST_URL"] + "/v1/resources/analysis"
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}

            def post(entry_status, status):
                return client.post(url, headers=headers, json={"items": [
                    {"id": "0" * 64, "entry_status": entry_status, "status": status}]})

            # 抓取失败 / 没找到 / robots 拒绝 / 还没分析，都不能当放弃
            for entry_status in ("blocked", "not_found", "disallowed", "pending"):
                self.assertEqual(post(entry_status, "dropped").status_code, 400, entry_status)
            # 站点已不存在、结构上没有入口，可以放弃
            self.assertEqual(post("dead", "dropped").status_code, 200)
            self.assertEqual(post("no_entry", "dropped").status_code, 200)
            # 不认识的状态直接拒绝
            self.assertEqual(post("abandoned", "dropped").status_code, 400)

    def test_site_checks_reject_unknown_verdict(self):
        """存活结论只认五类。写进一个拼错的 verdict，下游按它筛站就全乱了。"""
        with httpx.Client(timeout=15, trust_env=False) as client:
            url = os.environ["LINKMINING_TEST_URL"] + "/v1/sites/checks"
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}

            def post(verdict):
                return client.post(url, headers=headers, json={"items": [
                    {"id": "0" * 64, "verdict": verdict}]})

            for verdict in ("alive", "parked", "blocked", "transient", "dead"):
                self.assertEqual(post(verdict).status_code, 200, verdict)
            for verdict in ("expired", "ALIVE", ""):
                self.assertEqual(post(verdict).status_code, 400, verdict)

    def test_link_checks_reject_unknown_verdict(self):
        """链接结论只认四类。写错一个，按它筛"哪些外链还有效"就全乱了。"""
        with httpx.Client(timeout=15, trust_env=False) as client:
            url = os.environ["LINKMINING_TEST_URL"] + "/v1/link-checks"
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}

            def post(verdict):
                return client.post(url, headers=headers, json={"items": [{
                    "source_url": "https://source.example/post",
                    "target_url": "https://target.example/",
                    "verdict": verdict,
                    "found": verdict != "missing",
                    "link_count": 1,
                    "dofollow_count": 1 if verdict == "dofollow" else 0,
                    "rel_values": [],
                    "evidence": {"note": "integration"},
                }]})

            for verdict in ("dofollow", "nofollow", "missing", "unreachable"):
                self.assertEqual(post(verdict).status_code, 200, verdict)
            for verdict in ("valid", "DOFOLLOW", ""):
                self.assertEqual(post(verdict).status_code, 400, verdict)

    def test_latest_link_checks_returns_one_row_per_pair(self):
        """复检调度只关心"上次什么时候看的"。同一条链接验过多次要只回一行。

        同一秒内验多次时 `checked_at` 完全相同，用 JOIN MAX(checked_at) 会返回多行，
        "上次看的结论"就成了歧义。这里连着写三次验证这个边界。
        """
        with httpx.Client(timeout=15, trust_env=False) as client:
            base = os.environ["LINKMINING_TEST_URL"]
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}
            source = f"https://source-{uuid.uuid4().hex}.example/post"
            for verdict in ("dofollow", "nofollow", "missing"):
                client.post(base + "/v1/link-checks", headers=headers, json={"items": [{
                    "source_url": source, "target_url": "https://target.example/",
                    "verdict": verdict, "found": verdict != "missing",
                }]})
            items = client.get(base + "/v1/link-checks/latest", headers=headers,
                               params={"source_url": source}).json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["source_url"], source)
        # 最后写的那次胜出：同一秒内按 rowid 取最后一行。
        self.assertEqual(items[0]["verdict"], "missing")

    def test_site_failures_are_persisted(self):
        """连续失败计数要真的落库——否则升级逻辑只活在内存里，下次复检又从 0 开始。"""
        with httpx.Client(timeout=15, trust_env=False) as client:
            base = os.environ["LINKMINING_TEST_URL"]
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}

            def fetch(target):
                items = client.get(base + "/v1/resources", headers=headers,
                                   params={"domain": "listing-site.com"}).json()["items"]
                return next(row for row in items if row["id"] == target)

            items = client.get(base + "/v1/resources", headers=headers,
                               params={"domain": "listing-site.com"}).json()["items"]
            self.assertTrue(items, "前面的用例应已写入 listing-site.com")
            target = items[0]["id"]
            client.post(base + "/v1/sites/checks", headers=headers, json={"items": [{
                "id": target, "verdict": "transient", "reason": "http_503", "site_failures": 2}]})
            row = fetch(target)
            self.assertEqual(row["site_failures"], 2)
            self.assertEqual(row["site_verdict"], "transient")
            # 不带计数时归零，否则上一轮的计数会被误留成"连续失败"
            client.post(base + "/v1/sites/checks", headers=headers, json={"items": [{
                "id": target, "verdict": "alive"}]})
            self.assertEqual(fetch(target)["site_failures"], 0)

    def import_one(self, client, worker=None):
        """跑一遍真实导入链路，建一个唯一域名的资源，返回 (worker, 资源行, 域名)。

        入口表、条件、站点检测这些接口都只 UPDATE 已有资源，没有"建资源"的入口，
        所以需要资源的用例得自己走一遍流水线。`fetch` 打桩，不出网。
        """
        worker = worker or cli.Worker(client, os.environ["LINKMINING_TEST_URL"],
                                      os.environ["LINKMINING_TOKEN"])
        _, config = cli.configuration(Path("config/queries.toml"))
        host = f"{uuid.uuid4().hex}.com"
        url = f"https://index.example/{uuid.uuid4().hex}.csv"
        body = f"Website,Price\nhttps://{host},free\n".encode()
        run = cli.start(worker, "import", config, [cli.job("import", {
            "channel": "google", "query": "example", "results": [{"link": url}]})])
        with patch("linkmining.cli.fetch", return_value=Download(body, url, "text/csv", etag='"v1"')):
            cli.work(worker, SearchProviders(client), run)
        resource, = list(cli.rows(worker, {"domain": host}))
        return worker, resource, host

    def test_entries_filter_by_conditioned_before(self):
        """到期复检靠这个筛选：只取上次判定早于某天的入口。

        传日期而不是天数——"今天"由调用方定，Worker 里取 now 会和 CLI 的时区对不上。
        自己建资源：入口只有分析接口会写，这个类里没有别的用例产生过 resource_entries，
        依赖"前面的用例写过"就会在单独跑时拿到空列表。
        """
        with httpx.Client(timeout=15, trust_env=False) as client:
            base = os.environ["LINKMINING_TEST_URL"]
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}
            worker, resource, host = self.import_one(client)
            target = f"{resource['id']}:guest_post"
            unchecked = f"{resource['id']}:directory"

            created = client.post(base + "/v1/resources/analysis", headers=headers, json={"items": [{
                "id": resource["id"], "entry_status": "found",
                "entries": [
                    {"url": f"https://{host}/write-for-us", "capability": "guest_post"},
                    {"url": f"https://{host}/directory", "capability": "directory"},
                ],
            }]})
            self.assertEqual(created.status_code, 200)
            client.post(base + "/v1/entries/conditions", headers=headers,
                        json={"items": [{"id": target, "cost": "free"}]})

            def all_entries(params):
                ids, after = [], None
                while True:
                    query = dict(params)
                    if after:
                        query["after"] = after
                    page = client.get(base + "/v1/entries", headers=headers, params=query).json()
                    ids.extend(item["id"] for item in page["items"])
                    after = page["after"]
                    if not after:
                        return ids

            # 必须用 UTC 日期：`conditioned_at` 是 `datetime('now')` 写的 UTC，而
            # `date.today()` 是本地日期。PST 下午 4 点以后本地还是 1 号、UTC 已经是 2 号，
            # 刚写进去的行会落在"今天之前"的范围之外，这条断言就凭空失败。
            today = health.utc_today()
            yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
            self.assertIn(target, all_entries({"conditioned_before": today}))
            # 没判过条件的入口不算"到期"——否则每轮复检都会把它们捞出来重跑一遍
            self.assertNotIn(unchecked, all_entries({"conditioned_before": today}))
            self.assertNotIn(target, all_entries({"conditioned_before": yesterday}))

    def test_site_reason_is_persisted(self):
        """复检调度按上次的原因挑间隔，原因得真的落库。

        只存 verdict 的话，402 支付墙和连接超时在调度眼里一模一样，只能给同一个
        间隔——实测库里 100 条活站会因此每 3 天白探一次。
        """
        with httpx.Client(timeout=15, trust_env=False) as client:
            base = os.environ["LINKMINING_TEST_URL"]
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}
            worker, resource, host = self.import_one(client)

            def post(verdict, reason):
                return client.post(base + "/v1/sites/checks", headers=headers, json={"items": [{
                    "id": resource["id"], "verdict": verdict, "reason": reason}]})

            def stored():
                row, = list(cli.rows(worker, {"domain": host}))
                return row["site_reason"], row["site_verdict"]

            self.assertEqual(post("transient", "download_http_402").status_code, 200)
            self.assertEqual(stored(), ("download_http_402", "transient"))
            # 换结论时原因要跟着换，不能留着上一次的
            self.assertEqual(post("alive", "ok").status_code, 200)
            self.assertEqual(stored(), ("ok", "alive"))
            # 不带原因时清空，否则旧的 402 会一直把复检间隔撑成 30 天
            self.assertEqual(post("transient", None).status_code, 200)
            self.assertEqual(stored(), (None, "transient"))

    def test_submissions_upsert_keeps_the_first_submitted_at(self):
        """一个入口一行。改成 approved 不能把首次提交时间推后——复检间隔按它算。"""
        with httpx.Client(timeout=15, trust_env=False) as client:
            base = os.environ["LINKMINING_TEST_URL"] + "/v1/submissions"
            headers = {"Authorization": f"Bearer {os.environ['LINKMINING_TOKEN']}"}
            entry_id = f"{uuid.uuid4().hex}:article"

            def post(status, published_url=None):
                return client.post(base, headers=headers, json={"items": [{
                    "entry_id": entry_id, "resource_id": entry_id.split(":")[0],
                    "entry_url": "https://submit.example/write-for-us",
                    "status": status, "published_url": published_url,
                }]})

            self.assertEqual(post("submitted").status_code, 200)
            first = client.get(base, headers=headers, params={"entry_id": entry_id}).json()["items"][0]
            self.assertEqual(post("approved", "https://submit.example/post/1").status_code, 200)
            second = client.get(base, headers=headers, params={"entry_id": entry_id}).json()["items"][0]
            self.assertEqual(second["status"], "approved")
            self.assertEqual(second["published_url"], "https://submit.example/post/1")
            self.assertEqual(second["submitted_at"], first["submitted_at"])
            self.assertEqual(second["id"], first["id"])

            for status in ("done", "SUBMITTED", ""):
                self.assertEqual(post(status).status_code, 400, status)
            missing = client.post(base, headers=headers, json={"items": [
                {"entry_id": entry_id, "status": "submitted"}]})
            self.assertEqual(missing.status_code, 400)


class EntryPageEvidenceTest(unittest.TestCase):
    """入口页的状态码和最终地址要落到对应的入口行上。

    这两列是复检的前提：下次看到 404 时要能分清是入口没了，还是站点整体挂了。
    取的是**入口页**的状态，不是首页的——首页 200 而入口页 404 是真实存在的。
    """

    def test_attach_page_records_status_and_final_url(self):
        verdict = {"entries": [{"url": "https://x.example/submit", "capability": "directory"}]}
        page = downloads.Download(b"", "https://www.x.example/submit/", "", status=200)
        cli._attach_page(verdict, page, "https://x.example/submit")
        entry = verdict["entries"][0]
        self.assertEqual(entry["http_status"], 200)
        self.assertEqual(entry["final_url"], "https://www.x.example/submit/")

    def test_attach_page_only_touches_the_matching_entry(self):
        """一个资源可能有多个入口，状态码属于被抓的那一个。"""
        verdict = {"entries": [
            {"url": "https://x.example/submit", "capability": "directory"},
            {"url": "https://x.example/write-for-us", "capability": "article"},
        ]}
        page = downloads.Download(b"", "https://x.example/submit", "", status=200)
        cli._attach_page(verdict, page, "https://x.example/submit")
        self.assertEqual(verdict["entries"][0]["http_status"], 200)
        self.assertNotIn("http_status", verdict["entries"][1])

    def test_attach_page_tolerates_verdict_without_entries(self):
        verdict = {"entry_status": "not_found"}
        page = downloads.Download(b"", "https://x.example/", "", status=200)
        self.assertIs(cli._attach_page(verdict, page, "https://x.example/submit"), verdict)


class MultiEntryTest(unittest.TestCase):
    """一个站上的多个入口要各自独立保存，不能只留最高分那一条。

    改造前 find_entry 用 `best, best_score` 只留最高分，`/write-for-us` 和 `/submit`
    同时存在时必然丢掉一个。入口分属不同能力，丢掉的恰恰是最有用的那条。
    """

    MULTI = """
    <html><body>
      <a href="/write-for-us">Write for us</a>
      <a href="/submit">Submit your product</a>
      <a href="/about">About</a>
    </body></html>
    """

    def test_discover_entries_keeps_every_candidate(self):
        found = entries.discover_entries(self.MULTI, "https://example-dir.com/")
        urls = {url for _, url, _ in found}
        self.assertIn("https://example-dir.com/write-for-us", urls)
        self.assertIn("https://example-dir.com/submit", urls)
        self.assertGreaterEqual(len(found), 2)

    def test_discover_still_returns_single_primary(self):
        """discover 的签名和行为不能变：41 项既有入口用例都靠它。"""
        kind, capability, entry, score, capabilities = entries.discover(
            self.MULTI, "https://example-dir.com/"
        )
        self.assertEqual(entry, "https://example-dir.com/write-for-us")
        self.assertEqual(capability, "article")
        self.assertEqual(score, 3)
        self.assertIn("product", capabilities)

    def test_entries_carry_evidence(self):
        """证据要能回答"凭什么判这条是入口"，只留一句 reason 回溯不了。"""
        verdict = entries.analyze(self.MULTI, "https://example-dir.com/")
        self.assertEqual(verdict["entry_status"], "found")
        first = verdict["entries"][0]
        self.assertEqual(first["capability"], "article")
        self.assertEqual(first["evidence"]["anchor_text"], "Write for us")
        self.assertEqual(first["evidence"]["matched_path"], "/write-for-us")
        self.assertEqual(first["evidence"]["source_page"], "https://example-dir.com/")
        self.assertEqual(first["evidence"]["method"], "homepage")

    def test_primary_entry_matches_submission_url(self):
        """submission_url 是主入口的投影，两者不一致会让导出和报告对不上。"""
        verdict = entries.analyze(self.MULTI, "https://example-dir.com/")
        self.assertEqual(verdict["entries"][0]["url"], verdict["submission_url"])

    def test_same_url_two_capabilities(self):
        """`/submit` 同时满足 product 和 directory 是正常的：能力不同、用途不同。

        这两条会各存一行，统计"一个站有几个入口"时必须按 distinct URL 数，
        按行数会把它们当成两个入口。
        """
        html = """
        <html><body>
          <a href="/submit">Submit your product</a>
          <a href="/pricing">Pricing</a>
        </body></html>
        """
        found = entries.discover_entries(html, "https://tools.example.net/")
        urls = {url for _, url, _ in found}
        self.assertEqual(urls, {"https://tools.example.net/submit"})
        self.assertGreaterEqual(len(found), 1)


class SiteHealthTest(unittest.TestCase):
    """站点存活判定：五类结论必须分得开。

    最容易错的是把 transient 当 dead——5xx 和超时多半是维护或网络抖动，
    判死会把还能用的站误杀，这和入口分析阶段"blocked 不能当 no_entry"是同一个坑。
    """

    def classify(self, html):
        return health.classify_content(html)[0]

    def test_parked_short_page(self):
        html = "<html><title>example.com</title><body>This domain is for sale! Contact us.</body></html>"
        self.assertEqual(self.classify(html), "for_sale")

    def test_parked_title_even_when_body_is_long(self):
        """停放商常把模板文字塞满正文，靠"正文很短"兜不住，标题才是硬证据。"""
        html = "<html><title>example.com is for sale</title><body>" + "x" * 6000 + "</body></html>"
        self.assertEqual(self.classify(html), "for_sale")

    def test_real_estate_title_is_not_parked(self):
        """`Homefinder.com® | Homes for Sale` 说的是房子，不是域名。

        原来标题正则允许域名和 `for sale` 之间隔 20 个字符，房产站就被判成停放
        （2026-11-30 评估集实测）。现在要求 `for sale` 紧跟域名。
        """
        html = ("<html><title>Homefinder.com® | Homes for Sale, Apartments &amp; Houses for Rent"
                "</title><body>Search homes for sale and apartments for rent.</body></html>")
        self.assertEqual(self.classify(html), "normal")

    def test_bare_domain_for_sale_title_is_still_parked(self):
        """收紧正则不能把真停放页一起放掉。"""
        for title in ("gingeroil.com for sale | Spaceship.com",
                      "Acrion.com is For Sale – Buy Premium Domain Name",
                      "Orbic.ai for sale | Spaceship.com"):
            html = f"<html><title>{title}</title><body>Buy it now.</body></html>"
            self.assertEqual(self.classify(html), "for_sale", title)

    def test_akamai_client_challenge_is_a_challenge(self):
        """Akamai 挑战页返回 200、标题 `Client Challenge`。

        判成 alive 等于把"我们被挡在门外"说成"站点正常"——比判错更糟，因为
        `alive` 会被当成可以提交的目标。评估集里 khanacademy.org 和
        addons.mozilla.org 都是这样。
        """
        html = ("<html><title>Client Challenge</title><body>Client Challenge "
                "A required part of this site couldn’t load. This may be due to a browser "
                "extension, network issues, or browser settings.</body></html>")
        self.assertEqual(self.classify(html), "challenge")

    def test_one_parking_provider_link_is_not_enough(self):
        """链到 Sedo 不算停放证据——讲域名的正常站都会链。

        这条信号全库命中 3 次、3 次全错（afternic.com 链到自己、keyworddiscovery.com
        链 above.com、whitebite.github.io 链 sedo.com），已停用。
        """
        html = ("<html><title>Domain Hunter</title><body>"
                "Free bulk domain availability checker. Buy domains at "
                '<a href="https://sedo.com/">Sedo</a>.</body></html>')
        self.assertEqual(self.classify(html), "normal")

    def test_normal_shop_mentioning_for_sale_is_not_parked(self):
        """正常电商页也会写 for sale。没有域名特征、正文又长，就不能判停放。"""
        html = (
            "<html><title>Used cars</title><body>"
            + "Buy this domain name cheap, cars for sale. " * 200
            + "</body></html>"
        )
        self.assertEqual(self.classify(html), "normal")

    def test_cloudflare_challenge(self):
        html = "<html><title>Just a moment...</title><body>Checking your browser</body></html>"
        self.assertEqual(self.classify(html), "challenge")

    def test_nginx_default_page(self):
        html = "<html><title>Welcome to nginx!</title><body>If you see this page, nginx is installed.</body></html>"
        self.assertEqual(self.classify(html), "placeholder")

    def test_suspended_account(self):
        html = "<html><title>Account Suspended</title><body>This account has been suspended.</body></html>"
        self.assertEqual(self.classify(html), "suspended")

    def test_real_site_is_normal(self):
        html = "<html><title>Awesome Tools</title><body>" + "We list developer tools. " * 100 + "</body></html>"
        self.assertEqual(self.classify(html), "normal")

    def test_recheck_interval_follows_verdict(self):
        """临时失败 3 天回看，死站 90 天。间隔错了会天天重复测同一批死站。"""
        self.assertEqual(health.next_check_at("transient", "2026-11-30"), "2026-12-03")
        self.assertEqual(health.next_check_at("alive", "2026-11-30"), "2026-12-30")
        self.assertEqual(health.next_check_at("blocked", "2026-11-30"), "2026-12-14")
        self.assertEqual(health.next_check_at("dead", "2026-11-30"), "2027-02-28")

    def test_status_code_from_error_code(self):
        self.assertEqual(health._status_of("download_http_403"), 403)
        self.assertEqual(health._status_of("dns_failure"), None)


class PublicAddressTest(unittest.TestCase):
    """解析到非公网地址时怎么处理。

    SSRF 防护要求"不能连内网"，但原来实现成"所有地址都必须是公网"——带一条
    内网 AAAA 的站被整个拒掉，而这些站用 IPv4 明明能开。我们只连一个地址。
    """

    def resolve(self, addresses):
        infos = [(2, 1, 6, "", (address, 443, 0, 0)) for address in addresses]
        with patch("linkmining.downloads.socket.getaddrinfo", return_value=infos):
            return downloads.public_address("https://example.com/")

    def test_mixed_addresses_pick_the_global_one(self):
        _parsed, port, address = self.resolve(["fe80::1", "93.184.216.34"])
        self.assertEqual(address, "93.184.216.34")
        self.assertEqual(port, 443)

    def test_all_private_is_refused(self):
        with self.assertRaises(CollectionError) as caught:
            self.resolve(["127.0.0.1", "10.0.0.5"])
        self.assertEqual(caught.exception.code, "non_public_address")

    def test_proxy_virtual_addresses_are_connectable(self):
        """`198.18.0.0/15` 是 TUN 代理的虚拟地址，**能连、能拿到真内容**。

        这一段被 `is_global` 判为 False，原来当成"数据里写了个内网地址"直接拒掉，
        从来没去连过。2026-11-30 那次 579 个站里 505 个被判 `dead`，根因就是这个——
        不是解析器坏了，是我们拒绝了唯一可用的通路。
        """
        _parsed, _port, address = self.resolve(["198.18.2.43"])
        self.assertEqual(address, "198.18.2.43")
        self.assertTrue(downloads.is_virtual_address(address))
        self.assertFalse(downloads.is_virtual_address("93.184.216.34"))

    def test_real_private_addresses_are_still_refused(self):
        """允许虚拟地址不能顺带放过真正的内网段——SSRF 防护还要在。"""
        for address in ("169.254.169.254", "10.1.2.3", "192.168.0.1"):
            with self.assertRaises(CollectionError) as caught:
                self.resolve([address])
            self.assertEqual(caught.exception.code, "non_public_address", address)


class TrustedContextTest(unittest.TestCase):
    """TLS 校验上下文必须同时装上 certifi 和系统证书库。

    只装系统库时，`example.com`（Cloudflare 2026 签发链）握手会失败在**我们这一侧**，
    然后被 `fetch` 当成"站点证书不可信"降级成 `verify_mode=CERT_NONE` 重试——对所有
    这类站点等于关掉证书校验。这不是判定错误，是安全问题。
    """

    def test_loads_both_stores(self):
        import certifi

        context = downloads._trusted_context()

        def names(ctx):
            return {dict(item[0] for item in cert.get("subject", ())).get("commonName", "")
                    for cert in ctx.get_ca_certs()}

        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        certifi_names = names(ssl.create_default_context(cafile=certifi.where()))
        system_names = names(ssl.create_default_context())
        # 并集必须覆盖两边各自独有的证书
        self.assertTrue((certifi_names - system_names) <= names(context))
        self.assertTrue((system_names - certifi_names) <= names(context))

    def test_builds_a_fresh_context_each_call(self):
        """上下文不是线程安全的，14 并发共用一个可能互相踩。"""
        self.assertIsNot(downloads._trusted_context(), downloads._trusted_context())


class FailureVerdictTest(unittest.TestCase):
    """抓取失败该判哪一类：分界线是**服务器有没有应答**，不是我们顺不顺利。

    这条线划错过一次：402 支付墙、451 法律原因、400、421/423/405/406/444 全都从
    "其余一律 transient"那个缺口漏进了 `transient`，100 条活站按连续失败的口径
    一周后会被判成 `dead`，日志上看不出任何异常。
    """

    def test_answered_refusals_are_blocked(self):
        """服务器答了话、但拒绝给我们看：站点活着，只是用不了。"""
        for code in ("download_http_402", "download_http_400", "download_http_451",
                     "download_http_421", "download_http_405", "download_http_406",
                     "download_http_423", "download_http_444", "download_http_464",
                     "download_http_401", "download_http_403", "download_http_429"):
            self.assertEqual(health.verdict_of_failure(code), "blocked", code)
            self.assertFalse(health.counts_as_failure(code), code)

    def test_200_we_could_not_read_is_alive(self):
        """200 拿到了，只是内容超限或编码不认识——站点是活的。"""
        for code in ("asset_too_large", "unsupported_content_encoding",
                     "download_http_202", "download_http_203", "download_http_204"):
            self.assertEqual(health.verdict_of_failure(code), "alive", code)

    def test_no_answer_is_transient(self):
        """没应答和 5xx 才可能是真的在坏，也只有这些累加失败计数。"""
        for code in ("download_transport_failure", "dns_failure", "download_http_503",
                     "download_http_502", "download_http_408"):
            self.assertEqual(health.verdict_of_failure(code), "transient", code)
            self.assertTrue(health.counts_as_failure(code), code)

    def test_redirect_trouble_is_blocked(self):
        """重定向打转是站点配置错，不是站点要死了。"""
        for code in ("redirect_loop", "redirect_limit", "redirect_without_location"):
            self.assertEqual(health.verdict_of_failure(code), "blocked", code)

    def test_our_own_failures_never_escalate(self):
        """出口代理挂了、URL 不合法、解析到非公网地址：既不能给站下结论，也不能当证据。"""
        for code in ("download_proxy_failure", "proxy_redirect_host_not_allowed",
                     "invalid_url", "non_public_address"):
            self.assertEqual(health.verdict_of_failure(code), "transient", code)
            self.assertFalse(health.counts_as_failure(code), code)

    def test_dns_failure_is_transient_not_dead(self):
        """解析失败不能直接判死。

        2026-11-30 实测：14 并发跑 579 个站，从第 62 条起解析器开始返回
        `198.18.2.x`（fake-IP 测试段），505 个站被判 `dead` 写进库——串行重查时全部正常解析。
        一次解析器抖动就能把一批活站扔进 90 天不复检的桶里。
        """
        with patch("linkmining.health.downloads.public_address",
                   side_effect=CollectionError("non_public_address")):
            result = health.check_site("https://sinkholed.example/")
        self.assertEqual(result.verdict, "transient")
        self.assertEqual(result.reason, "non_public_address")
        self.assertFalse(health.counts_as_failure(result.reason))

    def test_dns_failure_counts_towards_escalation(self):
        """真解析不出来要计入失败证据，三次之后照样认死——只是不再一次就判。"""
        with patch("linkmining.health.downloads.public_address",
                   side_effect=CollectionError("dns_failure")):
            result = health.check_site("https://gone.example/")
        self.assertEqual(result.verdict, "transient")
        self.assertTrue(health.counts_as_failure(result.reason))
        self.assertEqual(health.escalate(result.verdict, 2, reason=result.reason), ("dead", 3))

    def test_unknown_code_is_conservative(self):
        """未知码当"看不清、不算证据"：算失败会让一次代码改动把一批站慢慢判死。"""
        for code in ("some_new_code", None, "", "download_http_abc"):
            self.assertEqual(health.failure_rule(code), ("transient", False), code)

    def test_check_site_maps_402_to_blocked(self):
        """端到端走一遍：抓取层抛 402，结论必须是 blocked。

        只测 `verdict_of_failure` 不够——真正的缺口在 `check_site` 的 if 链上，
        表写对了但没接进去，库里还是 100 条活站挂着 transient。
        """
        with patch("linkmining.health.downloads.public_address",
                   return_value=(None, None, "1.2.3.4")), \
             patch("linkmining.health.downloads.fetch",
                   side_effect=CollectionError("download_http_402")):
            result = health.check_site("https://paywalled.example/")
        self.assertEqual(result.verdict, "blocked")
        self.assertEqual(result.reason, "download_http_402")
        self.assertEqual(result.http_status, 402)

    def test_check_site_maps_503_to_transient(self):
        with patch("linkmining.health.downloads.public_address",
                   return_value=(None, None, "1.2.3.4")), \
             patch("linkmining.health.downloads.fetch",
                   side_effect=CollectionError("download_http_503")):
            result = health.check_site("https://maintenance.example/")
        self.assertEqual(result.verdict, "transient")
        self.assertTrue(health.counts_as_failure(result.reason))


class NxdomainTest(unittest.TestCase):
    """fake-IP 代理对**任何**域名都返回虚拟地址，包括不存在的。

    实测 `this-domain-really-does-not-exist-xyz123.com` 照样拿到 `198.18.3.168`，
    于是 `getaddrinfo` 永不抛异常、`dns_failure` 永不触发，死域名全被记成
    `transport_failure`。118 条评估集里 `dead` 召回因此从 1.0 掉到 0.36。
    修法是拿 DoH 当第二份事实，但只认 NXDOMAIN。
    """

    def test_nxdomain_is_dead(self):
        with patch("linkmining.health.downloads.public_address",
                   return_value=(urlsplit("https://gone.example/"), 443, "198.18.3.168")), \
                patch("linkmining.health.downloads.dns_status", return_value=3):
            result = health.check_site("https://gone.example/")
        self.assertEqual(result.verdict, "dead")
        self.assertEqual(result.reason, "dns_nxdomain")
        self.assertEqual(result.evidence["dns_status"], 3)

    def test_servfail_and_errors_do_not_kill_the_site(self):
        """SERVFAIL、DoH 超时都不是"域名不存在"的证据——拿它判死会误杀。"""
        for status in (2, 5, None, 0):
            with patch("linkmining.health.downloads.public_address",
                       return_value=(urlsplit("https://maybe.example/"), 443, "198.18.3.9")), \
                    patch("linkmining.health.downloads.dns_status", return_value=status), \
                    patch("linkmining.health.downloads.fetch",
                          side_effect=CollectionError("download_transport_failure")):
                result = health.check_site("https://maybe.example/")
            self.assertEqual(result.verdict, "transient", status)

    def test_real_addresses_skip_the_doh_query(self):
        """地址是真的就没必要多打一次 DNS——正常网络下不该有这个开销。"""
        with patch("linkmining.health.downloads.public_address",
                   return_value=(urlsplit("https://plain.example/"), 443, "93.184.216.34")), \
                patch("linkmining.health.downloads.dns_status") as doh, \
                patch("linkmining.health.downloads.fetch",
                      side_effect=CollectionError("download_transport_failure")):
            health.check_site("https://plain.example/")
        doh.assert_not_called()

    def test_doh_status_is_cached_per_host(self):
        calls = []

        class FakeResponse:
            status_code = 200

            @staticmethod
            def json():
                return {"Status": 3}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, **kwargs):
                calls.append(kwargs["params"]["name"])
                return FakeResponse()

        downloads._DNS_STATUS.clear()
        self.addCleanup(downloads._DNS_STATUS.clear)
        with patch("linkmining.downloads.httpx.Client", FakeClient):
            self.assertEqual(downloads.dns_status("gone.example"), 3)
            self.assertEqual(downloads.dns_status("gone.example"), 3)
        self.assertEqual(calls, ["gone.example"])

    def reset_doh(self):
        downloads._DNS_STATUS.clear()
        downloads._DOH_STATE.update(
            active=downloads.DOH_ENDPOINTS[0], consecutive_failures=0, gave_up=False)
        self.addCleanup(downloads._DNS_STATUS.clear)

    def test_failing_endpoint_falls_back_to_the_next(self):
        """单个 DoH 端点会静默失效：实测 `1.1.1.1` 被 RST 时其它三个都正常。

        DoH 一挂，"域名不存在"就查不出来，`dead` 静默退化成 `transient`——
        118 条评估集上直接从 22 条掉到 8 条，日志上没有任何异常。
        """
        self.reset_doh()
        tried = []

        class FakeResponse:
            status_code = 200

            @staticmethod
            def json():
                return {"Status": 3}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, **kwargs):
                tried.append(url)
                if url == downloads.DOH_ENDPOINTS[0]:
                    raise httpx.ConnectError("boom")
                return FakeResponse()

        with patch("linkmining.downloads.httpx.Client", FakeClient):
            self.assertEqual(downloads.dns_status("gone.example"), 3)
        self.assertEqual(tried[0], downloads.DOH_ENDPOINTS[0])
        self.assertEqual(downloads.doh_stats()["active"], downloads.DOH_ENDPOINTS[1])

    def test_gives_up_after_three_total_failures(self):
        """全端点连续失败就别再逐条等超时了——但必须留下 `gave_up` 这个事实。"""
        self.reset_doh()

        class BrokenClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, *args, **kwargs):
                raise httpx.ConnectError("boom")

        with patch("linkmining.downloads.httpx.Client", BrokenClient):
            for host in ("a.example", "b.example", "c.example"):
                self.assertIsNone(downloads.dns_status(host))
            self.assertTrue(downloads.doh_stats()["gave_up"])
            # 已经放弃之后不再发起请求
            self.assertIsNone(downloads.dns_status("d.example"))

    def test_nxdomain_counts_as_terminal_dead_when_reconciling(self):
        self.assertEqual(health.reconcile("dead", "dns_nxdomain", 0), ("dead", 0, False))


class DeepUrlTest(unittest.TestCase):
    """深路径 404 不等于站点死了。

    实测 `dead` 832 条里 **352 条是深路径 404**（`unctad.org/en/Pages/...` 这种
    老页面没了），首页好好的。把这种站判死，等于把一个还能投稿的站丢掉。
    """

    def check(self, url, pages):
        def fake_fetch(target, **kwargs):
            outcome = pages[target]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch("linkmining.health.downloads.public_address",
                   return_value=(None, None, "1.2.3.4")), \
             patch("linkmining.health.downloads.fetch", side_effect=fake_fetch):
            return health.check_site(url)

    def page(self, url, html):
        return Download(html.encode(), url, "text/html")

    def test_deep_404_with_working_root_is_alive(self):
        url = "https://x.example/old/page.html"
        result = self.check(url, {
            url: CollectionError("download_http_404"),
            "https://x.example/": self.page(
                "https://x.example/",
                "<html><title>Real Site</title><body>" + "we publish articles. " * 200 + "</body></html>"),
        })
        self.assertEqual(result.verdict, "alive")
        self.assertIn("url_404", result.reason)
        self.assertEqual(result.evidence["root_status"], 200)
        self.assertEqual(result.evidence["root_kind"], "normal")

    def test_deep_404_with_parked_root_is_parked(self):
        """根路径 200 也可能是个停放页，不能只看状态码。"""
        url = "https://x.example/old/page.html"
        result = self.check(url, {
            url: CollectionError("download_http_404"),
            "https://x.example/": self.page(
                "https://x.example/",
                "<html><title>This domain is for sale</title><body>Buy this domain today.</body></html>"),
        })
        self.assertEqual(result.verdict, "parked")
        self.assertIn("root_for_sale", result.reason)

    def test_deep_404_with_blocked_root_is_blocked(self):
        url = "https://x.example/old/page.html"
        result = self.check(url, {
            url: CollectionError("download_http_404"),
            "https://x.example/": CollectionError("download_http_403"),
        })
        self.assertEqual(result.verdict, "blocked")

    def test_root_404_is_still_dead(self):
        """整站都 404 才是真死。"""
        url = "https://x.example/old/page.html"
        result = self.check(url, {
            url: CollectionError("download_http_404"),
            "https://x.example/": CollectionError("download_http_404"),
        })
        self.assertEqual(result.verdict, "dead")
        self.assertEqual(result.reason, "http_404")

    def test_root_url_404_needs_no_retry(self):
        """website_url 本身就是根路径时不用多探一次。"""
        url = "https://x.example/"
        result = self.check(url, {url: CollectionError("download_http_404")})
        self.assertEqual(result.verdict, "dead")


class SiteFailureEscalationTest(unittest.TestCase):
    """连续失败升级：单次 transient 不判死，连续三次才认。

    之前没有这一步，578 条永远停在 `transient`——既不敢当死站丢掉，也不会自己
    好转。反过来单次 5xx 就判死会误杀正在维护的站点。
    """

    def test_single_failure_stays_transient(self):
        self.assertEqual(health.escalate("transient", 0, reason="http_503"), ("transient", 1))

    def test_second_failure_stays_transient(self):
        self.assertEqual(health.escalate("transient", 1, reason="http_503"), ("transient", 2))

    def test_third_failure_becomes_dead(self):
        self.assertEqual(health.escalate("transient", 2, reason="http_503"), ("dead", 3))

    def test_same_day_recheck_does_not_accumulate(self):
        """相隔五分钟的两次抓取不是两份独立证据。

        否则 `check-sites --force` 连跑三轮就能把站判死——这是我自己会踩的操作。
        """
        self.assertEqual(
            health.escalate("transient", 2, counted=False, reason="http_503"), ("transient", 2))

    def test_alive_resets_the_counter(self):
        self.assertEqual(health.escalate("alive", 2, reason="http_200"), ("alive", 0))

    def test_blocked_resets_but_never_escalates(self):
        """blocked 是"我们被挡在门外"，没看到站点状态——算失败会把 Cloudflare 站点全判死。"""
        self.assertEqual(health.escalate("blocked", 2, reason="http_403"), ("blocked", 0))
        self.assertEqual(
            health.escalate("blocked", 2, counted=False, reason="http_403"), ("blocked", 0))

    def test_parked_and_dead_pass_through(self):
        self.assertEqual(health.escalate("parked", 1, reason="parked_page"), ("parked", 0))
        self.assertEqual(health.escalate("dead", 0, reason="http_404"), ("dead", 0))

    def test_threshold_is_configurable(self):
        self.assertEqual(health.escalate("transient", 0, threshold=1, reason="http_503"), ("dead", 1))

    def test_garbage_counter_does_not_crash(self):
        self.assertEqual(health.escalate("transient", None, reason="http_503"), ("transient", 1))
        self.assertEqual(health.escalate("transient", "x", reason="http_503"), ("transient", 1))


class AnsweredFailureTest(unittest.TestCase):
    """服务器应答过的 transient 不算"站点在变坏"的证据。

    判断标准只有一条：**服务器有没有应答**。应答了（任何 4xx、重定向异常、
    内容超限）说明站点活着，只是我们用不了。按"只要 transient 就累加"的口径，
    库里的 402 支付墙 30 条、400 13 条、redirect_loop 13 条、asset_too_large 9 条
    会在一周后被判成 dead——都是活站。
    """

    def test_transport_and_dns_count(self):
        for reason in ("transport_failure", "download_transport_failure", "dns_failure"):
            self.assertTrue(health.counts_as_failure(reason), reason)

    def test_server_errors_count(self):
        for reason in ("http_500", "http_502", "http_503", "http_520", "http_530",
                       "download_http_500"):
            self.assertTrue(health.counts_as_failure(reason), reason)

    def test_answered_statuses_do_not_count(self):
        for reason in ("download_http_402", "download_http_400", "http_404", "http_403",
                       "download_http_421", "download_http_405", "download_http_451"):
            self.assertFalse(health.counts_as_failure(reason), reason)

    def test_our_own_limits_do_not_count(self):
        """内容超限、编码不认识、重定向成环——是我们的上限或站点的配置，不是站点在坏。"""
        for reason in ("asset_too_large", "unsupported_content_encoding", "invalid_url",
                       "redirect_loop", "redirect_limit", "redirect_without_location"):
            self.assertFalse(health.counts_as_failure(reason), reason)

    def test_unknown_reason_does_not_count(self):
        """没见过的原因不累加：宁可不判死，也不能凭一个认不出的错误码把活站杀掉。"""
        for reason in ("", "ValueError", "http_", "http_abc"):
            self.assertFalse(health.counts_as_failure(reason), reason)

    def test_answered_failure_resets_the_streak(self):
        """服务器答了 402，说明站活着——连续失败的证据链断了，计数归零。"""
        self.assertEqual(
            health.escalate("transient", 2, reason="download_http_402"), ("transient", 0))
        self.assertEqual(
            health.escalate("transient", 2, reason="asset_too_large"), ("transient", 0))

    def test_real_failure_still_escalates(self):
        self.assertEqual(health.escalate("transient", 2, reason="transport_failure"), ("dead", 3))

    def test_same_day_recheck_keeps_the_streak(self):
        """同一天重复检测既不累加也不清零——那天已经算过一次了。"""
        self.assertEqual(
            health.escalate("transient", 2, counted=False, reason="download_http_402"),
            ("transient", 2))


class HostDedupTest(unittest.TestCase):
    """同一个站点在一次运行里只判一次。

    按资源逐条判会在库里留下 57 个自相矛盾的 hostname——`chiark.greenend.org.uk`
    既是 `alive` 又是 `dead`，`comp.nus.edu.sg` 28 条在 `alive` / `blocked` 之间
    分裂。同一次运行里同一个站得出两个答案，说明我们问的不是"这个站怎么样"，
    而是"这一次请求顺不顺"。
    """

    def row(self, resource_id, url, **overrides):
        base = {"id": resource_id, "hostname": urlsplit(url).hostname, "website_url": url,
                "site_verdict": "transient", "site_checked_at": "2020-01-01 00:00:00",
                "site_failures": 0}
        base.update(overrides)
        return base

    def test_one_fetch_per_host_and_shared_verdict(self):
        rows = [self.row("a" * 64, "https://x.example/deep/page"),
                self.row("b" * 64, "https://x.example/other")]
        worker = FakeWorker([], resources=rows)
        calls = []

        def fake_check(url, timeout=10):
            calls.append(url)
            return health.SiteCheck("alive", "ok")

        with patch("linkmining.cli.health.check_site", side_effect=fake_check):
            summary = cli.check_sites(worker, limit=10, workers=1, force=True)

        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(summary["deduped"], 1)
        self.assertEqual({item["verdict"] for item in worker.checks}, {"alive"})
        self.assertEqual(len(worker.checks), 2)

    def test_root_path_is_checked_first(self):
        """代表 URL 选根路径：`check_site` 遇深路径 404 本来就要回探根，从根开始少一次请求。"""
        rows = [self.row("a" * 64, "https://x.example/a/very/long/path/here"),
                self.row("b" * 64, "https://x.example/")]
        worker = FakeWorker([], resources=rows)
        calls = []
        with patch("linkmining.cli.health.check_site",
                   side_effect=lambda url, timeout=10: (calls.append(url),
                                                        health.SiteCheck("alive", "ok"))[1]):
            cli.check_sites(worker, limit=10, workers=1, force=True)
        self.assertEqual(calls, ["https://x.example/"])

    def test_different_hosts_are_checked_separately(self):
        rows = [self.row("a" * 64, "https://x.example/"), self.row("b" * 64, "https://y.example/")]
        worker = FakeWorker([], resources=rows)
        calls = []
        with patch("linkmining.cli.health.check_site",
                   side_effect=lambda url, timeout=10: (calls.append(url),
                                                        health.SiteCheck("alive", "ok"))[1]):
            summary = cli.check_sites(worker, limit=10, workers=1, force=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(summary["deduped"], 0)

    def test_root_404_falls_back_to_the_deep_path(self):
        """整站挂在子路径下的站点，根路径本来就是 404。

        GitHub Pages 的 `<user>.github.io/<repo>/` 就是这种：25 个深路径域名实测有 3 个
        根路径与深路径结论不同，`dmitrybaranovskiy.github.io` 深路径 200、根路径 404。
        只探根会把它判成 `dead`，而 `dead` 的复检间隔是 90 天。
        """
        rows = [self.row("a" * 64, "https://x.example/repo/"),
                self.row("b" * 64, "https://x.example/")]
        worker = FakeWorker([], resources=rows)
        calls = []

        def fake_check(url, timeout=10):
            calls.append(url)
            if url == "https://x.example/":
                return health.SiteCheck("dead", "http_404", http_status=404)
            return health.SiteCheck("alive", "ok")

        with patch("linkmining.cli.health.check_site", side_effect=fake_check):
            cli.check_sites(worker, limit=10, workers=1, force=True)

        self.assertEqual(calls, ["https://x.example/", "https://x.example/repo/"])
        self.assertEqual({item["verdict"] for item in worker.checks}, {"alive"})

    def test_both_paths_dead_stays_dead(self):
        """回探也死了才认死——多一次请求，但不多一条误判。"""
        rows = [self.row("a" * 64, "https://x.example/repo/"),
                self.row("b" * 64, "https://x.example/")]
        worker = FakeWorker([], resources=rows)
        calls = []

        def fake_check(url, timeout=10):
            calls.append(url)
            return health.SiteCheck("dead", "http_404", http_status=404)

        with patch("linkmining.cli.health.check_site", side_effect=fake_check):
            cli.check_sites(worker, limit=10, workers=1, force=True)

        self.assertEqual(len(calls), 2)
        self.assertEqual({item["verdict"] for item in worker.checks}, {"dead"})

    def test_rows_without_hostname_are_not_merged(self):
        """没有 hostname 的行各自成组——空 key 会把它们撮成一堆，当成同一个站判一次。"""
        rows = [{"id": "a" * 64, "hostname": None, "website_url": "https://x.example/one",
                 "site_verdict": None, "site_checked_at": None, "site_failures": 0},
                {"id": "b" * 64, "hostname": None, "website_url": "https://y.example/two",
                 "site_verdict": None, "site_checked_at": None, "site_failures": 0}]
        worker = FakeWorker([], resources=rows)
        calls = []
        with patch("linkmining.cli.health.check_site",
                   side_effect=lambda url, timeout=10: (calls.append(url),
                                                        health.SiteCheck("alive", "ok"))[1]):
            summary = cli.check_sites(worker, limit=10, workers=1, force=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(summary["deduped"], 0)

    def test_blocked_root_does_not_trigger_a_second_request(self):
        """只有 404/410 才回探：403 是对方在挡，换个路径问也一样，白花一次请求。"""
        rows = [self.row("a" * 64, "https://x.example/repo/"),
                self.row("b" * 64, "https://x.example/")]
        worker = FakeWorker([], resources=rows)
        calls = []

        def fake_check(url, timeout=10):
            calls.append(url)
            return health.SiteCheck("blocked", "download_http_403", http_status=403)

        with patch("linkmining.cli.health.check_site", side_effect=fake_check):
            cli.check_sites(worker, limit=10, workers=1, force=True)

        self.assertEqual(calls, ["https://x.example/"])


class MergeSitesTest(unittest.TestCase):
    """目录站归并：一个站只留一条代表资源。

    资源身份含 `target_url`，同一个目录站的不同详情页各自成了独立资源
    （`addons.mozilla.org` 26 条、`reddit.com` 71 条）。13915 条资源只对应
    11560 个域名，多出来的会被重复检测、重复分析、在导出里重复出现。
    """

    def row(self, resource_id, hostname="x.example", entry_status=None, merged_into=None):
        return {"id": resource_id, "hostname": hostname, "entry_status": entry_status,
                "merged_into": merged_into}

    def test_row_with_an_entry_represents_the_site(self):
        """代表行要承担"这个站还能不能投"的判断，手里有入口的那条信息最多。"""
        rows = [self.row("a", entry_status="not_found"),
                self.row("b", entry_status="found"),
                self.row("c", entry_status=None)]
        self.assertEqual(merge.canonical_of(rows)["id"], "b")

    def test_undecided_row_beats_a_known_empty_one(self):
        """判过没入口的（not_found）不如没判过的——后者还可能有入口。"""
        rows = [self.row("a", entry_status="not_found"), self.row("b", entry_status=None)]
        self.assertEqual(merge.canonical_of(rows)["id"], "b")

    def test_ties_break_by_id_so_the_choice_is_stable(self):
        """同一档按 id 取最小：否则每次跑都可能换代表行，白写一堆更新。"""
        rows = [self.row("b"), self.row("a"), self.row("c")]
        self.assertEqual(merge.canonical_of(rows)["id"], "a")

    def test_duplicates_point_at_the_canonical(self):
        rows = [self.row("a"), self.row("b"), self.row("c")]
        changes = merge.plan_merge(rows)
        self.assertEqual(sorted(change["id"] for change in changes), ["b", "c"])
        self.assertEqual({change["merged_into"] for change in changes}, {"a"})

    def test_single_row_hosts_are_untouched(self):
        rows = [self.row("a", hostname="one.example"), self.row("b", hostname="two.example")]
        self.assertEqual(merge.plan_merge(rows), [])

    def test_already_merged_rows_produce_no_changes(self):
        """跑第二遍不该再写一次——否则每次同步都是 2355 条无意义的 UPDATE。"""
        rows = [self.row("a"), self.row("b", merged_into="a"), self.row("c", merged_into="a")]
        self.assertEqual(merge.plan_merge(rows), [])

    def test_stale_pointer_is_corrected(self):
        """代表行换了（原来指向 c，现在该指向 a）要改过来，不能只算"该合并的"。"""
        rows = [self.row("a", entry_status="found"), self.row("b", merged_into="c"),
                self.row("c")]
        changes = merge.plan_merge(rows)
        self.assertIn({"id": "b", "merged_into": "a"}, changes)

    def test_rows_without_hostname_are_left_alone(self):
        """没有 hostname 的行不能凭"都是空字符串"被撮成一组。"""
        rows = [self.row("a", hostname=None), self.row("b", hostname=None)]
        self.assertEqual(merge.plan_merge(rows), [])

    def test_undo_clears_every_pointer(self):
        rows = [self.row("a"), self.row("b", merged_into="a"), self.row("c", merged_into="a")]
        self.assertEqual(merge.unmerge(rows),
                         [{"id": "b", "merged_into": None},
                          {"id": "c", "merged_into": None}])

    def test_summary_counts_both_directions(self):
        rows = [self.row("a"), self.row("b", merged_into="a"), self.row("c")]
        summary = merge.summarize(rows, [{"id": "c", "merged_into": "a"},
                                         {"id": "b", "merged_into": None}])
        self.assertEqual(summary["resources"], 3)
        self.assertEqual(summary["sites"], 1)
        self.assertEqual(summary["merging"], 1)
        self.assertEqual(summary["unmerging"], 1)


class EntryRowsTest(unittest.TestCase):
    """`/entries` 每页 50 条、按 id 排序，游标是上一页最后一条的 id。

    分页写错有两种表现，都不会报错：只看第一页（628 条入口只拿到 50 条），
    或者游标不前进（无限循环）。
    """

    def test_walks_every_page(self):
        class Paged:
            def __init__(self):
                self.pages = [([{"id": "a"}, {"id": "b"}], "b"), ([{"id": "c"}], None)]
                self.calls = []

            def request(self, method, path, *, params=None, **kwargs):
                self.calls.append(dict(params or {}))
                items, after = self.pages[len(self.calls) - 1]
                return {"items": items, "after": after}

        worker = Paged()
        rows = list(cli.entry_rows(worker, {"changed": "true"}))
        self.assertEqual([row["id"] for row in rows], ["a", "b", "c"])
        self.assertEqual(worker.calls, [{"changed": "true"},
                                        {"changed": "true", "after": "b"}])


class PageFingerprintTest(unittest.TestCase):
    """入口页内容指纹：回答状态码回答不了的问题。

    投稿页从"接收投稿"改成"已停止接收投稿"，状态码一直是 200，从 `http_status`
    和 `final_url` 上都看不出任何变化。指纹只解决"变了没有"——变了就重新跑一次
    `confirm_entry`，所以宁可敏感。
    """

    def html(self, body, script="", field="url"):
        return (f"<html><head><title>Submit</title><script>{script}</script></head>"
                f"<body><h1>Submit your tool</h1><p>{body}</p>"
                f"<form><input name=\"{field}\"><textarea name=\"desc\"></textarea></form>"
                f"</body></html>")

    def test_same_content_same_hash(self):
        first = entries.page_fingerprint(self.html("Tell us about your tool."))
        second = entries.page_fingerprint(self.html("Tell us about your tool."))
        self.assertEqual(first, second)

    def test_whitespace_and_tag_changes_are_not_a_rewrite(self):
        """排版改动不该算改版——否则每次站点改样式都要重判一遍入口。"""
        plain = entries.page_fingerprint(self.html("Tell us about your tool."))
        reflowed = entries.page_fingerprint(
            self.html("Tell us\n\n    about   your tool.").replace("<p>", "<div><p>"))
        self.assertEqual(plain[0], reflowed[0])

    def test_script_changes_are_ignored(self):
        """script 里有时间戳、nonce、构建号，每次都不同，不能进指纹。"""
        first = entries.page_fingerprint(self.html("Tell us about your tool.", "var t=1;"))
        second = entries.page_fingerprint(self.html("Tell us about your tool.", "var t=2;"))
        self.assertEqual(first[0], second[0])

    def test_real_text_change_changes_the_hash(self):
        before = entries.page_fingerprint(self.html("Tell us about your tool."))
        after = entries.page_fingerprint(self.html("We have stopped accepting submissions."))
        self.assertNotEqual(before[0], after[0])
        self.assertGreater(after[1], 0)

    def test_form_change_changes_the_hash(self):
        """正文只改一句话、表单从"填网址"换成"留邮箱"，这一项更值得看。"""
        before = entries.page_fingerprint(self.html("Tell us about your tool.", field="url"))
        after = entries.page_fingerprint(self.html("Tell us about your tool.", field="email"))
        self.assertNotEqual(before[0], after[0])

    def test_hash_is_sha256_hex_and_length_is_text_length(self):
        digest, length = entries.page_fingerprint(self.html("abc"))
        self.assertEqual(len(digest), 64)
        self.assertTrue(all(char in "0123456789abcdef" for char in digest))
        self.assertGreater(length, 0)

    def test_empty_page_still_hashes(self):
        """空页面也要给指纹：返回 None 会被 Worker 当成"这次没抓到"，保留旧值。"""
        digest, length = entries.page_fingerprint("")
        self.assertEqual(len(digest), 64)
        self.assertEqual(length, 0)

    def test_volatile_timestamps_are_masked(self):
        """页脚的"生成于 21:58"一分钟变一次，但它跟投稿页有没有改毫无关系。

        实测 `freehostforum.com/register` 就是这个形态：正文长度恒为 2415 字符，
        15 分钟里却出现了三个指纹，差别只在页脚的分钟数。不抹掉这类内容，
        指纹就退化成"每次复检都报改版"的噪声。
        """
        first = entries.page_fingerprint(self.html("Generated at 21:58 PM."))
        second = entries.page_fingerprint(self.html("Generated at 22:03 PM."))
        self.assertEqual(first[0], second[0])

    def test_volatile_dates_are_masked(self):
        for left, right in [("2026-12-01", "2026-12-02"),
                            ("12/01/2026", "12/02/2026"),
                            ("Nov 30, 2026", "Dec 1, 2026")]:
            with self.subTest(pair=(left, right)):
                self.assertEqual(entries.page_fingerprint(self.html(f"Updated {left}"))[0],
                                 entries.page_fingerprint(self.html(f"Updated {right}"))[0])

    def test_numbers_still_count_as_content(self):
        """只抹时间，不抹数字：价格从 $99 变 $199 是真的变了，必须报出来。"""
        cheap = entries.page_fingerprint(self.html("Listing fee: $99."))
        pricey = entries.page_fingerprint(self.html("Listing fee: $199."))
        self.assertNotEqual(cheap[0], pricey[0])

    def test_attach_page_adds_the_fingerprint(self):
        page = Download(body=self.html("Tell us about your tool.").encode(),
                        url="https://x.example/submit", content_type="text/html")
        verdict = {"entries": [{"url": "https://x.example/submit"},
                               {"url": "https://x.example/other"}]}
        cli._attach_page(verdict, page, "https://x.example/submit")
        first = verdict["entries"][0]
        self.assertEqual(first["http_status"], 200)
        self.assertEqual(len(first["page_hash"]), 64)
        self.assertIn("page_hash_len", first)
        # 不是这个 URL 的入口行不该被挂上指纹。
        self.assertNotIn("page_hash", verdict["entries"][1])

    def test_undecodable_body_leaves_no_fingerprint(self):
        """编码认不出来就不给指纹——抓取失败不是"页面变了"。"""
        page = Download(body=b"\xff\xfe\x00bad", url="https://x.example/submit",
                        content_type="text/html")
        verdict = {"entries": [{"url": "https://x.example/submit"}]}
        with patch("linkmining.cli.decode_text", side_effect=UnicodeError("boom")):
            cli._attach_page(verdict, page, "https://x.example/submit")
        self.assertNotIn("page_hash", verdict["entries"][0])
        self.assertEqual(verdict["entries"][0]["http_status"], 200)


class ReconcileTest(unittest.TestCase):
    """规则改过之后，旧结论不会自己变成新规则的形状。

    2026-11-30 之前"解析失败直接判死"，留下 476 条 `dead` + `dns_failure` + 连续失败
    **0** 次。这个组合在现行规则下不可能出现，而 `dead` 的复检间隔是 90 天——不修就是
    让 476 个站静默消失三个月。`reconcile` 只做账目对平，不联网、不重判。
    """

    def test_dead_by_dns_failure_without_evidence_becomes_transient(self):
        """旧规则一次解析失败就判死，现行规则要跨三个复检周期。"""
        self.assertEqual(health.reconcile("dead", "dns_failure", 0), ("transient", 0, True))

    def test_dead_with_three_failures_stays_dead(self):
        """真攒够三次的不能改回去——那是有证据的结论。"""
        self.assertEqual(health.reconcile("dead", "transport_failure", 3), ("dead", 3, False))

    def test_terminal_reasons_stay_dead(self):
        """404/410 是服务器明确说"这个地址没有"，不靠连续失败升级，不该被动。"""
        for reason in ("http_404", "http_410", "no_url"):
            self.assertEqual(health.reconcile("dead", reason, 0), ("dead", 0, False), reason)

    def test_answered_failures_are_reruled_and_lose_the_count(self):
        """402 支付墙现在算 `blocked`（服务器答了话），计数也必须归零。

        这正是 `FAILURE_CODES` 一张表管两件事的意义：结论改了、计数没改，
        就会重演"100 条活站挂在 transient 下、一周后被连续失败判死"那次。
        """
        self.assertEqual(
            health.reconcile("transient", "download_http_402", 2), ("blocked", 0, True))

    def test_success_paths_are_left_alone(self):
        """`ok` / `challenge_page` 不是失败码，结论就是当时看到的那个。"""
        for verdict, reason in (("alive", "ok"), ("blocked", "challenge_page"),
                                ("parked", "domain_for_sale"), ("alive", "url_404_site_alive")):
            self.assertEqual(health.reconcile(verdict, reason, 0), (verdict, 0, False), reason)

    def test_transient_past_threshold_is_escalated(self):
        """反过来也要修：攒够三次还挂着 transient 的，应该已经是 dead。"""
        self.assertEqual(health.reconcile("transient", "http_503", 3), ("dead", 3, True))

    def test_cli_writes_projection_only(self):
        """重算不能伪造一条检测记录——`site_checks` 是历史，没检测就不能覆盖。"""
        resource = {"id": "b" * 64, "hostname": "x.example", "website_url": "https://x.example",
                    "site_verdict": "dead", "site_reason": "dns_failure", "site_failures": 0}
        worker = FakeWorker([], resources=[resource])
        result = cli.reconcile_sites(worker)
        self.assertEqual(result["changed"], 1)
        self.assertEqual(len(worker.checks), 1)
        sent = worker.checks[0]
        self.assertEqual(sent["verdict"], "transient")
        self.assertTrue(sent["reconciled"])
        self.assertNotIn("checked_at", sent)

    def test_cli_dry_run_writes_nothing(self):
        resource = {"id": "b" * 64, "hostname": "x.example", "website_url": "https://x.example",
                    "site_verdict": "dead", "site_reason": "dns_failure", "site_failures": 0}
        worker = FakeWorker([], resources=[resource])
        result = cli.reconcile_sites(worker, dry_run=True)
        self.assertEqual(result["changed"], 1)
        self.assertEqual(worker.checks, [])


class SiteCheckWiringTest(unittest.TestCase):
    """`check-sites` 要把计数算出来并写回去。规则对了但没接线，等于没做。"""

    def row(self, **overrides):
        base = {"id": "a" * 64, "hostname": "x.example", "website_url": "https://x.example",
                "site_verdict": "transient", "site_checked_at": "2020-01-01 00:00:00",
                "site_failures": 2}
        base.update(overrides)
        return base

    def run_check(self, row, verdict, reason="http_503"):
        worker = FakeWorker([], resources=[row])
        with patch("linkmining.cli.health.check_site",
                   return_value=health.SiteCheck(verdict, reason)):
            summary = cli.check_sites(worker, limit=10, workers=1, force=True)
        return summary, worker.checks

    def test_third_failure_is_written_as_dead(self):
        summary, sent = self.run_check(self.row(), "transient")
        self.assertEqual(summary["escalated"], 1)
        self.assertEqual(summary["dead"], 1)
        self.assertEqual(summary["transient"], 0)
        self.assertEqual(sent[0]["verdict"], "dead")
        self.assertEqual(sent[0]["site_failures"], 3)
        self.assertIn("连续 3 次失败", sent[0]["reason"])
        self.assertEqual(sent[0]["evidence"]["escalated_from"], "transient")

    def test_same_day_recheck_keeps_the_counter(self):
        """同一天内重复检测不累加。

        这条同时是**时区 bug 的回归测试**：`site_checked_at` 是 UTC 写的，如果拿
        `date.today()`（本地日期）去比，在 UTC 之后的时区（PST 下午 4 点以后）本地
        还是 30 号、UTC 已经是 1 号，`counted` 就变成 True——`--force` 连跑两轮能把
        一个站判死。这个用例在本机下午 4 点后跑会失败，正是它暴露了那个 bug。
        """
        today = datetime.now(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        summary, sent = self.run_check(self.row(site_checked_at=today), "transient")
        self.assertEqual(summary["escalated"], 0)
        self.assertEqual(sent[0]["verdict"], "transient")
        self.assertEqual(sent[0]["site_failures"], 2)

    def test_alive_clears_the_counter(self):
        summary, sent = self.run_check(self.row(), "alive", reason="ok")
        self.assertEqual(summary["alive"], 1)
        self.assertEqual(sent[0]["site_failures"], 0)

    def test_dry_run_writes_nothing(self):
        worker = FakeWorker([], resources=[self.row()])
        with patch("linkmining.cli.health.check_site",
                   return_value=health.SiteCheck("transient", "http_503")):
            cli.check_sites(worker, limit=10, workers=1, force=True, dry_run=True)
        self.assertEqual(worker.checks, [])

    def test_deep_url_rescue_is_counted(self):
        """深路径 404 回探根路径判活的，要在汇总里单独看得见。"""
        summary, sent = self.run_check(self.row(), "alive", reason="url_404_site_alive")
        self.assertEqual(summary["url_gone"], 1)
        self.assertEqual(summary["alive"], 1)

    def test_own_infrastructure_failure_is_not_counted(self):
        """出口代理挂了不算"站点在变坏"：自己的问题不能把站判死。

        接线漏了的话 `counts_as_failure` 只是躺着的一个函数——代理抖三下，
        一批站就被连续失败判成 `dead`，而且日志上看不出来。
        """
        summary, sent = self.run_check(self.row(), "transient", reason="download_proxy_failure")
        self.assertEqual(sent[0]["verdict"], "transient")
        self.assertEqual(sent[0]["site_failures"], 0)
        self.assertEqual(summary["not_counted"], 1)
        self.assertEqual(summary["escalated"], 0)

    def test_blocked_resets_the_counter(self):
        """402 支付墙现在是 `blocked`：不升级，也不该把计数留着继续涨。"""
        summary, sent = self.run_check(self.row(), "blocked", reason="download_http_402")
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["escalated"], 0)
        self.assertEqual(sent[0]["site_failures"], 0)

    def test_batch_of_environment_failures_is_not_written(self):
        """一批里过半是"我们这一侧"的失败，整批不写回。

        2026-11-30 没有这道防线：14 并发跑 579 个站，从第 62 条起解析器开始返回
        `198.18.2.x`（fake-IP 测试段），507 个活站被写成 `dead`，事后只能靠 `--reason` 手工捞回来。
        """
        rows = [self.row(id=f"{i:064x}", hostname=f"s{i}.example") for i in range(20)]
        worker = FakeWorker([], resources=rows)
        with patch("linkmining.cli.health.check_site",
                   return_value=health.SiteCheck("transient", "non_public_address")):
            summary = cli.check_sites(worker, limit=20, workers=1, force=True)
        self.assertEqual(worker.checks, [])
        self.assertEqual(summary["env_skipped"], 20)
        self.assertEqual(summary["written"], 0)

    def test_a_few_environment_failures_still_get_written(self):
        """偶尔一条是代理抖动，照常写回——防线只在"过半"时才拦。"""
        rows = [self.row(id=f"{i:064x}", hostname=f"s{i}.example") for i in range(20)]

        def probe(url, timeout=10):
            return health.SiteCheck("transient", "non_public_address") if url.endswith("s0.example") \
                else health.SiteCheck("alive", "ok")

        worker = FakeWorker([], resources=rows)
        with patch("linkmining.cli.health.check_site", side_effect=probe):
            summary = cli.check_sites(worker, limit=20, workers=1, force=True)
        self.assertEqual(len(worker.checks), 20)
        self.assertEqual(summary["env_skipped"], 0)
        self.assertEqual(summary["written"], 20)

    def test_reason_filter_picks_the_affected_batch(self):
        """规则改了要定向复判：只挑"上次因为 X 被判"的站，别把整类都重测一遍。"""
        rows = [self.row(site_reason="non_public_address"),
                self.row(id="b" * 64, hostname="b.example", site_reason="http_404")]
        worker = FakeWorker([], resources=rows)
        with patch("linkmining.cli.health.check_site",
                   return_value=health.SiteCheck("alive", "ok")):
            summary = cli.check_sites(worker, limit=10, workers=1, force=True,
                                      dry_run=True, reason="non_public_address")
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["alive"], 1)

    def test_domain_filter_picks_one_site(self):
        """判定规则改了之后要复判受影响的单站，`--verdict` 这种批量筛会带上无关的站。"""
        rows = [self.row(hostname="a.example"), self.row(id="b" * 64, hostname="b.example")]
        worker = FakeWorker([], resources=rows)
        with patch("linkmining.cli.health.check_site",
                   return_value=health.SiteCheck("alive", "ok")):
            summary = cli.check_sites(worker, limit=10, workers=1, force=True,
                                      dry_run=True, domain="b.example")
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["alive"], 1)

    def test_scheduling_is_driven_by_the_verdict(self):
        """调度只看结论：`transient`（3 天）早该重看，`blocked`（14 天）还没到期。

        上一轮靠 `site_reason` 分档是因为 402 支付墙被塞在 `transient` 里，只能
        按原因把它捞出来给长间隔。结论修对之后它们各归各位，调度不需要再看原因。
        """
        ten_days = (datetime.now(UTC).replace(tzinfo=None) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")

        def queued(stored):
            worker = FakeWorker([], resources=[self.row(site_checked_at=ten_days, site_verdict=stored)])
            with patch("linkmining.cli.health.check_site",
                       return_value=health.SiteCheck("alive", "ok")):
                return cli.check_sites(worker, limit=10, workers=1, dry_run=True)["queued"]

        self.assertEqual(queued("transient"), 1)
        self.assertEqual(queued("blocked"), 0)
        self.assertEqual(queued("alive"), 0)


class EntryConditionsTest(unittest.TestCase):
    """入口条件识别：宁可 unknown，不要猜错。

    这些结论要拿去执行。判成 free 实际收费，等于白跑一次提交；判成 unknown
    至少让人去看一眼。所以只有明确短语才下结论。
    """

    def read(self, html):
        return conditions.read_conditions(html, "https://example.com/submit")

    def test_form_kind_tells_a_submission_form_from_a_subscribe_box(self):
        """`has_form` 只看有没有可填控件，页脚的订阅框也会算"有表单"。

        2026-12-01 清单里 442 条「值得试」有 352 条表单连网址字段都没有，其中一部分
        就是这个原因。判据只看结构，不看字段名归一（中文站和自定义字段归一不出来）。
        """
        submission = self.read(
            '<form><input name="title"><input name="url"><textarea name="d"></textarea></form>')
        subscribe = self.read('<form><input type="email" name="email"></form>')
        login = self.read('<form><input name="u"><input type="password" name="p"></form>')
        self.assertEqual(submission.evidence["form_kind"], "submission")
        self.assertEqual(subscribe.evidence["form_kind"], "subscribe")
        self.assertEqual(login.evidence["form_kind"], "login")
        # 三个都算"有表单"——这正是只看 has_form 会出错的证据。
        self.assertTrue(submission.has_form and subscribe.has_form and login.has_form)

    def test_single_unknown_input_is_not_called_a_submission_form(self):
        """一个来源不明的输入框，判 unknown 而不是 submission。

        猜成投稿表单的代价是让人白跑一趟；判 unknown 只是承认我们没看懂。
        """
        html = '<form><input name="q"></form>'
        self.assertEqual(
            conditions.read_conditions(html, "https://example.com/about").evidence["form_kind"],
            "unknown")

    def test_submit_path_upgrades_a_single_input_form(self):
        """`/submit` 这类路径 + 一个表单 = 投稿页。

        `mydentify.com/submit` 这种"贴个链接就行"的单字段表单，光看结构永远是 unknown，
        但地址本身已经说明它是什么。路径规则复用 entries.ENTRY_RULES，不另写一份。
        """
        html = '<form><input name="q"></form>'
        self.assertEqual(
            conditions.read_conditions(html, "https://example.com/submit").evidence["form_kind"],
            "submission")

    def test_account_step_wins_over_unreadable_form(self):
        """论坛的 `ucp.php?mode=register` 只有一个输入框，路径已经说明它是注册页。

        这类不能掉进「表单性质不明」——那是把已知的事说成不知道。
        """
        entry = plan.Entry(
            hostname="forums.example", entry_url="https://forums.example/ucp.php?mode=register",
            capability="forum", cost="unknown", registration="unknown", reciprocal="unknown",
            site_verdict="alive", fields=[], evidence={"has_form": True, "form_kind": "unknown"},
            is_primary=True)
        self.assertEqual(plan.classify(entry)[0], "account")

    def test_footer_subscribe_box_does_not_override_the_real_form(self):
        """页脚订阅框 + 正文投稿表单 = submission，取最强的那个。"""
        html = ('<form><input type="email" name="email"></form>'
                '<form><input name="title"><textarea></textarea></form>')
        self.assertEqual(self.read(html).evidence["form_kind"], "submission")

    def test_embedded_third_party_form_is_a_submission_form(self):
        """投稿表塞在 Typeform / Google Forms 里时，页面一个 `<form>` 都没有。

        实测 40 个判成 `none` 的提交页里 4 个是这样（`aitools.inc/submit` 是 Typeform、
        `promo.com/blog/write-for-us` 是 Google Forms）。判 `none` 会把真机会说成
        "没有投稿表单，只能邮件联系"。
        """
        html = ('<html><body><h1>Submit your tool</h1>'
                '<iframe src="https://form.typeform.com/to/abc123"></iframe></body></html>')
        c = self.read(html)
        self.assertEqual(c.evidence["form_kind"], "submission")
        self.assertTrue(c.has_form)
        self.assertIn("typeform.com/to/", c.evidence["embedded_form"])

    def test_a_link_to_a_form_counts_as_an_embedded_form(self):
        """`promo.com/blog/write-for-us` 的投稿表是一个 `docs.google.com/forms/d/e/…` 链接。

        没有 iframe、没有 `<form>`，只有一个 `<a href>`——不认这个就会把真投稿页判成
        "没有投稿表单"。
        """
        html = ('<html><body><p>Submit your article</p>'
                '<a href="https://docs.google.com/forms/d/e/1FAIpQLSf/viewform">Open form</a>'
                '</body></html>')
        c = self.read(html)
        self.assertEqual(c.evidence["form_kind"], "submission")
        self.assertIn("docs.google.com/forms/d/e/", c.evidence["embedded_form"])

    def test_competitor_comparison_links_are_not_forms(self):
        """`convertflow.com/write-for-us` 页脚有 "ConvertFlow vs Typeform"、"vs Jotform"。

        按域名匹配会把这一页判成投稿页；按表单地址形态匹配就不会。
        """
        html = ('<html><body><h1>Write for us</h1>'
                '<a href="/vs/typeform">ConvertFlow vs Typeform</a>'
                '<a href="/vs/jotform">ConvertFlow vs Jotform</a></body></html>')
        c = self.read(html)
        self.assertEqual(c.evidence["form_kind"], "none")
        self.assertFalse(c.has_form)
        self.assertNotIn("embedded_form", c.evidence)

    def test_tracking_iframe_is_not_a_form(self):
        """`googletagmanager.com` 的 noscript 图也是 iframe——那不是表单。

        抽查的 40 个页面里 7 个带这个 iframe，把它当表单会凭空造出一批"投稿页"。
        """
        html = ('<html><body><iframe src="https://www.googletagmanager.com/ns.html?id=GTM-X">'
                '</iframe></body></html>')
        c = self.read(html)
        self.assertEqual(c.evidence["form_kind"], "none")
        self.assertFalse(c.has_form)

    def test_embedded_form_on_a_non_submit_path_is_unclear(self):
        """页面上有个内嵌表单，但路径不像投稿页——只能说不知道，不能说是投稿表单。"""
        html = '<iframe src="https://tally.so/r/xyz"></iframe>'
        c = conditions.read_conditions(html, "https://example.com/about")
        self.assertEqual(c.evidence["form_kind"], "unknown")

    def test_login_entry_detected_from_a_nav_link(self):
        """没有投稿表单的页面还值不值得留，全看有没有登录入口。"""
        self.assertTrue(self.read('<a href="/auth/login">Log in</a>').evidence["login_entry"])
        self.assertTrue(self.read('<a href="/register/">Sign up</a>').evidence["login_entry"])
        # 地址看不出、锚文本说了的也算（`/wp-login.php` + "Enter"）。
        self.assertTrue(self.read('<a href="/wp-login.php">Enter</a>').evidence["login_entry"])

    def test_login_entry_ignores_lookalike_links(self):
        """`/join-our-newsletter`、`/signup-guide` 不是登录入口，别把页面留成"有戏"。"""
        html = ('<a href="/join-our-newsletter">Join our newsletter</a>'
                '<a href="/signup-guide">How to sign up</a>')
        self.assertFalse(self.read(html).evidence["login_entry"])

    def test_free_submission(self):
        html = """
        <html><body><h1>Submit your tool</h1>
        <p>Free submission, no charge.</p>
        <form><input name="title"><input name="url"><textarea name="description"></textarea></form>
        </body></html>"""
        c = self.read(html)
        self.assertEqual(c.cost, "free")
        self.assertEqual(c.fields, ["description", "title", "url"])
        self.assertTrue(conditions.is_actionable(c))

    def test_paid_submission_keeps_price_hint(self):
        html = """
        <html><body><h1>Submit your startup</h1>
        <p>Our listing fee is $49 per submission.</p>
        <form><input name="title"><input name="website"></form>
        </body></html>"""
        c = self.read(html)
        self.assertEqual(c.cost, "paid")
        self.assertEqual(c.price_hint, "$49")
        self.assertFalse(conditions.is_actionable(c))

    def test_footer_price_does_not_make_free_directory_paid(self):
        """页脚的 "$99/mo 升级" 和提交费用是两回事。有免费信号时免费优先。"""
        html = """
        <html><body><h1>Submit your product</h1>
        <p>Free listing for all tools.</p>
        <form><input name="name"><input name="link"></form>
        <footer>Premium plan starts at $99/mo.</footer>
        </body></html>"""
        c = self.read(html)
        self.assertEqual(c.cost, "free")

    def test_registration_required(self):
        html = """<html><body><h1>Add a listing</h1>
        <p>You must sign up to submit a listing.</p></body></html>"""
        self.assertEqual(self.read(html).registration, "required")

    def test_reciprocal_link_is_not_actionable(self):
        """要求互链违背外链建设的目的，直接排除。"""
        html = """<html><body><h1>Submit a resource</h1>
        <p>We require a reciprocal link on your site before approval.</p>
        <form><input name="url"></form></body></html>"""
        c = self.read(html)
        self.assertEqual(c.reciprocal, "required")
        self.assertFalse(conditions.is_actionable(c))

    def test_plain_page_stays_unknown(self):
        """没有提交语义的页面不能凭空猜出条件。"""
        html = "<html><body><h1>Contact</h1><p>Email us.</p></body></html>"
        c = self.read(html)
        self.assertEqual(c.cost, "unknown")
        self.assertEqual(c.registration, "unknown")
        self.assertEqual(c.reciprocal, "unknown")

    def test_bare_dollar_digit_is_not_a_price(self):
        """实测 40 条入口时踩到的坑：`$1`/`$0`/`$2` 是脚本变量和统计数字，不是提交费。

        早期版本用 `\\$\\s?\\d` 匹配，把 9 条免费目录判成了付费。
        """
        html = """
        <html><body><h1>Submit your tool</h1>
        <p>Page views $2, rank $1, revenue $0. Fill the form below.</p>
        <form><input name="url"></form>
        </body></html>"""
        self.assertEqual(self.read(html).cost, "unknown")

    def test_price_next_to_submission_wording_counts(self):
        html = """
        <html><body><h1>Submit your site</h1>
        <p>Our rate is $15 per submission.</p>
        <form><input name="url"></form></body></html>"""
        c = self.read(html)
        self.assertEqual(c.cost, "paid")
        self.assertEqual(c.price_hint, "$15")

    def test_listing_is_free_phrasing(self):
        """实测里最常见的三种免费表述，旧规则全部漏判。"""
        for sentence in ("Listing is free.",
                         "Submitting costs nothing.",
                         "Submit yours, it's free."):
            with self.subTest(sentence=sentence):
                html = f"""<html><body><h1>Submit</h1>
                <p>{sentence}</p><form><input name="url"></form></body></html>"""
                self.assertEqual(self.read(html).cost, "free")

    def test_free_and_paid_tiers_mark_paid_option(self):
        """目录站的常态：免费档和付费档都有。判 paid 会让人直接放弃。"""
        html = """
        <html><body><h1>Submit</h1>
        <p>What's the difference between free and paid submissions?</p>
        <form><input name="url"></form></body></html>"""
        c = self.read(html)
        self.assertEqual(c.cost, "free")
        self.assertTrue(c.evidence.get("paid_option"))
        self.assertTrue(conditions.is_actionable(c))

    def test_site_name_free_does_not_count(self):
        """站名里的 Free（"Free Fonts Download"）和免费提交无关。"""
        html = """
        <html><head><title>Befonts - Free Fonts Download</title></head><body>
        <h1>Submission &amp; Font Approval Policy</h1>
        <p>Read the policy before submitting a font.</p>
        <form><input name="name"><input name="url"></form></body></html>"""
        self.assertEqual(self.read(html).cost, "unknown")

    def test_product_free_plan_field_does_not_count(self):
        """表单里问"你的产品有没有免费套餐"，不是在说提交免费。"""
        html = """
        <html><body><h1>Submit your AI tool</h1>
        <form><input name="app_name"><input name="url">
        <select name="has_free_plan"><option>Yes</option></select>
        <input name="free_trial"><span>Starting Price (USD/month)</span></form>
        </body></html>"""
        self.assertEqual(self.read(html).cost, "unknown")

    def test_pricing_dropdown_freemium_is_not_submission_cost(self):
        """提交表单里的产品定价下拉框有 "Free / Freemium / Paid"，那是产品属性。

        第一版把 `freemium` 当免费档信号，insidr.ai 因此被误判成 free。
        """
        html = """
        <html><body><h1>Submit a tool</h1>
        <form><input name="url">
        <select name="pricing"><option>Free</option><option>Freemium</option>
        <option>Free trial</option><option>Paid</option></select></form>
        </body></html>"""
        self.assertEqual(self.read(html).cost, "unknown")

    def test_conversion_fee_is_not_submission_cost(self):
        """"We do not charge ... for currency conversion" 是汇率说明，不是提交免费。"""
        html = """
        <html><body><h1>Submit your tool</h1>
        <p>We will bear the currency conversion fee. We do not charge our customers
        any additional fees for conversion.</p>
        <form><input name="url"></form></body></html>"""
        self.assertEqual(self.read(html).cost, "unknown")

    def test_suspended_free_listing_is_not_free(self):
        """"suspended free listings" —— 免费档当前关着，判 free 会让人白跑。"""
        html = """
        <html><body><h1>Submit your startup</h1>
        <p>Getting featured is free but we have currently suspended free listings.</p>
        <form><input name="url"></form></body></html>"""
        c = self.read(html)
        self.assertEqual(c.cost, "unknown")
        self.assertTrue(c.evidence.get("suspended"))

    def test_tagline_completely_free_is_not_submission_cost(self):
        """wix 的 "It's completely free to start a blog" 是产品宣传，不是提交免费。

        泛化短语（no charge / 100% free / completely free）必须和提交语义相邻。
        """
        html = """
        <html><body><h1>Start a blog</h1>
        <p>Is it free to start a blog? It's completely free to start a blog with us.</p>
        </body></html>"""
        self.assertEqual(self.read(html).cost, "unknown")

    def test_license_option_free_is_not_submission_cost(self):
        """表单里的 License 选项 "100% Free" 是被提交资源的属性。"""
        html = """
        <html><body><h1>Submit a resource</h1>
        <form><input name="url"><span>License 100% Free</span>
        <select name="license"><option>Free</option></select></form></body></html>"""
        self.assertEqual(self.read(html).cost, "unknown")

    def test_weak_free_next_to_publish_counts(self):
        """"There is no cost to ... publish articles" —— 弱信号但紧挨提交语义，算免费。"""
        html = """
        <html><body><h1>Write for us</h1>
        <p>Is it free to publish? Yes. There is no cost to create an account or
        publish articles on our network.</p>
        <form><input name="title"><textarea name="body"></textarea></form></body></html>"""
        self.assertEqual(self.read(html).cost, "free")


class LinkVerifyTest(unittest.TestCase):
    """链接验证：同页多链、rel 多值、跟踪参数、www 与相对路径。

    一条链接在页面上可能出现多次（正文、页脚、作者卡），完全可能一条 dofollow、
    一条 nofollow。只看第一条会得出相反的结论。
    """

    BASE = "https://source.example/blog/post"

    def find(self, html, target="https://target.example/page"):
        return verify.find_links(html, self.BASE, target)

    def test_multiple_links_on_one_page(self):
        html = """
        <html><body>
        <a href="https://target.example/page">Body link</a>
        <a href="https://target.example/page" rel="nofollow">Footer link</a>
        <a href="https://other.example/page">Other</a>
        </body></html>"""
        matches = self.find(html)
        self.assertEqual(len(matches), 2)
        self.assertTrue(matches[0].dofollow)
        self.assertFalse(matches[1].dofollow)
        check = verify.LinkCheck("s", "t", found=True, matches=matches)
        self.assertEqual(check.verdict, "dofollow")
        self.assertEqual(check.dofollow_count, 1)

    def test_all_links_marked_is_nofollow(self):
        html = """<a href="https://target.example/page" rel="nofollow noopener">x</a>
        <a href="https://target.example/page" rel="sponsored">y</a>
        <a href="https://target.example/page" rel="ugc">z</a>"""
        check = verify.LinkCheck("s", "t", found=True, matches=self.find(html))
        self.assertEqual(check.verdict, "nofollow")
        self.assertEqual(check.dofollow_count, 0)
        # noopener 不影响权重，只记在 rel 里，不进 discounted。
        self.assertEqual(check.best.rel, ["nofollow", "noopener"])
        self.assertEqual(check.best.discounted, ["nofollow"])

    def test_rel_as_string_and_list(self):
        """rel 可能是空格分隔的字符串，也可能是 bs4 拆好的列表。"""
        html = """<a href="https://target.example/page" rel="nofollow">a</a>"""
        self.assertEqual(self.find(html)[0].rel, ["nofollow"])
        html = """<a href="https://target.example/page" rel="NoFollow UGC">a</a>"""
        self.assertEqual(self.find(html)[0].rel, ["nofollow", "ugc"])

    def test_tracking_params_do_not_break_matching(self):
        html = """<a href="https://target.example/page?utm_source=feed">a</a>"""
        self.assertEqual(len(self.find(html)), 1)

    def test_www_and_trailing_slash_are_same_target(self):
        html = """<a href="https://www.target.example/page/">a</a>"""
        self.assertEqual(len(self.find(html)), 1)

    def test_different_path_is_not_a_match(self):
        html = """<a href="https://target.example/other-page">a</a>"""
        self.assertEqual(self.find(html), [])

    def test_relative_href_resolved_against_source(self):
        html = """<a href="/page">a</a>"""
        matches = verify.find_links(html, "https://target.example/blog/post",
                                    "https://target.example/page")
        self.assertEqual(len(matches), 1)

    def test_bare_domain_target(self):
        html = """<a href="https://target.example/">a</a>"""
        self.assertEqual(len(self.find(html, target="target.example")), 1)

    def test_missing_link_verdict(self):
        check = verify.LinkCheck("s", "t", found=False)
        self.assertEqual(check.verdict, "missing")
        self.assertIsNone(check.destination)

    def test_unreachable_source_is_not_missing(self):
        """来源页抓不到时不能说链接没了——那是没看到，不是没有。"""
        check = verify.LinkCheck("s", "t", found=False, error="download_http_403")
        self.assertEqual(check.verdict, "unreachable")

    def test_destination_failure_keeps_link_verdict(self):
        """链接挂在页面上、目标站 403：链接存在这件事和落点可访问是两件事。"""
        matches = verify.find_links(
            '<a href="https://target.example/page">a</a>', self.BASE, "https://target.example/page")
        check = verify.LinkCheck("s", "t", found=True, matches=matches,
                                 target_error="download_http_403")
        self.assertEqual(check.verdict, "dofollow")
        self.assertEqual(check.destination, "download_http_403")


class LinkPairCsvTest(unittest.TestCase):
    """verify-link 的输入：认表头，也认没有表头的两列。"""

    def read(self, content):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                         encoding="utf-8", newline="") as handle:
            handle.write(content)
            path = handle.name
        try:
            return cli.read_link_pairs(path)
        finally:
            os.unlink(path)

    def test_with_header(self):
        pairs = self.read("source,target\nhttps://a.example/x,https://b.example/\n")
        self.assertEqual(pairs, [("https://a.example/x", "https://b.example/")])

    def test_without_header(self):
        pairs = self.read("https://a.example/x,https://b.example/\n")
        self.assertEqual(pairs, [("https://a.example/x", "https://b.example/")])

    def test_skips_blank_rows(self):
        pairs = self.read("source,target\n\n,\nhttps://a.example/x,https://b.example/\n")
        self.assertEqual(len(pairs), 1)


class AccountStepTest(unittest.TestCase):
    """注册/登录页不是投稿页。库里 54 条入口落在这类地址上。"""

    def test_account_steps(self):
        for url in (
            "https://x.example/signup",
            "https://x.example/sign-up/",
            "https://x.example/register/",
            "https://x.example/join",
            "https://x.example/login",
            "https://x.example/create-account",
            "https://forum.example/ucp.php?mode=register",
            "https://forum.example/member.php?action=register",
            "https://x.example/wp-login.php",
        ):
            with self.subTest(url=url):
                self.assertTrue(entries.is_account_step(url), url)

    def test_submission_pages_are_not_account_steps(self):
        for url in (
            "https://x.example/submit",
            "https://x.example/write-for-us/",
            "https://x.example/add-your-tool",
            # 只是名字里带 login/signup，不是账号步骤
            "https://x.example/login-help",
            "https://x.example/signup-guide",
            "https://x.example/blog/how-to-register-a-domain",
        ):
            with self.subTest(url=url):
                self.assertFalse(entries.is_account_step(url), url)

    def test_empty_url(self):
        self.assertFalse(entries.is_account_step(""))


class PlanTierTest(unittest.TestCase):
    """清单分层：每一层对应一个能说清的动作，不靠权重打分。"""

    def entry(self, **overrides):
        base = {
            "hostname": "x.example",
            "entry_url": "https://x.example/submit",
            "capability": "directory",
            "cost": "free",
            "registration": "unknown",
            "reciprocal": "unknown",
            "site_verdict": "alive",
            "fields": ["title", "url"],
            "evidence": {"has_form": True},
            "is_primary": True,
            "price_hint": None,
        }
        base.update(overrides)
        return plan.Entry(**base)

    def test_free_with_form_is_ready(self):
        self.assertEqual(plan.classify(self.entry())[0], "free")

    def test_unpriced_with_form_is_likely(self):
        self.assertEqual(plan.classify(self.entry(cost="unknown"))[0], "unpriced")

    def test_paid_is_excluded_even_with_form(self):
        """能填也做不了——付费是硬排除，优先级高于"有表单"。"""
        tier, reason = plan.classify(self.entry(cost="paid", price_hint="$99"))
        self.assertEqual(tier, "costly")
        self.assertIn("$99", reason)

    def test_reciprocal_is_excluded(self):
        self.assertEqual(plan.classify(self.entry(reciprocal="required"))[0], "costly")

    def test_account_step_comes_before_form_check(self):
        """注册页也有表单，但它不是投稿页。"""
        tier, reason = plan.classify(self.entry(entry_url="https://x.example/signup"))
        self.assertEqual(tier, "account")
        self.assertIn("注册", reason)

    def test_registration_required_is_account(self):
        self.assertEqual(plan.classify(self.entry(registration="required"))[0], "account")

    def test_registration_wins_over_a_page_without_a_form(self):
        """页面写明"登录才能提交"，但当前页没有表单——要报"先注册"，不是"没有表单"。

        `aitach.com/submit-a-tool` 就是这种：抓到的页面只有 "Login to submit"，
        投稿表单在登录后才给。按表单结构判会说成"只能邮件联系"，那是错的。
        """
        tier, reason = plan.classify(self.entry(
            registration="required", evidence={"has_form": False, "form_kind": "none"}))
        self.assertEqual(tier, "account")
        self.assertIn("注册", reason)

    def test_registration_wins_over_a_search_box(self):
        """`productlistdir.com/get-started` 只有一个搜索框，正文写着要先登录。"""
        tier, _reason = plan.classify(self.entry(
            registration="required", evidence={"has_form": True, "form_kind": "search"}))
        self.assertEqual(tier, "account")

    def test_registration_wins_over_a_subscribe_box(self):
        """`launchpadly.co/submit` 只露出订阅框，正文写着 "account is required"。"""
        tier, _reason = plan.classify(self.entry(
            registration="required", evidence={"has_form": True, "form_kind": "subscribe"}))
        self.assertEqual(tier, "account")

    def test_registration_wins_over_an_unreadable_form(self):
        """性质不明 + 要求注册，同样归"先注册"——注册这步是确定的。"""
        tier, _reason = plan.classify(self.entry(
            registration="required", evidence={"has_form": True, "form_kind": "unknown"}))
        self.assertEqual(tier, "account")

    def test_registration_reason_says_no_form_was_shown(self):
        """"先注册"之外还要说清为什么这一页看不到表单，否则用户会怀疑抓错了。"""
        _tier, reason = plan.classify(self.entry(
            registration="required", evidence={"has_form": False, "form_kind": "none"}))
        self.assertIn("没露出表单", reason)

    def test_without_registration_a_missing_form_is_still_noform(self):
        """注册要求不明时不能倒过来——没表单就是没表单。"""
        tier, _reason = plan.classify(self.entry(
            registration="unknown", evidence={"has_form": False, "form_kind": "none"}))
        self.assertEqual(tier, "noform")

    def test_missing_form_with_a_login_entry_is_kept_as_account(self):
        """没有投稿表单，但页面有登录入口——表单在登录之后，值得先去建账号。"""
        tier, reason = plan.classify(self.entry(
            evidence={"has_form": False, "form_kind": "none", "login_entry": True}))
        self.assertEqual(tier, "account")
        self.assertIn("登录入口", reason)

    def test_missing_form_without_a_login_entry_is_dropped(self):
        """连登录口都没有：要么只能发邮件，要么根本没入口，留在清单里没有下一步动作。"""
        tier, reason = plan.classify(self.entry(
            evidence={"has_form": False, "form_kind": "none", "login_entry": False}))
        self.assertEqual(tier, "noform")
        self.assertIn("没有登录入口", reason)

    def test_search_box_with_a_login_entry_is_kept(self):
        tier, _reason = plan.classify(self.entry(
            evidence={"has_form": True, "form_kind": "search", "login_entry": True}))
        self.assertEqual(tier, "account")

    def test_dropped_tiers_leave_the_plan(self):
        items = [(self.entry(), "free", "x"), (self.entry(), "noform", "y"),
                 (self.entry(), "excluded", "z")]
        kept, dropped = plan.executable(items)
        self.assertEqual([item[1] for item in kept], ["free"])
        self.assertEqual(dropped, {"noform": 1, "excluded": 1})

    def test_site_kind_that_cannot_take_submissions_is_excluded(self):
        """文档站和公司站不收博客，也不收产品信息。"""
        for kind in ("docs", "corporate"):
            tier, reason = plan.classify(self.entry(site_kind=kind))
            self.assertEqual(tier, "excluded", kind)
            self.assertIn(kind, reason)

    def test_unknown_site_kind_is_not_excluded(self):
        """不知道站点性质不等于不行——老数据 `site_kind` 是 None。"""
        self.assertEqual(plan.classify(self.entry(site_kind=None))[0], "free")
        self.assertEqual(plan.classify(self.entry(site_kind="directory"))[0], "free")

    def test_nurture_beats_registration(self):
        """Reddit 注册完照样发不出去，不能说成"投稿前要先建账号"。

        这类站有内容门槛，新账号发帖会被删或限流，得先攒账号信誉——
        和"注册一次就能提交"的小目录站不是一个工作量。
        """
        tier, reason = plan.classify(self.entry(
            hostname="reddit.com", entry_url="https://www.reddit.com/r/SaaS/submit",
            registration="required"))
        self.assertEqual(tier, "nurture")
        self.assertIn("karma", reason)

    def test_nurture_matches_subdomain(self):
        """`old.reddit.com` 还是 reddit，不能因为子域不同漏掉。"""
        self.assertEqual(plan.classify(self.entry(hostname="old.reddit.com"))[0], "nurture")

    def test_nurture_matches_entry_url_host(self):
        """资源宿主名和入口宿主名不一致时，两个都要看。"""
        entry = self.entry(hostname="example.com",
                           entry_url="https://quora.com/profile/edit")
        self.assertEqual(plan.classify(entry)[0], "nurture")

    def test_lookalike_domain_is_not_nurture(self):
        """`notreddit.com` 不是 reddit——后缀匹配必须有域名边界。"""
        self.assertEqual(plan.nurture_reason("notreddit.com"), "")
        self.assertEqual(plan.classify(self.entry(hostname="notreddit.com"))[0], "free")

    def test_paid_still_beats_nurture(self):
        """付费是硬排除，连养号都轮不上——先花钱就没必要谈养号。"""
        self.assertEqual(
            plan.classify(self.entry(hostname="reddit.com", cost="paid"))[0], "costly")

    def test_nurture_sits_after_account_in_order(self):
        """清单顺序：注册是一次性动作，养号要投入时间，排在后面。"""
        self.assertGreater(plan.TIERS["nurture"][1], plan.TIERS["account"][1])
        self.assertLess(plan.TIERS["nurture"][1], plan.TIERS["noform"][1])

    def test_no_form_is_manual_contact(self):
        tier, reason = plan.classify(self.entry(evidence={"has_form": False}, fields=[]))
        self.assertEqual(tier, "noform")
        self.assertIn("没有表单", reason)

    def test_subscribe_box_is_not_a_submission_form(self):
        """页脚的邮箱订阅框和投稿表单一样有 input，只看 has_form 会算成后者。

        这就是「值得试」那一层虚高的原因：442 条里 352 条表单连网址字段都没有。
        """
        tier, reason = plan.classify(self.entry(
            evidence={"has_form": True, "form_kind": "subscribe"}))
        self.assertEqual(tier, "noform")
        self.assertIn("订阅", reason)

    def test_login_form_is_account(self):
        self.assertEqual(plan.classify(self.entry(
            evidence={"has_form": True, "form_kind": "login"}))[0], "account")

    def test_no_form_at_all(self):
        self.assertEqual(plan.classify(self.entry(
            evidence={"has_form": False, "form_kind": "none"}))[0], "noform")

    def test_unreadable_form_is_its_own_tier(self):
        """有表单但结构判断不出来时，不能算"有投稿表单"。

        给一个说明我们没看懂的层，比给一个假结论好：后者让人白跑一趟。
        """
        tier, reason = plan.classify(self.entry(
            evidence={"has_form": True, "form_kind": "unknown"}))
        self.assertEqual(tier, "unclear")
        self.assertIn("看不出", reason)

    def test_confirmed_submission_form_without_price(self):
        tier, reason = plan.classify(self.entry(
            cost="unknown", evidence={"has_form": True, "form_kind": "submission"}))
        self.assertEqual(tier, "unpriced")
        self.assertIn("投稿表单", reason)

    def test_confirmed_submission_form_free(self):
        self.assertEqual(plan.classify(self.entry(
            cost="free", evidence={"has_form": True, "form_kind": "submission"}))[0], "free")

    def test_no_judgemental_tier_names(self):
        """层名必须是事实，不能是判断。

        「值得试」被去掉是因为它听起来像在评价站点，实际只说了"页面没写价格"，
        而且占了半个清单（442/928），分层因此失去意义。
        """
        names = [name for name, _order in plan.TIERS.values()]
        self.assertNotIn("值得试", names)
        self.assertNotIn("可直接做", names)

    def test_form_without_url_field_still_counts(self):
        """字段名归一不出来不等于没有表单——url 字段只影响排序，不影响分层。

        topai.tools/submit 的字段读不出来，但它确实是投稿表单。
        """
        self.assertEqual(plan.classify(self.entry(fields=["email"]))[0], "free")

    def test_has_form_falls_back_to_field_names(self):
        """has_form 是后补的，旧行没有这个键时退回看字段名。"""
        entry = self.entry(evidence={"form_fields": ["title", "url"]})
        self.assertTrue(entry.has_form)
        self.assertEqual(plan.classify(entry)[0], "free")

    def test_url_field_orders_within_tier(self):
        """同层里「表单要网址」的排前面。"""
        items = plan.build([
            self.entry(hostname="b.example", fields=["title"]),
            self.entry(hostname="a.example", fields=["title", "url"]),
        ])
        self.assertEqual([item[0].hostname for item in items], ["a.example", "b.example"])

    def test_dead_site_is_unreachable(self):
        tier, reason = plan.classify(self.entry(site_verdict="dead"))
        self.assertEqual(tier, "unreachable")
        self.assertIn("dead", reason)

    def test_order_puts_actionable_first(self):
        items = plan.build([
            self.entry(hostname="costly.example", cost="paid"),
            self.entry(hostname="ready.example"),
            self.entry(hostname="likely.example", cost="unknown"),
        ])
        self.assertEqual([item[0].hostname for item in items],
                         ["ready.example", "likely.example", "costly.example"])

    def test_summary_covers_every_tier(self):
        summary = plan.summarize(plan.build([self.entry()]))
        self.assertEqual(set(summary), set(plan.TIERS))
        self.assertEqual(summary["free"], 1)
        self.assertEqual(summary["costly"], 0)

    def test_submitted_entries_leave_the_plan(self):
        """清单是待办。已经提交过的留在里面，会一直被当成还没做。"""
        items = plan.build([
            self.entry(hostname="done.example", entry_id="r1:directory"),
            self.entry(hostname="todo.example", entry_id="r2:directory"),
        ], done={"r1:directory"})
        self.assertEqual([item[0].hostname for item in items], ["todo.example"])

    def test_entry_without_id_is_never_skipped(self):
        """入口 id 缺失时不能误判成"已提交"——那会把整行静默吞掉。"""
        items = plan.build([self.entry(entry_id="")], done={""})
        self.assertEqual(len(items), 1)

    def test_one_per_site_keeps_the_first_row(self):
        """同一个站的同一个入口提交一次就够了。

        实测 628 条入口只对应 408 个站点，220 条（35%）是重复的站——`publicapis.lol`
        14 条指向同一个地址、`news.ycombinator.com` 12 条。
        """
        items = plan.build([
            self.entry(hostname="dup.example", entry_url="https://dup.example/submit",
                       entry_id="r1:directory"),
            self.entry(hostname="dup.example", entry_url="https://dup.example/submit",
                       entry_id="r2:directory", capability="product"),
            self.entry(hostname="solo.example", entry_id="r3:directory"),
        ])
        kept = plan.one_per_site(items)
        self.assertEqual([item[0].hostname for item in kept], ["dup.example", "solo.example"])

    def test_one_per_site_ignores_www_prefix(self):
        """`www.` 和裸域名是同一个站，不能因为写法不同留下两行。"""
        items = plan.build([
            self.entry(hostname="www.same.example", entry_url="https://www.same.example/submit"),
            self.entry(hostname="same.example", entry_url="https://same.example/submit",
                       capability="product"),
        ])
        self.assertEqual(len(plan.one_per_site(items)), 1)

    def test_one_per_site_off_by_default_keeps_every_row(self):
        """默认不动：同一个站的多个入口各有各的用途，收不收是调用方的选择。"""
        items = plan.build([
            self.entry(hostname="dup.example", entry_id="r1:directory"),
            self.entry(hostname="dup.example", entry_id="r2:product", capability="product"),
        ])
        self.assertEqual(len(items), 2)
        self.assertEqual(len(plan.one_per_site(items)), 1)

    def outcomes(self, *rows):
        return plan.site_outcomes([{"hostname": host, "status": status} for host, status in rows])

    def test_approved_site_moves_ahead_within_the_same_tier(self):
        """同一个站收过，这个站的其它入口先做——不是"分高"，是这件事已被证明可行。

        两个站都是 free 层、条件一模一样，只有提交记录不同。没有记录时按 hostname
        排（a 在前），有记录时收过的那站在前。
        """
        rows = [self.entry(hostname="a.example", entry_url="https://a.example/submit"),
                self.entry(hostname="z.example", entry_url="https://z.example/submit")]
        self.assertEqual([item[0].hostname for item in plan.build(rows)], ["a.example", "z.example"])
        ordered = plan.build(rows, outcomes=self.outcomes(("z.example", "approved")))
        self.assertEqual([item[0].hostname for item in ordered], ["z.example", "a.example"])

    def test_refused_site_sinks_but_stays_in_the_list(self):
        """拒过只降序，不剔除：拒的可能是那个入口（比如分类不对），不是整个站。"""
        rows = [self.entry(hostname="a.example", entry_url="https://a.example/submit"),
                self.entry(hostname="z.example", entry_url="https://z.example/submit")]
        ordered = plan.build(rows, outcomes=self.outcomes(("a.example", "rejected")))
        self.assertEqual([item[0].hostname for item in ordered], ["z.example", "a.example"])
        self.assertEqual(len(ordered), 2)

    def test_removed_counts_as_refused(self):
        """收录后又被删，比"从没投过"更值得往后放——同一个站已经明确不要了。"""
        rows = [self.entry(hostname="a.example"), self.entry(hostname="z.example")]
        ordered = plan.build(rows, outcomes=self.outcomes(("a.example", "removed")))
        self.assertEqual(ordered[-1][0].hostname, "a.example")

    def test_no_reply_does_not_move_anything(self):
        """投了没回既不能证明收，也不能证明不收——排序不该动。"""
        rows = [self.entry(hostname="a.example"), self.entry(hostname="z.example")]
        for status in ("submitted", "no_reply"):
            with self.subTest(status=status):
                ordered = plan.build(rows, outcomes=self.outcomes(("z.example", status)))
                self.assertEqual([item[0].hostname for item in ordered], ["a.example", "z.example"])

    def test_approved_wins_over_removed_on_the_same_site(self):
        """同一个站既有收录又有删除：说明它收，只是某一条被删了。按收录算。"""
        rows = [self.entry(hostname="a.example"), self.entry(hostname="z.example")]
        ordered = plan.build(rows, outcomes=self.outcomes(("z.example", "approved"),
                                                          ("z.example", "removed")))
        self.assertEqual(ordered[0][0].hostname, "z.example")

    def test_outcomes_never_change_the_tier(self):
        """回灌只动同层内的顺序。收过的站如果没有投稿表单，仍然不进清单。"""
        rows = [self.entry(hostname="a.example", evidence={"has_form": False, "form_kind": "none"})]
        ordered = plan.build(rows, outcomes=self.outcomes(("a.example", "approved")))
        self.assertEqual(ordered[0][1], "noform")

    def test_outcome_note_writes_counts_not_judgements(self):
        """「站点记录」列只写状态和条数，不写"值不值得"。"""
        entry = self.entry(hostname="a.example")
        outcomes = self.outcomes(("a.example", "approved"), ("a.example", "approved"),
                                 ("a.example", "no_reply"))
        self.assertEqual(plan.outcome_note(entry, outcomes), "已收录 2 条，未回复 1 条")
        self.assertEqual(plan.outcome_note(entry, {}), "")


class SubmissionCsvTest(unittest.TestCase):
    """submit-record --input 的输入格式：认表头，也认固定列序。"""

    def read(self, content):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                         encoding="utf-8", newline="") as handle:
            handle.write(content)
            path = handle.name
        try:
            return cli.read_submission_rows(path)
        finally:
            os.unlink(path)

    def test_with_header(self):
        rows = self.read("entry_id,status,published_url,note\n"
                         "r1:article,approved,https://x.example/post,收录了\n")
        self.assertEqual(rows, [{"entry_id": "r1:article", "status": "approved",
                                 "published_url": "https://x.example/post", "note": "收录了"}])

    def test_without_header_uses_column_order(self):
        rows = self.read("r1:article,no_reply,,\n")
        self.assertEqual(rows[0]["entry_id"], "r1:article")
        self.assertEqual(rows[0]["status"], "no_reply")

    def test_skips_rows_without_entry_id(self):
        self.assertEqual(self.read("entry_id,status\n,submitted\nr1:article,submitted\n")[0]["entry_id"],
                         "r1:article")


class FakeWorker:
    """只回答 /entries 和 /submissions，用来验证 CLI 侧的校验与载荷。"""

    def __init__(self, entries, submissions=(), latest=(), resources=()):
        self.entries = entries
        self.submissions = list(submissions)
        self.latest = list(latest)
        self.resources = list(resources)
        self.posted = []
        self.checks = []
        self.entry_params = []

    def request(self, method, path, *, params=None, json=None, **kwargs):
        if method == "GET" and path == "/resources":
            return {"items": self.resources, "after": None}
        if method == "POST" and path == "/sites/checks":
            self.checks.extend(json["items"])
            return {"updated": len(json["items"])}
        if method == "GET" and path == "/entries":
            self.entry_params.append(params or {})
            return {"items": self.entries, "after": None}
        if method == "GET" and path == "/submissions":
            items = self.submissions
            status = (params or {}).get("status")
            if status:
                items = [item for item in items if item.get("status") == status]
            return {"items": items, "count": len(items)}
        if method == "GET" and path == "/link-checks/latest":
            return {"items": self.latest, "count": len(self.latest)}
        if method == "POST" and path == "/submissions":
            self.posted.extend(json["items"])
            return {"recorded": len(json["items"])}
        raise AssertionError(f"unexpected {method} {path}")


class AnalyzeInputTest(unittest.TestCase):
    """`analyze-entries --input` 只跑指定 id。

    `--retry-not-found` 会把全库 8000 多条 `not_found` 一起排进队列。只想补跑刚导入
    的一批时，靠 `--limit` 取前 N 条是在赌排序（接口按 id 排，新导入的 id 是哈希，
    没有任何顺序上的保证），不是在做选择。
    """

    def row(self, rid, hostname):
        return {"id": rid, "hostname": hostname, "website_url": f"https://{hostname}/",
                "category": "directory", "entry_status": "not_found",
                "entry_checked_at": None}

    class StatusWorker(FakeWorker):
        """/resources 按 entry_status 过滤。

        共享的 FakeWorker 不看查询参数，于是同一条资源会在 `pending` 和 `not_found`
        两个轮次里各排一次，把"队列里有几条"测成两倍——过滤器坏没坏都看不出来。
        """

        def request(self, method, path, *, params=None, json=None, **kwargs):
            if method == "GET" and path == "/resources":
                status = (params or {}).get("entry_status")
                items = [r for r in self.resources
                         if status is None or r.get("entry_status") == status]
                return {"items": items, "after": None}
            return super().request(method, path, params=params, json=json, **kwargs)

    def run_with(self, only_ids):
        worker = self.StatusWorker([], resources=[self.row("a", "a.example"),
                                                  self.row("b", "b.example")])
        # 抓取全部失败：这个用例只关心"谁进了队列"，不关心判定结果。
        with patch.object(cli, "fetch", side_effect=CollectionError("download_http_403")):
            return cli.analyze_entries(worker, limit=10, retry_not_found=True, workers=1,
                                       dry_run=True, only_ids=only_ids)

    def test_only_ids_limits_the_queue(self):
        summary = self.run_with({"a"})
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["blocked"], 1)

    def test_no_filter_queues_everything(self):
        self.assertEqual(self.run_with(None)["queued"], 2)

    def test_unknown_id_queues_nothing(self):
        # 传了库里不存在的 id 时不能退化成"全跑"——那会静默跑一整个库。
        self.assertEqual(self.run_with({"zzz"})["queued"], 0)

    def run_found(self, allow_downgrade):
        """一个已 found 的资源，重抓直接 403。"""
        row = self.row("a", "a.example")
        row["entry_status"] = "found"
        worker = self.StatusWorker([], resources=[row])
        # dry_run 只影响写不写库，保护逻辑（kept / blocked 怎么分）照走。
        with patch.object(cli, "fetch", side_effect=CollectionError("download_http_403")):
            return cli.analyze_entries(worker, limit=10, retry_found=True, workers=1,
                                       dry_run=True, only_ids={"a"},
                                       allow_downgrade=allow_downgrade)

    def test_retry_found_keeps_the_old_conclusion(self):
        """`--retry-found` 是补入口用的，不是改结论用的：重抓失败不能把 found 抹掉。"""
        summary = self.run_found(False)
        self.assertEqual(summary["kept"], 1)
        self.assertEqual(summary["blocked"], 0)

    def test_allow_downgrade_writes_the_new_conclusion(self):
        """规则收紧后要能真的撤掉旧结论，否则旧入口行永远留着。"""
        summary = self.run_found(True)
        self.assertEqual(summary.get("kept", 0), 0)
        self.assertEqual(summary["blocked"], 1)

    def test_allow_downgrade_requires_explicit_ids(self):
        """降级是破坏性的，不能对全库一把梭。"""
        worker = self.StatusWorker([], resources=[self.row("a", "a.example")])
        with self.assertRaises(ValueError):
            cli.analyze_entries(worker, limit=10, workers=1, allow_downgrade=True)


class CandidateEntryTest(unittest.TestCase):
    """`analyze-entries --from-submission`：验证外部清单给的候选地址。

    这批地址是人工填的，没验证过就不能进清单；但也不能因为"没验证过"就丢掉——
    验证一次只要一个请求。三种结果必须分开，否则以后分不清是谁的问题：
      地址没了（404）→ 清单过时了
      页面不是入口页   → 清单指错了地方
      抓不到（403/robots）→ 我们没看到，不能下结论
    """

    def row(self, url, category="directory"):
        return {"id": "a" * 64, "hostname": "x.example", "website_url": "https://x.example/",
                "submission_url": url, "category": category, "entry_status": "blocked",
                "entry_checked_at": None}

    def run_one(self, url, page=None, error=None, category="directory"):
        worker = FakeWorker([], resources=[self.row(url, category)])
        fetch = patch.object(cli, "fetch", side_effect=error) if error else \
            patch.object(cli, "fetch", return_value=page)
        with fetch:
            summary = cli.analyze_entries(worker, limit=10, workers=1, dry_run=True,
                                          only_ids={"a" * 64}, from_submission=True)
        return summary

    def page(self, html, url="https://x.example/submit"):
        return Download(body=html.encode("utf-8"), url=url, content_type="text/html")

    def test_capability_comes_from_the_sheet_category(self):
        self.assertEqual(cli.candidate_capability({"category": "guest_post"})[0], "article")
        self.assertEqual(cli.candidate_capability({"category": "product_launch"})[0], "product")

    def test_capability_falls_back_to_path(self):
        url = "https://x.example/write-for-us"
        self.assertEqual(cli.candidate_capability({"category": "unknown",
                                                   "submission_url": url})[0], "article")

    def test_capability_default_is_recorded_as_a_guess(self):
        capability, basis = cli.candidate_capability(
            {"category": "unknown", "submission_url": "https://x.example/"})
        self.assertEqual(capability, "directory")
        self.assertIn("默认", basis)

    def test_confirmed_candidate_becomes_found(self):
        summary = self.run_one("https://x.example/submit",
                               page=self.page('<form><textarea name="a"></textarea></form>'))
        self.assertEqual(summary["found"], 1)

    def test_confirmed_candidate_is_tagged_as_a_candidate(self):
        """入口行要能区分"首页找到的"和"外部清单给的"。

        Worker 读的是顶层 `method`；只写在 evidence 里会落成默认值 `homepage`，
        以后回看时会把清单地址当成自己抓到的。
        """
        captured = []

        class Recording(FakeWorker):
            def request(self, method, path, *, params=None, json=None, **kwargs):
                if method == "POST" and path == "/resources/analysis":
                    captured.extend(json["items"])
                    return {"updated": len(json["items"])}
                return super().request(method, path, params=params, json=json, **kwargs)

        worker = Recording([], resources=[self.row("https://x.example/submit")])
        with patch.object(cli, "fetch",
                          return_value=self.page('<form><textarea name="a"></textarea></form>')):
            cli.analyze_entries(worker, limit=10, workers=1,
                                only_ids={"a" * 64}, from_submission=True)
        self.assertEqual(captured[0]["entries"][0]["method"], "candidate")

    def test_rejected_candidate_creates_no_entry_row(self):
        """被拒的候选不能留下入口行。

        Worker 写库时不看 entry_status，`entries` 里有几条就建几条。第一次跑真实数据时
        忘了清空，97 个"没通过验证"的地址照样成了入口——清单里混进一批假入口。
        """
        captured = []

        class Recording(FakeWorker):
            def request(self, method, path, *, params=None, json=None, **kwargs):
                if method == "POST" and path == "/resources/analysis":
                    captured.extend(json["items"])
                    return {"updated": len(json["items"])}
                return super().request(method, path, params=params, json=json, **kwargs)

        worker = Recording([], resources=[self.row("https://x.example/submit")])
        with patch.object(cli, "fetch",
                          return_value=self.page("<html><body><h1>Hello</h1></body></html>")):
            summary = cli.analyze_entries(worker, limit=10, workers=1,
                                          only_ids={"a" * 64}, from_submission=True)
        self.assertEqual(summary["not_found"], 1)
        self.assertEqual(captured[0]["entries"], [])

    def test_dead_candidate_is_not_found_not_blocked(self):
        """地址 404 是"清单过时了"，不是"我们没看到"。"""
        summary = self.run_one("https://x.example/submit",
                               error=CollectionError("download_http_404"))
        self.assertEqual(summary["not_found"], 1)
        self.assertEqual(summary["blocked"], 0)

    def test_non_entry_page_is_not_found(self):
        summary = self.run_one("https://x.example/submit",
                               page=self.page("<html><body><h1>Hello</h1></body></html>"))
        self.assertEqual(summary["not_found"], 1)

    def test_blocked_candidate_stays_blocked(self):
        summary = self.run_one("https://x.example/submit",
                               error=CollectionError("robots_disallowed"))
        self.assertEqual(summary["disallowed"], 1)


class SubmissionRecordTest(unittest.TestCase):
    """记录提交：entry_id 必须真实存在，resource_id / entry_url 由库里的入口补齐。"""

    def entry(self, entry_id="r1:article", url="https://x.example/write-for-us"):
        return {"id": entry_id, "resource_id": entry_id.split(":")[0], "entry_url": url,
                "capability": entry_id.split(":")[1]}

    def test_fills_resource_and_url_from_the_entry(self):
        worker = FakeWorker([self.entry()])
        summary = cli.submit_record(worker, [{"entry_id": "r1:article", "status": "submitted"}])
        self.assertEqual(summary["recorded"], 1)
        self.assertEqual(worker.posted, [{
            "entry_id": "r1:article", "resource_id": "r1", "entry_url": "https://x.example/write-for-us",
            "status": "submitted", "published_url": None, "note": None, "submitted_at": None,
        }])

    def test_unknown_entry_id_fails_before_writing(self):
        """拼错的 id 落库后，按记录取链接、算复检间隔全都是错的，而且错得很安静。"""
        worker = FakeWorker([self.entry()])
        with self.assertRaises(ValueError):
            cli.submit_record(worker, [{"entry_id": "r9:article", "status": "submitted"}])
        self.assertEqual(worker.posted, [])

    def test_one_bad_id_rejects_the_whole_batch(self):
        worker = FakeWorker([self.entry()])
        with self.assertRaises(ValueError):
            cli.submit_record(worker, [
                {"entry_id": "r1:article", "status": "submitted"},
                {"entry_id": "nope:article", "status": "submitted"},
            ])
        self.assertEqual(worker.posted, [])

    def test_rejects_unknown_status(self):
        worker = FakeWorker([self.entry()])
        with self.assertRaises(ValueError):
            cli.submit_record(worker, [{"entry_id": "r1:article", "status": "done"}])

    def test_dry_run_does_not_write(self):
        worker = FakeWorker([self.entry()])
        summary = cli.submit_record(worker, [{"entry_id": "r1:article", "status": "submitted"}],
                                    dry_run=True)
        self.assertEqual(summary["recorded"], 0)
        self.assertEqual(worker.posted, [])

    def test_batches_by_fifty(self):
        entries = [self.entry(entry_id=f"r{index}:article") for index in range(120)]
        worker = FakeWorker(entries)
        cli.submit_record(worker, [{"entry_id": item["id"], "status": "submitted"} for item in entries])
        self.assertEqual(len(worker.posted), 120)


class PlanExportTest(unittest.TestCase):
    """导出清单：已提交的不出现，入口 ID 在表里——否则填完表没法记提交。"""

    def row(self, entry_id, hostname, url):
        return {"id": entry_id, "hostname": hostname, "entry_url": url, "capability": "directory",
                "cost": "free", "price_hint": None, "registration": "unknown",
                "reciprocal": "unknown", "site_verdict": "alive", "fields_json": '["title", "url"]',
                "condition_evidence": '{"has_form": true}', "is_primary": 1}

    def test_submitted_rows_are_skipped_and_id_is_exported(self):
        worker = FakeWorker(
            [self.row("r1:directory", "done.example", "https://done.example/submit"),
             self.row("r2:directory", "todo.example", "https://todo.example/submit")],
            submissions=[{"entry_id": "r1:directory"}],
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "plan.xlsx"
            summary = cli.export_plan(worker, output)
            sheet = load_workbook(output).active
            rows = list(sheet.iter_rows(values_only=True))
        self.assertEqual(summary["entries"], 1)
        self.assertEqual(summary["already_submitted"], 1)
        self.assertEqual(rows[0][-1], "入口 ID")
        self.assertEqual([row[1] for row in rows[1:]], ["todo.example"])
        self.assertEqual(rows[1][-1], "r2:directory")

    def test_outcomes_reorder_within_a_tier_and_are_reported(self):
        """同一个站收过，它的**其它**入口往前排；层不变，理由写进「站点记录」列。

        已提交的那条本身不进清单（清单是待办），所以回灌只对同站的其它入口起作用——
        这也是它唯一能起作用的地方。
        """
        worker = FakeWorker(
            [self.row("a1:directory", "a.example", "https://a.example/submit"),
             self.row("z1:directory", "z.example", "https://z.example/submit"),
             self.row("z2:product", "z.example", "https://z.example/submit-tool")],
            submissions=[{"entry_id": "z1:directory", "hostname": "z.example", "status": "approved"}],
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "plan.xlsx"
            summary = cli.export_plan(worker, output)
            book = load_workbook(output)
            rows = list(book["可执行清单"].iter_rows(values_only=True))
            totals = dict(book["汇总"].iter_rows(min_row=2, values_only=True))
        self.assertEqual([row[1] for row in rows[1:]], ["z.example", "a.example"])
        self.assertEqual(rows[1][-2], "已收录 1 条")
        self.assertEqual(summary["sites_with_records"], 1)
        self.assertEqual(summary["proven_sites"], 1)
        self.assertEqual(totals["有提交记录的站"], 1)

    def test_a_removed_link_demotes_the_site_even_though_the_record_says_approved(self):
        """收录后又被删：提交记录还停在 approved，只有链接复检看得见。

        这条不能只靠提交状态判断——`approved` 是当时的结论，链接没了是后来发生的事。
        """
        worker = FakeWorker(
            [self.row("a1:directory", "a.example", "https://a.example/submit"),
             self.row("z1:directory", "z.example", "https://z.example/submit"),
             self.row("z2:product", "z.example", "https://z.example/submit-tool")],
            submissions=[{"entry_id": "z1:directory", "hostname": "z.example", "status": "approved",
                          "published_url": "https://z.example/blog/links"}],
            latest=[{"source_url": "https://z.example/blog/links",
                     "target_url": "https://oursite.example/", "verdict": "missing"}],
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "plan.xlsx"
            cli.export_plan(worker, output)
            book = load_workbook(output)
            rows = list(book["可执行清单"].iter_rows(values_only=True))
            totals = dict(book["汇总"].iter_rows(min_row=2, values_only=True))
        # 原来按 hostname 是 a 在前；链接没了之后 z 沉到后面，而不是"收录过"往前。
        self.assertEqual([row[1] for row in rows[1:]], ["a.example", "z.example"])
        self.assertEqual(rows[2][-2], "已收录 1 条，链接已失效 1 条")
        self.assertEqual(totals["其中拒过或删过（同站入口排后）"], 1)
        self.assertEqual(totals["其中收录过（同站入口排前）"], 0)

    def test_a_live_link_keeps_the_site_ahead(self):
        """链接还在（dofollow/nofollow 都算在）：这个站确实收录，排前。"""
        worker = FakeWorker(
            [self.row("a1:directory", "a.example", "https://a.example/submit"),
             self.row("z1:directory", "z.example", "https://z.example/submit"),
             self.row("z2:product", "z.example", "https://z.example/submit-tool")],
            submissions=[{"entry_id": "z1:directory", "hostname": "z.example", "status": "approved",
                          "published_url": "https://z.example/blog/links"}],
            latest=[{"source_url": "https://z.example/blog/links",
                     "target_url": "https://oursite.example/", "verdict": "dofollow"}],
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "plan.xlsx"
            cli.export_plan(worker, output)
            rows = list(load_workbook(output)["可执行清单"].iter_rows(values_only=True))
        self.assertEqual([row[1] for row in rows[1:]], ["z.example", "a.example"])
        self.assertEqual(rows[1][-2], "已收录 1 条")

    def test_no_records_is_reported_as_zero_not_as_success(self):
        """一条提交记录都没有时，汇总里要如实写 0——不是"没有站收过"这种结论。"""
        worker = FakeWorker([self.row("a1:directory", "a.example", "https://a.example/submit")])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "plan.xlsx"
            summary = cli.export_plan(worker, output)
        self.assertEqual(summary["sites_with_records"], 0)
        self.assertEqual(summary["proven_sites"], 0)
        self.assertEqual(summary["refused_sites"], 0)


class SubmissionDueTest(unittest.TestCase):
    """按记录复检：只验「已收录 + 有收录页地址 + 到了复检日子」的那些。"""

    def test_missing_or_broken_timestamp_is_stale(self):
        self.assertTrue(cli.is_stale(None, 14))
        self.assertTrue(cli.is_stale("", 14))
        self.assertTrue(cli.is_stale("not a date", 14))

    def test_recent_check_is_not_due(self):
        now = datetime(2026, 11, 30, 12, 0, 0)
        self.assertFalse(cli.is_stale("2026-11-29 12:00:00", 14, now=now))

    def test_old_check_is_due(self):
        now = datetime(2026, 11, 30, 12, 0, 0)
        self.assertTrue(cli.is_stale("2026-11-01 12:00:00", 14, now=now))

    def test_boundary_counts_as_due(self):
        now = datetime(2026, 11, 30, 12, 0, 0)
        self.assertTrue(cli.is_stale("2026-11-16 12:00:00", 14, now=now))

    def test_only_approved_with_published_url(self):
        worker = FakeWorker([], submissions=[
            {"entry_id": "r1:article", "status": "approved", "published_url": "https://a.example/post"},
            {"entry_id": "r2:article", "status": "approved", "published_url": None},
            {"entry_id": "r3:article", "status": "submitted", "published_url": None},
        ])
        pairs, no_url, approved = cli.submitted_pairs(worker, "https://oursite.example")
        self.assertEqual(pairs, [("https://a.example/post", "https://oursite.example")])
        self.assertEqual(no_url, ["r2:article"])
        self.assertEqual(approved, 2)

    def test_fresh_pairs_are_skipped(self):
        worker = FakeWorker([], submissions=[
            {"entry_id": "r1:article", "status": "approved", "published_url": "https://a.example/post"},
            {"entry_id": "r2:article", "status": "approved", "published_url": "https://b.example/post"},
        ], latest=[
            {"source_url": "https://a.example/post", "target_url": "https://oursite.example",
             "checked_at": datetime.now(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")},
        ])
        with patch("linkmining.cli.verify_links",
                   return_value={"checked": 1, "dofollow": 1, "nofollow": 0, "missing": 0,
                                 "unreachable": 0, "written": 1}) as mocked:
            summary = cli.verify_submitted(worker, "https://oursite.example", due_days=14)
        self.assertEqual(mocked.call_args[0][1], [("https://b.example/post", "https://oursite.example")])
        self.assertEqual(summary["pairs"], 2)
        self.assertEqual(summary["due"], 1)
        self.assertEqual(summary["skipped_fresh"], 1)

    def test_nothing_due_does_not_call_the_verifier(self):
        worker = FakeWorker([], submissions=[], latest=[])
        with patch("linkmining.cli.verify_links") as mocked:
            summary = cli.verify_submitted(worker, "https://oursite.example")
        mocked.assert_not_called()
        self.assertEqual(summary["checked"], 0)


class EvaluationTest(unittest.TestCase):
    """评估集：样本要稳定，指标要算对。

    库里 82.9% 是 alive，均匀抽样抽到的几乎全是 alive，parked/transient 这些
    少数类根本进不了样本——而它们恰恰最容易判错。所以必须分层。
    """

    def rows(self):
        out = []
        for verdict, count in (("alive", 20), ("parked", 5), ("dead", 5)):
            out.extend({"id": f"{verdict}{index:03d}", "site_verdict": verdict,
                        "hostname": f"{verdict}{index}.example"} for index in range(count))
        return out

    def test_sample_is_stratified(self):
        picked = evaluation.stratified_sample(self.rows(), per_verdict=3)
        counts = {}
        for row in picked:
            counts[row["site_verdict"]] = counts.get(row["site_verdict"], 0) + 1
        self.assertEqual(counts, {"alive": 3, "parked": 3, "dead": 3})

    def test_sample_ignores_input_order(self):
        """同一个 seed 抽到同一批，和遍历顺序无关——否则换台机器结果就变。"""
        rows = self.rows()
        first = [row["id"] for row in evaluation.stratified_sample(rows, 4)]
        second = [row["id"] for row in evaluation.stratified_sample(list(reversed(rows)), 4)]
        self.assertEqual(sorted(first), sorted(second))

    def test_different_seed_picks_different_rows(self):
        rows = self.rows()
        first = {row["id"] for row in evaluation.stratified_sample(rows, 3, seed="a")}
        second = {row["id"] for row in evaluation.stratified_sample(rows, 3, seed="b")}
        self.assertNotEqual(first, second)

    def test_short_class_returns_what_exists(self):
        picked = evaluation.stratified_sample(self.rows(), per_verdict=50)
        self.assertEqual(len(picked), 30)

    def test_metrics_on_a_hand_built_set(self):
        pairs = [("alive", "alive"), ("alive", "alive"), ("alive", "parked"),
                 ("parked", "parked"), ("dead", "alive")]
        report = evaluation.metrics(pairs)
        self.assertEqual(report["total"], 5)
        self.assertEqual(report["correct"], 3)
        self.assertEqual(report["accuracy"], 0.6)
        self.assertEqual(report["per_class"]["alive"]["precision"], 0.667)
        # 人工标注里有 3 条 alive（第 1、2、5 条），其中 2 条被判对
        self.assertEqual(report["per_class"]["alive"]["recall"], 0.667)
        self.assertEqual(report["confusion"]["parked"]["alive"], 1)

    def test_unlabeled_rows_are_skipped_not_counted(self):
        """评估集填了一半就开始算，最容易把数字算得比实际好看。"""
        report = evaluation.metrics([("alive", "alive"), ("alive", ""), ("dead", "?")])
        self.assertEqual(report["total"], 1)
        self.assertEqual(report["unlabeled"], 2)
        self.assertEqual(report["accuracy"], 1.0)

    def test_metrics_accepts_rows_with_hostname(self):
        """`read_site_labels` 返回四元组（多带宿主名和 id 给 `misjudged` 用）。

        `metrics` 只认二元组时，`evaluate-sites` 一跑就 `too many values to unpack`
        ——这个命令此前从没被端到端跑过，2026-11-30 第一次跑评估集才发现。
        """
        pairs = [("alive", "alive", "ok.example", "a" * 64),
                 ("dead", "alive", "wrong.example", "b" * 64)]
        report = evaluation.metrics(pairs)
        self.assertEqual(report["total"], 2)
        self.assertEqual(report["correct"], 1)
        self.assertEqual([item["hostname"] for item in evaluation.misjudged(pairs)],
                         ["wrong.example"])

    def test_missing_class_has_no_precision_instead_of_zero(self):
        """没判过某一类时 precision 是"无定义"，不是 0——报 0 会让人以为全判错了。"""
        report = evaluation.metrics([("alive", "alive")])
        self.assertIsNone(report["per_class"]["parked"]["precision"])
        self.assertEqual(report["per_class"]["parked"]["support"], 0)

    def test_misjudged_lists_only_errors(self):
        pairs = [("alive", "alive", "ok.example"), ("dead", "alive", "wrong.example")]
        errors = evaluation.misjudged(pairs)
        self.assertEqual([item["hostname"] for item in errors], ["wrong.example"])


class ConditionDueTest(unittest.TestCase):
    """条件复检：按"上次判定多久以前"挑，不是全量重抓。

    条件会变（免费转收费、免费档暂停），但没变过的重判是白花请求。
    """

    def cutoff(self, due_days):
        # 用 UTC 日期：`conditioned_at` 是 UTC 写的，代码也必须按 UTC 算截止日。
        # 这里原来用 `date.today()`（本地），在 UTC 之后的时区会差一天——
        # 测试只在本地日期恰好等于 UTC 日期时才过。
        return (date.fromisoformat(health.utc_today()) - timedelta(days=due_days)).isoformat()

    def test_due_days_passes_a_cutoff_date(self):
        worker = FakeWorker([])
        summary = cli.check_conditions(worker, limit=10, workers=1, due_days=90, dry_run=True)
        self.assertEqual(worker.entry_params[0], {"conditioned_before": self.cutoff(90)})
        self.assertEqual(summary["cutoff"], self.cutoff(90))
        self.assertEqual(summary["due_days"], 90)

    def test_without_due_days_only_unconditioned(self):
        worker = FakeWorker([])
        cli.check_conditions(worker, limit=10, workers=1, dry_run=True)
        self.assertEqual(worker.entry_params[0], {"conditioned": "false"})

    def test_retry_cost_still_wins_when_alone(self):
        worker = FakeWorker([])
        cli.check_conditions(worker, limit=10, workers=1, retry_cost="unknown", dry_run=True)
        self.assertEqual(worker.entry_params[0], {"cost": "unknown"})

    def test_two_selectors_conflict(self):
        """两个选择器同时给，谁都说不清该按哪个挑，直接报错。"""
        with self.assertRaises(ValueError):
            cli.check_conditions(FakeWorker([]), retry_cost="unknown", due_days=90)

    def test_zero_days_means_due_today_not_unset(self):
        """`--due-days 0` 是"今天到期的全算"，不是"没传"。

        按真值判断会静默退化成"挑未判定的入口"——实测库里 4 条未判定入口
        被它当成到期捞出来，而 628 条判过的全被跳过。
        """
        worker = FakeWorker([])
        summary = cli.check_conditions(worker, limit=10, workers=1, due_days=0, dry_run=True)
        self.assertEqual(worker.entry_params[0], {"conditioned_before": self.cutoff(0)})
        self.assertEqual(summary["cutoff"], self.cutoff(0))

    def test_negative_days_rejected(self):
        """负天数等于"未来到期"，会把全部入口当成到期重抓一遍。"""
        with self.assertRaises(ValueError):
            cli.check_conditions(FakeWorker([]), due_days=-1)


if __name__ == "__main__":
    unittest.main()
