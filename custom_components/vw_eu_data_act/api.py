"""Client for the VW EU Data Act portal (OIDC login + data delivery)."""
from __future__ import annotations

import io
import json
import logging
import re
import uuid
import zipfile
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import aiohttp

from .const import (
    AUTH_START_PATH,
    BASE_URL,
    BRANDS,
    CALLBACK_LOGIN_PATH,
    DEFAULT_BRAND,
    DEFAULT_COUNTRY,
    DEFAULT_LANGUAGE,
    IDENTITY_HOSTS,
    LEGACY_BASE_URL,
    DOWNLOAD_PATH,
    LIST_PATH,
    METADATA_PATH,
    NO_CONTENT_SUFFIX,
    OIDC_AUTHORIZE_URL,
    OIDC_REDIRECT_URI,
    OIDC_SCOPE,
    RELATION_PATH,
    USER_AGENT,
    VEHICLES_PATH,
)

_LOGGER = logging.getLogger(__name__)


class ApiError(Exception):
    """Generic API failure.

    Carries the HTTP ``status`` when the failure came from an HTTP response, so
    callers can branch on it (e.g. retry 5xx) without grepping the message
    string. ``None`` for non-HTTP failures (connection errors, bad JSON, …).
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AuthError(ApiError):
    """Authentication failed or session expired."""


# Non-5xx statuses the identity provider returns for reasons unrelated to the
# credentials: 404 when the sign-in service is (re)deploying / a step URL is
# temporarily missing, 429 when we are rate limited.
_TRANSIENT_LOGIN_STATUSES = frozenset({404, 429})


def _is_transient_login_status(status: int) -> bool:
    """True when a login-step HTTP status is an upstream problem, not bad credentials."""
    return status >= 500 or status in _TRANSIENT_LOGIN_STATUSES


# Redirect statuses the identity provider / portal use while bouncing the
# browser back after the credentials POST. All of them are followed with a GET.
_LOGIN_REDIRECT_STATUSES = frozenset({301, 302, 303})
# Observed chain is 7 hops (authenticate -> oauth/sso -> consent -> oauth
# callback/success -> legacy portal /login -> 301 new portal /login ->
# /services/callbacklogin); anything much longer is a loop.
_MAX_LOGIN_REDIRECTS = 10
# Cookie the portal callback sets once the OIDC code has been exchanged.
_SESSION_COOKIE = "access_token"


def _redact_query(url: str) -> str:
    """Drop the query string for logging: redirect URLs carry the OIDC code."""
    return url.split("?", 1)[0]


_PORTAL_HOSTS = frozenset(urlparse(u).netloc for u in (BASE_URL, LEGACY_BASE_URL))


def _is_portal_callback(url: str) -> bool:
    """True if ``url`` is the portal's OIDC callback (``/services/callbacklogin``)."""
    parsed = urlparse(url)
    return parsed.netloc in _PORTAL_HOSTS and parsed.path.startswith(CALLBACK_LOGIN_PATH)


class _FormParser(HTMLParser):
    """Extract the first <form> action and all hidden/input fields."""

    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.fields: dict[str, str] = {}
        self._in_form = False
        self._done = False  # only capture the first form

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._done:
            return
        a = dict(attrs)
        if tag == "form" and self.action is None:
            self.action = a.get("action")
            self._in_form = True
        elif tag == "input" and self._in_form:
            name = a.get("name")
            if name:
                self.fields[name] = a.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._in_form:
            self._in_form = False
            self._done = True


def _parse_form(html: str) -> _FormParser:
    p = _FormParser()
    p.feed(html)
    return p


def _extract_template_model(html: str) -> dict:
    """Extract the VW identity ``templateModel`` JSON embedded in the page.

    The signin/authenticate pages carry their form state (hmac, relayState,
    prefilled email, postAction, error) in a JS object rather than HTML inputs:

        window._IDK = { templateModel: { ... }, csrf_token: '...' }
    """
    idx = html.find("templateModel")
    if idx == -1:
        return {}
    brace = html.find("{", idx)
    if brace == -1:
        return {}
    depth = 0
    for i in range(brace, len(html)):
        c = html[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[brace : i + 1])
                except ValueError:
                    return {}
    return {}


def _extract_csrf(html: str) -> str | None:
    """Pull the csrf_token out of the identity page's JS."""
    m = re.search(r"csrf_token\s*[:=]\s*['\"]([^'\"]+)['\"]", html)
    return m.group(1) if m else None


def _login_fields(html: str) -> tuple[dict[str, str], str | None]:
    """Collect the fields needed to POST a VW identity login step.

    Merges HTML hidden inputs with the JS templateModel/csrf so it works
    whether the page renders inputs server-side (email step) or via JS
    (password step). Returns (fields, form_action)."""
    form = _parse_form(html)
    fields: dict[str, str] = dict(form.fields)
    model = _extract_template_model(html)
    if model:
        for key in ("hmac", "relayState"):
            if model.get(key):
                fields[key] = model[key]
        email = (model.get("emailPasswordForm") or {}).get("email")
        if email:
            fields.setdefault("email", email)
    csrf = _extract_csrf(html)
    if csrf:
        fields.setdefault("_csrf", csrf)
    return fields, form.action


def _is_universal_login(fields: dict[str, str]) -> bool:
    """True for the Auth0 Universal Login page (state + username + password in one form)."""
    return {"state", "username", "password"} <= fields.keys() and "hmac" not in fields


def _authorize_url_from_redirect(location: str) -> str | None:
    """Extract the identity-service URL from the portal's login-start redirect.

    The portal points at a page carrying ``?redirect=<authorize URL>`` that only
    forwards via JavaScript; a direct redirect is accepted too. Only known https
    identity hosts are allowed, since the credentials are posted there.
    """
    target = location
    if urlparse(location).netloc in _PORTAL_HOSTS:
        target = parse_qs(urlparse(location).query).get("redirect", [""])[0]
    parsed = urlparse(target)
    if parsed.scheme != "https" or parsed.netloc not in IDENTITY_HOSTS:
        return None
    return target


def _login_error(html: str) -> str | None:
    """Return a human-readable login error from the page, if present."""
    model = _extract_template_model(html)
    err = model.get("error") or model.get("errorCode")
    if isinstance(err, dict):
        return err.get("text") or err.get("errorCode") or str(err)
    return str(err) if err else None


def _extract_vins(payload) -> list[dict]:
    """Best-effort extraction of vehicles from the (undocumented) vehicles body.

    Returns a list of {vin, nickname?} dicts. Walks the JSON for any 17-char
    VIN-like identifier so it is robust to wrapper shape ({vehicles:[]}, list, …).
    """
    vins: dict[str, dict] = {}

    def walk(node):
        if isinstance(node, dict):
            vin = node.get("vin") or node.get("vehicleIdentificationNumber")
            if isinstance(vin, str) and len(vin) == 17:
                vins.setdefault(vin, {"vin": vin})
                nick = node.get("vehicleNickname") or node.get("nickname") or node.get("modelName")
                if nick:
                    vins[vin]["nickname"] = nick
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(payload)
    return list(vins.values())


class EudaApiClient:
    """Authenticated client for the EU Data Act portal."""

    def __init__(self, session: aiohttp.ClientSession, email: str, password: str, brand: str = "volkswagen") -> None:
        self._session = session
        self._email = email
        self._password = password
        self._brand = brand
        self._logged_in = False

    # -- low level ---------------------------------------------------------

    async def _get(self, url: str, *, headers: dict | None = None, allow_redirects: bool = True):
        h = {"User-Agent": USER_AGENT, **(headers or {})}
        return await self._session.get(url, headers=h, allow_redirects=allow_redirects)

    async def _post_login_form(self, url: str, *, data: dict[str, str], referer: str):
        """POST a login form and follow redirects only as far as the portal callback.

        The browser flow after the credentials POST is a redirect chain that ends
        on ``/services/callbacklogin``, which exchanges the OIDC code, sets the
        ``access_token`` session cookie and redirects once more to a localized
        CMS landing page. That last page is irrelevant to authentication (and is
        missing for some locales), so redirects are followed by hand and the
        chain is cut at the callback. aiohttp stores each hop's cookies in the
        session jar whether or not it follows the redirect itself.

        Returns the callback response, or the first non-redirect response if
        the chain ends elsewhere (bad credentials, identity-provider error).
        """
        resp = await self._session.post(
            url,
            data=data,
            headers={"User-Agent": USER_AGENT, "Referer": referer},
            allow_redirects=False,
        )
        for _ in range(_MAX_LOGIN_REDIRECTS):
            if _is_portal_callback(str(resp.url)):
                return resp
            if resp.status not in _LOGIN_REDIRECT_STATUSES:
                return resp
            location = resp.headers.get("Location")
            if not location:
                return resp
            next_url = urljoin(str(resp.url), location)
            previous_url = str(resp.url)
            _LOGGER.debug("login step4: %s -> %s", resp.status, _redact_query(next_url))
            resp.release()
            resp = await self._get(
                next_url,
                headers={"Referer": previous_url},
                allow_redirects=False,
            )

        resp.release()
        raise ApiError(f"Login redirect chain exceeded {_MAX_LOGIN_REDIRECTS} hops")

    # -- authentication ----------------------------------------------------

    async def async_login(self) -> None:
        """Run the full OIDC login, populating the session cookie jar."""
        try:
            await self._do_login()
        except aiohttp.ClientError as err:
            raise ApiError(f"Network error during login: {err}") from err
        self._logged_in = True

    async def _portal_authorize_url(self) -> str | None:
        """Start the login at the portal, like its login button does.

        Sets the ``login_nonce`` cookie in our jar. Returns None when the portal
        gives no usable redirect.
        """
        brand = BRANDS.get(self._brand, BRANDS[DEFAULT_BRAND])["state"]
        query = urlencode({"brand": brand, "method": "login"})
        referer = f"{BASE_URL}/{DEFAULT_COUNTRY}/{DEFAULT_LANGUAGE}/login.html"
        async with await self._get(
            f"{BASE_URL}{AUTH_START_PATH}?{query}",
            headers={"Referer": referer, "Accept": "text/html,*/*;q=0.8"},
            allow_redirects=False,
        ) as resp:
            status = resp.status
            location = resp.headers.get("Location")
        if status not in _LOGIN_REDIRECT_STATUSES or not location:
            _LOGGER.warning("Portal login start returned HTTP %s", status)
            return None
        return _authorize_url_from_redirect(urljoin(BASE_URL, location))

    async def _do_login(self) -> None:
        # 1. Start at the portal, which picks the identity service and issues
        #    the login nonce. Fall back to the self-built URL if that fails.
        authorize_url = await self._portal_authorize_url()
        if authorize_url is None:
            _LOGGER.warning("Portal login start unusable; falling back to classic identity URL")
            authorize_url = self._build_authorize_url(self._brand)
        _LOGGER.debug("login step1: authorize url = %s", _redact_query(authorize_url))
        async with await self._get(authorize_url) as resp:
            signin_url = str(resp.url)
            signin_html = await resp.text()
            if _is_transient_login_status(resp.status):
                raise ApiError(
                    f"Identity provider error on sign-in page (HTTP {resp.status})",
                    status=resp.status,
                )
        _LOGGER.debug("login step2: signin page = %s (%d bytes)", signin_url, len(signin_html))

        # 2. POST the email (identifier step). Fields come from HTML inputs
        #    and/or the JS templateModel (hmac, _csrf, relayState).
        fields, action = _login_fields(signin_html)
        _LOGGER.debug("login step2: action=%s fields=%s", action, sorted(fields))
        if _is_universal_login(fields):
            # SEAT/CUPRA moved to an Auth0 Universal Login page in October 2026:
            # one form with state, username and password. It has no action, so
            # the browser posts it back to its own URL (which carries ?state=).
            fields.update(username=self._email, password=self._password, action="default")
            _LOGGER.debug("login step2: universal login page, POST credentials")
            await self._finish_login(urljoin(signin_url, action or ""), fields, signin_url)
            return
        if "hmac" not in fields or "_csrf" not in fields:
            raise AuthError(
                f"Could not parse the sign-in form (fields found: {sorted(fields)})"
            )
        fields["email"] = self._email
        identifier_action = urljoin(signin_url, action or "")
        async with self._session.post(
            identifier_action,
            data=fields,
            headers={"User-Agent": USER_AGENT, "Referer": signin_url},
        ) as resp:
            authenticate_url = str(resp.url)
            authenticate_html = await resp.text()
            status = resp.status
        _LOGGER.debug(
            "login step3: after identifier POST status=%s url=%s", status, authenticate_url
        )
        if _is_transient_login_status(status):
            raise ApiError(
                f"Identity provider error on identifier step (HTTP {status})",
                status=status,
            )

        # 3. The identifier step lands on the password (authenticate) page,
        #    whose hidden fields live in the JS templateModel, not HTML inputs.
        fields2, action2 = _login_fields(authenticate_html)
        _LOGGER.debug("login step3: action=%s fields=%s", action2, sorted(fields2))
        if "hmac" not in fields2 or "_csrf" not in fields2:
            err = _login_error(authenticate_html)
            raise AuthError(
                err
                or "Identity portal did not return the password form - check the "
                "email address (or the login flow changed)"
            )
        fields2["email"] = self._email
        fields2["password"] = self._password
        # The browser posts to the clean /login/authenticate URL with relayState
        # in the body; posting to authenticate_url (which carries ?relayState=)
        # duplicates it and is rejected with HTTP 400. Strip the query.
        if action2:
            authenticate_action = urljoin(authenticate_url, action2)
        else:
            authenticate_action = authenticate_url.split("?", 1)[0]
        _LOGGER.debug("login step4: POST credentials to %s", authenticate_action)
        await self._finish_login(authenticate_action, fields2, authenticate_url)

    async def _finish_login(self, url: str, data: dict[str, str], referer: str) -> None:
        # 4. POST credentials; follow the redirect chain back to the portal
        #    and stop at /services/callbacklogin, which sets the session cookie.
        async with await self._post_login_form(
            url,
            data=data,
            referer=referer,
        ) as resp:
            landing = str(resp.url)
            if _is_portal_callback(landing) and resp.status < 400:
                # The callback's own redirect (to the CMS landing page) is
                # deliberately not followed; the access_token cookie it set is
                # the proof the login worked. A failing callback (e.g. 5xx on
                # the code exchange) goes through the error handling below.
                cookie = resp.cookies.get(_SESSION_COOKIE)
                if not getattr(cookie, "value", cookie):
                    raise AuthError(
                        "Login callback did not establish a session "
                        f"({_SESSION_COOKIE} cookie missing)"
                    )
                _LOGGER.debug("login step4: callback set %s cookie", _SESSION_COOKIE)
                return
            landing_html = await resp.text()
            if resp.status >= 400:
                _LOGGER.debug(
                    "login step4: HTTP %s body[:500]=%s", resp.status, landing_html[:500]
                )
                # 5xx / 404 / 429 is the identity provider failing (or
                # throttling us), not our credentials — surface it as a
                # retryable ApiError so the coordinator keeps the entry alive
                # instead of demanding reauthentication.
                if _is_transient_login_status(resp.status):
                    raise ApiError(
                        f"Identity provider error (HTTP {resp.status})",
                        status=resp.status,
                    )
                err = _login_error(landing_html)
                if not err and "/u/login" in landing:
                    err = "Login failed - check email and password"
                raise AuthError(err or f"Login rejected (HTTP {resp.status})")
        _LOGGER.debug("login step4: landed on %s", landing)

        # A completed flow returns above from the portal callback. Anything else
        # that ended the chain is a failure: bad credentials re-render the
        # identity sign-in page (URL still on identity.vwgroup.io/signin-service,
        # or /u/login for the universal login page).
        if "signin-service" in landing or "/u/login" in landing or "/error" in landing:
            raise AuthError("Login failed - check email and password")
        raise AuthError(f"Login did not complete (ended at {_redact_query(landing)})")

    @staticmethod
    def _build_authorize_url(brand: str = "volkswagen") -> str:
        """Construct the OIDC authorize URL (bypasses the broken AEM servlet)."""
        from .const import get_oidc_client_id, get_oidc_state
        params = {
            "client_id": get_oidc_client_id(brand),
            "response_type": "code",
            "scope": OIDC_SCOPE,
            "state": get_oidc_state(brand),
            "redirect_uri": OIDC_REDIRECT_URI,
            "prompt": "login",
        }
        return f"{OIDC_AUTHORIZE_URL}?{urlencode(params)}"

    # -- authenticated requests -------------------------------------------

    async def _get_json(self, url: str, *, headers: dict | None = None, _retry: bool = True):
        try:
            async with await self._get(url, headers=headers) as resp:
                if resp.status in (401, 403) and _retry:
                    _LOGGER.debug("Session expired (%s) for %s; re-authenticating", resp.status, url)
                    self._logged_in = False
                    await self.async_login()
                    return await self._get_json(url, headers=headers, _retry=False)
                if resp.status >= 400:
                    raise ApiError(f"GET {url} -> HTTP {resp.status}", status=resp.status)
                text = await resp.text()
        except aiohttp.ClientError as err:
            raise ApiError(f"Connection error for {url}: {err}") from err
        try:
            return json.loads(text)
        except ValueError as err:
            raise ApiError(f"Invalid JSON from {url}: {err}") from err

    async def async_ensure_login(self) -> None:
        if not self._logged_in:
            await self.async_login()

    async def async_list_vehicles(self) -> list[dict]:
        await self.async_ensure_login()
        payload = await self._get_json(f"{BASE_URL}{VEHICLES_PATH}?viewPosition=FRONT_LEFT")
        vehicles = _extract_vins(payload)
        # Always enrich with the friendly vehicleNickname from the relation
        # endpoint (the authoritative source, e.g. "ID.3").
        for veh in vehicles:
            try:
                rel = await self.async_get_relation(veh["vin"])
                nickname = (rel.get("relation") or {}).get("vehicleNickname")
                _LOGGER.debug("relation for %s: nickname=%r", veh["vin"], nickname)
                if nickname:
                    veh["nickname"] = nickname
            except ApiError as err:
                _LOGGER.debug("Could not fetch nickname for %s: %s", veh["vin"], err)
        return vehicles

    async def async_get_relation(self, vin: str) -> dict:
        await self.async_ensure_login()
        # The relation endpoint requires a traceid header; it returns HTTP 400
        # without one.
        headers = {"traceid": f"vehicle-relation-fetch-{uuid.uuid4()}"}
        return await self._get_json(
            f"{BASE_URL}{RELATION_PATH.format(vin=vin)}", headers=headers
        )

    async def async_get_metadata(self, vin: str) -> dict:
        """Return the data-request metadata; ``Identifier`` is needed downstream."""
        await self.async_ensure_login()
        return await self._get_json(f"{BASE_URL}{METADATA_PATH.format(vin=vin)}")

    async def async_list_datasets(self, vin: str, identifier: str) -> list[dict]:
        """Return the rolling list of available zips: [{name, createdOn, size}]."""
        await self.async_ensure_login()
        url = f"{BASE_URL}{LIST_PATH.format(vin=vin, identifier=identifier)}"
        # The list endpoint requires the data-request type header (matching
        # metadata/partial); without it the backend returns HTTP 500.
        data = await self._get_json(url, headers={"type": "partial"})
        return data if isinstance(data, list) else data.get("files", [])

    async def async_download_dataset(self, vin: str, identifier: str, name: str) -> dict:
        """Download a specific zip by name and return the parsed JSON inside it."""
        await self.async_ensure_login()
        if name.endswith(NO_CONTENT_SUFFIX):
            raise ApiError(f"{name} contains no content")
        url = f"{BASE_URL}{DOWNLOAD_PATH.format(vin=vin, identifier=identifier)}"
        headers = {"filename": name, "type": "partial"}
        try:
            async with await self._get(url, headers=headers) as resp:
                if resp.status in (401, 403):
                    self._logged_in = False
                    await self.async_login()
                    async with await self._get(url, headers=headers) as resp2:
                        if resp2.status >= 400:
                            raise ApiError(
                                f"Download {name} -> HTTP {resp2.status}", status=resp2.status
                            )
                        raw = await resp2.read()
                elif resp.status >= 400:
                    raise ApiError(f"Download {name} -> HTTP {resp.status}", status=resp.status)
                else:
                    raw = await resp.read()
        except aiohttp.ClientError as err:
            raise ApiError(f"Connection error downloading {name}: {err}") from err
        return self._unzip_json(raw, name)

    @staticmethod
    def _unzip_json(raw: bytes, name: str) -> dict:
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                members = [n for n in zf.namelist() if n.lower().endswith(".json")]
                if not members:
                    raise ApiError(f"No JSON inside {name}")
                with zf.open(members[0]) as fh:
                    return json.loads(fh.read().decode("utf-8"))
        except (zipfile.BadZipFile, ValueError) as err:
            raise ApiError(f"Could not read {name}: {err}") from err
