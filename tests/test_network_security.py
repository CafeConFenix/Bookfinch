"""Security regression tests for network destination and size guards."""
import io
import unittest
from unittest import mock
import urllib.request

from bookfinch import net


class NetworkSecurityTests(unittest.TestCase):
    def test_rejects_private_and_special_ip_literals(self):
        for host in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "::1", "169.254.169.254"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                net._validate_network_url("http://%s/" % ("[%s]" % host if ":" in host else host))

    def test_rejects_hostname_with_any_non_public_dns_answer(self):
        public = (None, None, 0, "", ("93.184.216.34", 0))
        private = (None, None, 0, "", ("10.0.0.8", 0))
        with mock.patch.object(net.socket, "getaddrinfo", return_value=[public, private]):
            with self.assertRaisesRegex(ValueError, "Private or non-public"):
                net._validate_network_url("https://catalog.example/book.pdf")

    def test_allows_public_ip_literal(self):
        self.assertTrue(net._validate_network_url("https://93.184.216.34/book.pdf"))

    def test_redirect_destination_is_revalidated(self):
        handler = net._SafeRedirectHandler()
        req = urllib.request.Request("https://catalog.example/start")
        with mock.patch.object(net, "_validate_network_url", side_effect=ValueError("blocked")) as validate:
            with self.assertRaisesRegex(ValueError, "blocked"):
                handler.redirect_request(req, None, 302, "Found", {"Location": "http://127.0.0.1/"}, "http://127.0.0.1/")
            validate.assert_called_once_with("http://127.0.0.1/")

    def test_bounded_reader_rejects_oversized_response(self):
        with self.assertRaisesRegex(ValueError, "safety limit"):
            net._read_limited(io.BytesIO(b"x" * 11), 10, "Response")


if __name__ == "__main__":
    unittest.main()
