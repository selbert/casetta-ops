"""Unit tests for the Hayai staging job HTTP helper.

Run from this directory with:
    python3 -m unittest test_common.py

The test file is intentionally not listed in the jobs kustomization's
ConfigMap generator, so it is not deployed to the cluster.
"""

import io
import json
import unittest
import urllib.error
from unittest import mock

import common


class FakeResponse:
    def __init__(self, status=200, headers=None, body=b"{}"):
        self.status = status
        self.headers = headers or {}
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self):
        return self._body


class FakeOpener:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse()
        self.error = error
        self.requests = []
        self.timeouts = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return self.response


class HttpHelperTest(unittest.TestCase):
    def call_http(self, opener, *args, **kwargs):
        with mock.patch.object(
            common.urllib.request, "build_opener", return_value=opener
        ) as build_opener:
            result = common.http(*args, **kwargs)
        build_opener.assert_called_once()
        self.assertIs(build_opener.call_args.args[0], common.NoRedirect)
        self._build_opener = build_opener
        return result

    def test_get_without_form_or_body(self):
        """Regression test for the staging smoke UnboundLocalError."""
        opener = FakeOpener(
            FakeResponse(
                status=302,
                headers={"Location": "https://auth-staging.devtom.ch/"},
                body=b'{"ok": true}',
            )
        )

        status, headers, body = self.call_http(
            opener, "GET", "https://app-staging.devtom.ch/", timeout=7
        )

        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "https://auth-staging.devtom.ch/")
        self.assertEqual(body, {"ok": True})
        self.assertEqual(opener.timeouts, [7])
        request = opener.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, "https://app-staging.devtom.ch/")
        self.assertIsNone(request.data)

    def test_staging_host_uses_gateway_service_dns(self):
        """Staging hostnames are Host/SNI only; connect via Service DNS."""
        opener = FakeOpener(FakeResponse(body=b'{"ok": true}'))
        status, _, body = self.call_http(
            opener, "GET", "https://app-staging.devtom.ch/")
        self.assertEqual((status, body), (200, {"ok": True}))
        handlers = self._build_opener.call_args.args
        self.assertEqual(len(handlers), 2)
        self.assertIsInstance(handlers[1], common._GatewayHTTPSHandler)
        request = opener.requests[0]
        self.assertEqual(request.get_header("Host"), "app-staging.devtom.ch")
        conn = common._GatewayHTTPSConnection("app-staging.devtom.ch", timeout=7)
        self.assertEqual(conn.host, "envoy-internal.network.svc.cluster.local")
        self.assertEqual(conn.port, 443)
        self.assertEqual(conn._logical_host, "app-staging.devtom.ch")
        self.assertEqual(
            common.AUTH_SERVICE,
            "http://authentik-staging-server.hayai-staging"
            ".svc.cluster.local:80")
        conn.close()

    def test_json_body(self):
        opener = FakeOpener(FakeResponse(body=b'{"created": true}'))

        status, _, body = self.call_http(
            opener,
            "POST",
            "https://example.invalid/documents",
            body={"documentNumber": "STAGING-SMOKE-1"},
            headers={"Authorization": "Bearer test-only"},
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, {"created": True})
        request = opener.requests[0]
        self.assertEqual(
            json.loads(request.data.decode("utf-8")),
            {"documentNumber": "STAGING-SMOKE-1"},
        )
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-only")

    def test_form_body_is_url_encoded(self):
        opener = FakeOpener(FakeResponse(body=b'{"access_token": "test-only"}'))

        status, _, body = self.call_http(
            opener,
            "POST",
            "https://auth-staging.devtom.ch/application/o/token/",
            form={
                "grant_type": "client_credentials",
                "scope": "hayai:convert hayai:detect",
            },
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, {"access_token": "test-only"})
        request = opener.requests[0]
        self.assertEqual(
            request.data.decode("utf-8"),
            "grant_type=client_credentials&scope=hayai%3Aconvert+hayai%3Adetect",
        )
        self.assertEqual(
            request.get_header("Content-type"),
            "application/x-www-form-urlencoded",
        )

    def test_http_error_is_returned_not_raised(self):
        error = urllib.error.HTTPError(
            url="https://app-staging.devtom.ch/api/v1/documents/formats",
            code=401,
            msg="Unauthorized",
            hdrs={"WWW-Authenticate": "Bearer"},
            fp=io.BytesIO(b'{"errorCode": "UNAUTHORIZED"}'),
        )
        opener = FakeOpener(error=error)

        status, headers, body = self.call_http(
            opener,
            "GET",
            "https://app-staging.devtom.ch/api/v1/documents/formats",
        )

        self.assertEqual(status, 401)
        self.assertEqual(headers["WWW-Authenticate"], "Bearer")
        self.assertEqual(body, {"errorCode": "UNAUTHORIZED"})


if __name__ == "__main__":
    unittest.main()
