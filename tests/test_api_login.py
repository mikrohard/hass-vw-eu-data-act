"""Login flow: redirect handling and error classification.

Two concerns:

* After the credentials POST the identity provider bounces the client back to
  the portal, whose ``/services/callbacklogin`` sets the ``access_token``
  session cookie and then redirects to a localized CMS landing page. The
  client follows that chain by hand and stops at the callback: the CMS page is
  irrelevant to authentication (and 404s for some locales), and VW asked
  integrations not to fetch it.

* VW's identity service intermittently answers a login step with HTTP 500 (a
  branded "general error" page), 404 (service redeploying) or 429 (rate
  limited). None of those is a credential problem, so they must surface as a
  retryable ApiError (with status) rather than an AuthError — otherwise the
  coordinator raises ConfigEntryAuthFailed and Home Assistant demands
  reauthentication for an error that would clear on the next poll.
"""
from __future__ import annotations

import pytest

from custom_components.vw_eu_data_act.api import ApiError, AuthError, EudaApiClient
from urllib.parse import quote

from custom_components.vw_eu_data_act.const import (
    AUTH_START_PATH,
    BASE_URL,
    CALLBACK_LOGIN_PATH,
    LEGACY_BASE_URL,
    OIDC_AUTHORIZE_URL,
)

AUTHENTICATE_URL = "https://identity.vwgroup.io/signin-service/v1/x/login/authenticate"
CALLBACK_URL = f"{BASE_URL}{CALLBACK_LOGIN_PATH}?code=abc&state=xyz"
CMS_LANDING_URL = f"{BASE_URL}/content/euda/de/de/user.html"

SIGNIN_HTML = """
<form action="/signin-service/v1/client@apps/login/identifier" method="POST">
  <input type="hidden" name="_csrf" value="csrf-1"/>
  <input type="hidden" name="hmac" value="hmac-1"/>
  <input type="hidden" name="relayState" value="relay-1"/>
</form>
"""

AUTHENTICATE_HTML = """
<form method="POST">
  <input type="hidden" name="_csrf" value="csrf-2"/>
  <input type="hidden" name="hmac" value="hmac-2"/>
  <input type="hidden" name="relayState" value="relay-1"/>
</form>
"""

ERROR_500_HTML = """
<!DOCTYPE html>
<html><head><meta name="identitykit" content="generalErrorBranded"/>
<title>Volkswagen ID</title></head><body></body></html>
"""


class FakeResponse:
    def __init__(
        self,
        status: int,
        text: str,
        url: str,
        *,
        location: str | None = None,
        cookies: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._text = text
        self.url = url
        self.headers = {"Location": location} if location else {}
        self.cookies = cookies or {}
        self.released = False

    async def text(self) -> str:
        return self._text

    async def read(self) -> bytes:
        return self._text.encode()

    def release(self) -> None:
        self.released = True

    def __await__(self):
        # aiohttp's request context manager is awaitable *and* usable with
        # ``async with``; the client uses both forms.
        async def _self():
            return self

        return _self().__await__()

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class FakeSession:
    """Serves a scripted queue of responses for get/post alike, recording each call."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    async def get(self, url, **kwargs) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self._responses.pop(0)

    def post(self, url, **kwargs) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self._responses.pop(0)


PORTAL_AUTHORIZE_URL = "https://group.identity.vwgroup.io/authorize?client_id=c&nonce=n"


def _portal_start(location: str | None = None, status: int = 302) -> FakeResponse:
    """Portal login-start servlet: redirects to a page carrying ?redirect=<authorize>."""
    if location is None:
        location = f"/de/en/redirect.html?redirect={quote(PORTAL_AUTHORIZE_URL, safe='')}"
    return FakeResponse(status, "", f"{BASE_URL}{AUTH_START_PATH}", location=location)


def _login_responses(*after_credentials: FakeResponse) -> list[FakeResponse]:
    """Responses _do_login consumes: portal start, authorize, identifier, then the credentials chain."""
    return [
        _portal_start(),
        FakeResponse(200, SIGNIN_HTML, "https://identity.vwgroup.io/signin-service/v1/x/login"),
        FakeResponse(200, AUTHENTICATE_HTML, f"{AUTHENTICATE_URL}?relayState=relay-1"),
        *after_credentials,
    ]


def _callback_response(**cookies: str) -> FakeResponse:
    return FakeResponse(302, "", CALLBACK_URL, location=CMS_LANDING_URL, cookies=cookies)


async def test_login_stops_at_portal_callback_and_skips_cms_page() -> None:
    # authenticate -> 303 to portal /login -> 302 to callbacklogin (sets the
    # session cookie, redirects to the CMS page). The CMS page is never fetched.
    hop1 = FakeResponse(
        303, "", AUTHENTICATE_URL, location=f"{BASE_URL}/login?code=abc&state=xyz"
    )
    hop2 = FakeResponse(
        302, "", f"{BASE_URL}/login?code=abc&state=xyz", location=CALLBACK_LOGIN_PATH + "?code=abc&state=xyz"
    )
    callback = _callback_response(access_token="jwt")
    session = FakeSession(_login_responses(hop1, hop2, callback))
    client = EudaApiClient(session, "user@example.com", "secret")

    await client.async_login()

    methods_and_urls = [(m, u) for m, u, _ in session.calls]
    assert methods_and_urls[3:] == [
        ("POST", AUTHENTICATE_URL),
        ("GET", f"{BASE_URL}/login?code=abc&state=xyz"),
        ("GET", CALLBACK_URL),
    ]
    assert all(kw["allow_redirects"] is False for _, _, kw in session.calls[3:])
    # Each hop carries the previous URL as Referer, like a browser would.
    assert session.calls[4][2]["headers"]["Referer"] == AUTHENTICATE_URL
    assert session.calls[5][2]["headers"]["Referer"] == f"{BASE_URL}/login?code=abc&state=xyz"
    assert hop1.released and hop2.released
    assert not callback.released  # handed back to the caller's ``async with``


async def test_login_follows_legacy_host_redirect_to_new_portal_callback() -> None:
    # A redirect_uri on the legacy host is 301'd to the new portal. The
    # callback on the new host must still be recognised, not followed
    # through to the CMS landing page.
    legacy_login = f"{LEGACY_BASE_URL}/login?code=abc&state=xyz"
    new_login = f"{BASE_URL}/login?code=abc&state=xyz"
    hop1 = FakeResponse(303, "", AUTHENTICATE_URL, location=legacy_login)
    hop2 = FakeResponse(301, "", legacy_login, location=new_login)
    hop3 = FakeResponse(
        302, "", new_login, location=CALLBACK_LOGIN_PATH + "?code=abc&state=xyz"
    )
    callback = _callback_response(access_token="jwt")
    session = FakeSession(_login_responses(hop1, hop2, hop3, callback))
    client = EudaApiClient(session, "user@example.com", "secret")

    await client.async_login()

    assert [u for _, u, _ in session.calls[4:]] == [legacy_login, new_login, CALLBACK_URL]
    assert not callback.released


async def test_login_callback_without_session_cookie_is_auth_error() -> None:
    session = FakeSession(_login_responses(_callback_response()))
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(AuthError, match="access_token"):
        await client.async_login()


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_login_callback_server_error_is_retryable(status: int) -> None:
    # The code exchange failing on the portal side is not a credential problem.
    failing_callback = FakeResponse(status, "", CALLBACK_URL)
    session = FakeSession(_login_responses(failing_callback))
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(ApiError) as excinfo:
        await client.async_login()

    assert not isinstance(excinfo.value, AuthError)
    assert excinfo.value.status == status


async def test_login_redirect_loop_is_retryable_api_error() -> None:
    loop_url = "https://identity.vwgroup.io/signin-service/v1/x/loop"
    hops = [FakeResponse(302, "", loop_url, location=loop_url) for _ in range(12)]
    session = FakeSession(_login_responses(*hops))
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(ApiError) as excinfo:
        await client.async_login()

    assert not isinstance(excinfo.value, AuthError)
    assert all(h.released for h in hops[:11])


async def test_login_redirect_without_location_ends_chain() -> None:
    # A 302 with no Location header cannot be followed; it is judged as the
    # final response (not on the portal, so the login did not complete).
    stuck_url = "https://identity.vwgroup.io/oidc/v1/oauth/sso?clientId=x"
    session = FakeSession(_login_responses(FakeResponse(302, "", stuck_url)))
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(AuthError, match="did not complete"):
        await client.async_login()


@pytest.mark.parametrize("status", [500, 502, 503, 404, 429])
async def test_login_transient_status_raises_retryable_api_error(status: int) -> None:
    session = FakeSession(
        _login_responses(
            FakeResponse(
                status,
                ERROR_500_HTML,
                AUTHENTICATE_URL,
            )
        )
    )
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(ApiError) as excinfo:
        await client.async_login()

    assert not isinstance(excinfo.value, AuthError)
    assert excinfo.value.status == status


@pytest.mark.parametrize("status", [404, 429, 503])
async def test_login_transient_status_on_signin_page_is_retryable(status: int) -> None:
    # Failure at step 1 (authorize -> sign-in page) must not be misread as a
    # broken form / bad credentials.
    session = FakeSession(
        [
            _portal_start(),
            FakeResponse(status, "", "https://identity.vwgroup.io/signin-service/v1/x/login"),
        ]
    )
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(ApiError) as excinfo:
        await client.async_login()

    assert not isinstance(excinfo.value, AuthError)
    assert excinfo.value.status == status


@pytest.mark.parametrize("status", [404, 429, 503])
async def test_login_transient_status_on_identifier_step_is_retryable(status: int) -> None:
    session = FakeSession(
        [
            _portal_start(),
            FakeResponse(200, SIGNIN_HTML, "https://identity.vwgroup.io/signin-service/v1/x/login"),
            FakeResponse(
                status,
                "",
                "https://identity.vwgroup.io/signin-service/v1/x/login/identifier",
            ),
        ]
    )
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(ApiError) as excinfo:
        await client.async_login()

    assert not isinstance(excinfo.value, AuthError)
    assert excinfo.value.status == status


async def test_login_other_4xx_still_raises_auth_error() -> None:
    # A plain 4xx that is not in the transient set (e.g. 403) stays an AuthError.
    session = FakeSession(
        _login_responses(
            FakeResponse(
                403,
                "",
                AUTHENTICATE_URL,
            )
        )
    )
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(AuthError):
        await client.async_login()


async def test_login_bad_credentials_still_raises_auth_error() -> None:
    # Bad credentials re-render the identity sign-in page with HTTP 200.
    session = FakeSession(
        _login_responses(
            FakeResponse(
                200,
                SIGNIN_HTML,
                AUTHENTICATE_URL,
            )
        )
    )
    client = EudaApiClient(session, "user@example.com", "wrong-password")

    with pytest.raises(AuthError):
        await client.async_login()


# --- Auth0 Universal Login (SEAT/CUPRA since October 2026, #68) -------------

UNIVERSAL_LOGIN_URL = "https://identity.vwgroup.io/u/login?state=auth0-state"

UNIVERSAL_LOGIN_HTML = """
<form method="POST" class="_form-login">
  <input type="hidden" name="state" value="auth0-state"/>
  <input type="text" name="username" value=""/>
  <input type="password" name="password"/>
  <button type="submit" name="action" value="default">Continue</button>
</form>
"""


async def test_universal_login_posts_credentials_to_own_url() -> None:
    resume = "https://identity.vwgroup.io/authorize/resume?state=auth0-state"
    portal_login = f"{BASE_URL}/login?code=abc&state=xyz"
    hop1 = FakeResponse(302, "", UNIVERSAL_LOGIN_URL, location=resume)
    hop2 = FakeResponse(302, "", resume, location=portal_login)
    hop3 = FakeResponse(
        302, "", portal_login, location=CALLBACK_LOGIN_PATH + "?code=abc&state=xyz"
    )
    callback = _callback_response(access_token="jwt")
    session = FakeSession(
        [_portal_start(), FakeResponse(200, UNIVERSAL_LOGIN_HTML, UNIVERSAL_LOGIN_URL), hop1, hop2, hop3, callback]
    )
    client = EudaApiClient(session, "user@example.com", "secret")

    await client.async_login()

    method, url, kwargs = session.calls[2]
    assert (method, url) == ("POST", UNIVERSAL_LOGIN_URL)
    assert kwargs["data"] == {
        "state": "auth0-state",
        "username": "user@example.com",
        "password": "secret",
        "action": "default",
    }
    assert [u for _, u, _ in session.calls[3:]] == [resume, portal_login, CALLBACK_URL]


async def test_universal_login_bad_credentials_is_auth_error() -> None:
    session = FakeSession(
        [
            _portal_start(),
            FakeResponse(200, UNIVERSAL_LOGIN_HTML, UNIVERSAL_LOGIN_URL),
            FakeResponse(400, UNIVERSAL_LOGIN_HTML, UNIVERSAL_LOGIN_URL),
        ]
    )
    client = EudaApiClient(session, "user@example.com", "secret")

    with pytest.raises(AuthError, match="check email and password"):
        await client.async_login()


def test_redirect_uri_is_on_new_portal_host() -> None:
    from custom_components.vw_eu_data_act.const import OIDC_REDIRECT_URI

    assert OIDC_REDIRECT_URI == f"{BASE_URL}/login"


# --- Portal login start (login_nonce, #75) ---------------------------------


async def test_login_starts_at_portal_and_follows_its_authorize_url() -> None:
    session = FakeSession(_login_responses(_callback_response(access_token="jwt")))
    client = EudaApiClient(session, "user@example.com", "secret")

    await client.async_login()

    method, url, kwargs = session.calls[0]
    assert method == "GET"
    assert url == f"{BASE_URL}{AUTH_START_PATH}?brand=VOLKSWAGEN_PASSENGER_CARS&method=login"
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["Referer"] == f"{BASE_URL}/de/en/login.html"
    assert session.calls[1][1] == PORTAL_AUTHORIZE_URL


@pytest.mark.parametrize(
    "start",
    [
        _portal_start(status=500),  # no redirect at all
        _portal_start(location="https://evil.example/authorize?x=1"),  # foreign host
        _portal_start(location=f"/r.html?redirect={quote('http://identity.vwgroup.io/a')}"),  # not https
    ],
)
async def test_login_falls_back_to_classic_authorize_url(start: FakeResponse) -> None:
    session = FakeSession(
        [start, *_login_responses(_callback_response(access_token="jwt"))[1:]]
    )
    client = EudaApiClient(session, "user@example.com", "secret")

    await client.async_login()

    assert session.calls[1][1].startswith(OIDC_AUTHORIZE_URL + "?")
