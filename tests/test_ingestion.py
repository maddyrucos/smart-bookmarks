import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from smart_bookmarks.db import Store
from smart_bookmarks.fetch import FetchError, Page, extract_text, fetch_page, normalize_url, resolve_public, PinnedConnection
from smart_bookmarks.importer import BookmarkParser


class FetchTests(unittest.TestCase):
    def test_url_normalization(self):
        self.assertEqual(normalize_url("HTTPS://ExAmPle.com:443/a#x"),"https://example.com/a")
        self.assertEqual(normalize_url("https://example.com/тест"),"https://example.com/%D1%82%D0%B5%D1%81%D1%82")
        for url in ("file:///etc/passwd","http://127.0.0.1/","http://[::1]/","http://169.254.169.254/","http://10.1.1.1/","http://example.com:8080/","http://user:pass@example.com/","http://foo.local/","http://localhost/","http://0.0.0.0/","http://[::ffff:8.8.8.8]/","http://example.com\\@127.0.0.1/","https://example.com/\n"):
            with self.subTest(url=url), self.assertRaises(FetchError):
                normalize_url(url)

    def test_dns_rejects_mixed_private_and_public(self):
        results=[(socket.AF_INET,socket.SOCK_STREAM,6,"",("8.8.8.8",443)),(socket.AF_INET,socket.SOCK_STREAM,6,"",("127.0.0.1",443))]
        with patch("smart_bookmarks.fetch.socket.getaddrinfo",return_value=results):
            with self.assertRaises(FetchError):
                resolve_public("example.com",443)

    def test_ipv6_site_local_literal_and_dns_rejected(self):
        for url in ("http://[fec0::1]/", "https://[feff:abcd::1]/"):
            with self.subTest(url=url), self.assertRaises(FetchError):
                normalize_url(url)
        answers=[(socket.AF_INET6,socket.SOCK_STREAM,6,"",("fec0::1",443,0,0)),
                 (socket.AF_INET,socket.SOCK_STREAM,6,"",("8.8.8.8",443))]
        with patch("smart_bookmarks.fetch.socket.getaddrinfo",return_value=answers):
            with self.assertRaises(FetchError):
                resolve_public("example.com",443)

    def test_hard_fetch_deadline_kills_stalled_reader(self):
        import subprocess
        import sys
        import time
        from smart_bookmarks.fetch import fetch_page_bounded
        real_run = subprocess.run
        def stalled_reader(args, **kwargs):
            self.assertEqual(kwargs["input"], "https://example.com/")
            self.assertNotIn("BOOKMARKS_TOKENS_JSON", kwargs["env"])
            kwargs["timeout"] = .1
            return real_run([sys.executable,"-c","import time; time.sleep(20)"], **kwargs)
        start = time.monotonic()
        with patch.dict("os.environ",{"BOOKMARKS_TOKENS_JSON":"secret"}), patch("smart_bookmarks.fetch.subprocess.run",side_effect=stalled_reader):
            with self.assertRaisesRegex(FetchError,"timed out"):
                fetch_page_bounded("https://example.com/")
        self.assertLess(time.monotonic()-start,5)

    def test_fetch_subprocess_output(self):
        import subprocess
        from smart_bookmarks.fetch import fetch_page_bounded
        result=subprocess.CompletedProcess([],0,'{"url":"https://example.com/","title":"Title","text":"Body"}',"")
        with patch("smart_bookmarks.fetch.subprocess.run",return_value=result):
            self.assertEqual(fetch_page_bounded("https://example.com/"),Page("https://example.com/","Title","Body"))

    def test_dns_pin_connects_to_numeric_ip_without_second_resolution(self):
        with patch("smart_bookmarks.fetch.socket.socket") as sock, patch("smart_bookmarks.fetch.socket.getaddrinfo",side_effect=AssertionError("unexpected second resolution")):
            connection=PinnedConnection("example.com",80,"8.8.8.8",False,1)
            connection.connect()
            sock.return_value.connect.assert_called_once_with(("8.8.8.8",80))

    def test_redirect_to_private_is_rejected(self):
        with patch("smart_bookmarks.fetch.resolve_public",return_value=["8.8.8.8"]), patch("smart_bookmarks.fetch.PinnedConnection") as pin:
            resp=pin.return_value.getresponse.return_value
            resp.status=302
            resp.getheader.return_value="http://169.254.169.254/"
            with self.assertRaises(FetchError):
                fetch_page("https://example.com")
            self.assertEqual(pin.call_count,1)

    def test_fetch_success_via_real_http_response_parser(self):
        import io
        import http.client
        payload=b"<title>Example</title><article>Useful text from a public site.</article>"
        wire=b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: "+str(len(payload)).encode()+b"\r\n\r\n"+payload
        class SocketFixture:
            def makefile(self, mode): return io.BytesIO(wire)
        response=http.client.HTTPResponse(SocketFixture())
        response.begin()
        with patch("smart_bookmarks.fetch.resolve_public",return_value=["8.8.8.8"]), patch("smart_bookmarks.fetch.PinnedConnection") as pin:
            pin.return_value.getresponse.return_value=response
            page=fetch_page("https://example.com/")
        self.assertEqual(page,Page("https://example.com/","Example","Useful text from a public site."))

    def test_redirect_dns_resolution_rechecked(self):
        with patch("smart_bookmarks.fetch.resolve_public",side_effect=[["8.8.8.8"],FetchError("Destination is not a public IP address")]) as resolve, patch("smart_bookmarks.fetch.PinnedConnection") as pin:
            resp=pin.return_value.getresponse.return_value
            resp.status=302
            resp.getheader.return_value="https://another-example.com/"
            with self.assertRaises(FetchError):
                fetch_page("https://example.com")
            self.assertEqual(resolve.call_count,2)
            self.assertEqual(pin.call_count,1)

    def test_html_excludes_script_style_and_extracts_title(self):
        page=extract_text("<html><title>Test</title><body><nav>Navigation</nav><script>evil</script><style>css</style><p>Useful <b>text</b></p></body></html>","text/html","https://example.com/")
        self.assertEqual(page.title,"Test")
        self.assertEqual(page.text,"Useful text")

    def test_import_deduplicates_and_drops_non_web(self):
        parser=BookmarkParser()
        parser.feed('<a href="https://example.com/x#1">One</a><a href="https://example.com/x#2">Dup</a><a href="file:///tmp/x">Invalid</a>')
        items,invalid=parser.result()
        self.assertEqual(items,[("https://example.com/x","One")])
        self.assertEqual(invalid,1)


class QueueTests(unittest.TestCase):
    def test_claim_and_expiry_fences_stale_worker(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/"db")
            row,_=store.add("a","https://example.com/","")
            first=store.claim()
            self.assertIsNone(store.claim())
            with store.connect() as c:
                c.execute("UPDATE bookmarks SET lease_until=0 WHERE id=?",(row["id"],))
            second=store.claim()
            page=Page("https://example.com/","title","Useful data")
            self.assertFalse(store.finish(first,page,["stale"],"ai"))
            self.assertTrue(store.finish(second,page,["fresh"],"ai"))
            self.assertEqual(store.get("a",row["id"])["tags"],[{"name":"fresh","source":"ai"}])

    def test_delete_while_ingestion_in_progress(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/"db")
            row,_=store.add("a","https://example.com/","")
            job=store.claim()
            store.delete("a",row["id"])
            self.assertFalse(store.finish(job,Page("https://example.com/","","data"),[],"ai"))
            self.assertIsNone(store.get("a",row["id"]))

class WorkerTests(unittest.TestCase):
    def test_worker_handles_only_configured_accounts(self):
        from smart_bookmarks.config import Settings
        from smart_bookmarks.worker import run
        from smart_bookmarks.knowledge import process_job
        with tempfile.TemporaryDirectory() as d:
            settings=Settings(Path(d)/"db",{"a":"x"*32})
            store=Store(settings.database)
            old,_=store.add("disabled","https://example.com/old","")
            active,_=store.add("a","https://example.com/active","")
            with patch("smart_bookmarks.worker.process_job",side_effect=lambda s,j,m: process_job(s,j,m,lambda url:Page(url,"Title","Useful content"))):
                self.assertEqual(run(settings,once=True),1)
            self.assertEqual(store.get("disabled",old["id"])["status"],"pending")
            self.assertEqual(store.get("a",active["id"])["status"],"ready")


if __name__ == "__main__":
    unittest.main()
