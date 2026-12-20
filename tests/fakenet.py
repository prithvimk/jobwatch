"""A curl_cffi session answered by a handler instead of the network. curl_cffi has no mock transport, so the
handler is written against httpx's request/response types and httpx (a dev dependency) does the redirect and
cookie handling; the code under test only ever sees curl_cffi's Session, Response and exceptions."""

import httpx
from curl_cffi import requests
from curl_cffi.requests.exceptions import ConnectionError


class FakeSession(requests.Session):
    def __init__(self, handler, **kwargs):
        super().__init__(**kwargs)
        self.handler = handler
        self._inner = httpx.Client(transport=httpx.MockTransport(lambda req: self.handler(req)))

    def request(self, method, url, params=None, data=None, json=None, headers=None, allow_redirects=True, **_):
        try:
            got = self._inner.request(method, url, params=params, data=data, json=json, headers=headers,
                                      follow_redirects=allow_redirects is not False)
        except httpx.TransportError as e:
            raise ConnectionError(str(e)) from e
        r = requests.Response()
        r.url, r.status_code, r.content = str(got.url), got.status_code, got.content
        r.reason, r.ok = got.reason_phrase, got.status_code < 400
        r.headers = requests.Headers(dict(got.headers))
        return r
