# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Tenant credential and connection checks, for upload and check-init.

demisto-sdk's upload first asks the tenant for its version (GET /about). When
that call fails for ANY reason - a rejected key, a DNS failure, a TLS
interception, a proxy, a console URL where the API URL belongs - it logs the
real exception at DEBUG and prints only "Could not connect to the server. Try
checking your connection configurations." A swapped API key and auth ID read
exactly like a network outage. These checks find the actual cause and report
it the way every other spellbook finding is reported.

They follow demisto_client's own reading of the environment, because that is
what the SDK sends: DEMISTO_ADVANCED_API_KEY wins over DEMISTO_API_KEY,
DEMISTO_API_KEY_ID over XSIAM_AUTH_ID, the proxy comes from HTTPS_PROXY (or
HTTP_PROXY for an http:// URL) with NO_PROXY ignored, and with an auth ID an
https:// host is rewritten to https://api-<host>/xsoar.

After an upload demisto-sdk reports as failed, two causes are explained the
same way: a gateway answering for a tenant that did not answer in time, or a
dropped connection, which can both happen while the tenant is still
installing; and the tenant refusing the upload because another install holds
its cluster lock. Each reads as plain failure and invites the immediate
re-upload that does not help. A third, the tenant's dry run of the install
failing with a bare error code, is named without a cause, because the same
content has been seen to install on a later attempt. A 401 on the upload
itself, after the check above read the tenant's version, is named as a key
that may not install content; and demisto-sdk crashing on a refusal that is
a firewall's or proxy's page, or failing its own first call moments after
the check passed, is named too. The failure stays a failure.
"""

import ast
import functools
import html
import json
import os
import re
import warnings
from urllib.parse import urlparse

from .xsiam_validator import ValidationIssue

# A Cortex API key is a long random string; the auth ID that goes with it is
# the key's short numeric ID from the console's API Keys page. Neither rule is
# a full validation of the value, but each catches the two being swapped,
# which the tenant otherwise reports only as a refused connection.
API_KEY_MIN_LENGTH = 19

# Connect and read timeouts, in seconds. The probe turns urllib3's retries off,
# so these bound it; with the default three retries a silent host held upload
# for two minutes.
PROBE_TIMEOUT = (10, 30)

# Findings about the route to the tenant rather than the settings it was given.
# check-init reports these as warnings: a CI job that builds without a route to
# the tenant must still pass `check-init && build --all`.
NETWORK_PATH_RULES = {
    "tenant_dns_failed",
    "tenant_proxy_failed",
    "tenant_timeout",
    "tenant_tls_failed",
    "tenant_unreachable",
}


def credential_variables(environ=None) -> tuple[str, str | None]:
    """Return the key variable and the auth ID variable demisto_client sends."""
    environ = os.environ if environ is None else environ
    key_var = (
        "DEMISTO_ADVANCED_API_KEY" if environ.get("DEMISTO_ADVANCED_API_KEY")
        else "DEMISTO_API_KEY"
    )
    if environ.get("DEMISTO_API_KEY_ID"):
        auth_var = "DEMISTO_API_KEY_ID"
    elif environ.get("XSIAM_AUTH_ID"):
        auth_var = "XSIAM_AUTH_ID"
    else:
        auth_var = None
    return key_var, auth_var


def _key_fix(key_var: str, auth_var: str | None) -> str:
    return (
        f"set {key_var} to the long key string and {auth_var or 'XSIAM_AUTH_ID'} "
        f"to the key's numeric ID, both from the console's API Keys page"
    )


QUOTES_FIX = (
    "remove them; note that `docker run --env-file` keeps quotes literally, so "
    "write KEY=value with none"
)

# The quotes remedy was given for a line break too, which has another source:
# a key or .env file saved with Windows (CRLF) line endings keeps its carriage
# return through $(cat file) or when sourced into the shell, while docker run
# --env-file strips it.
LINE_BREAK_FIX = (
    "remove the line break or carriage return; a key or .env file saved with "
    "Windows (CRLF) line endings keeps a carriage return when read with "
    "$(cat file) or sourced into the shell - save it with LF endings, or pass "
    "it with docker run --env-file, which strips it"
)


def check_base_url(environ=None) -> list[ValidationIssue]:
    """Check DEMISTO_BASE_URL's shape offline, as check_credentials does the key.

    A URL in literal quotes (as --env-file passes them), one carrying a line
    break, or one with no scheme was shown as [OK], then reported as a DNS or
    connection failure under the no-route rules, which no network change can
    fix. The value is not echoed.

    Returns:
        At most one finding, an error. Empty when the URL is unset or sound.
    """
    environ = os.environ if environ is None else environ
    value = environ.get("DEMISTO_BASE_URL") or ""
    if not value:
        return []
    if "\n" in value or "\r" in value:
        problem, remedy = "the value carries a line break", LINE_BREAK_FIX
    elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        problem, remedy = "the value carries surrounding quotes", QUOTES_FIX
    elif value != value.strip():
        problem, remedy = "the value carries surrounding spaces", "remove them"
    elif not value.lower().startswith(("https://", "http://")):
        problem = "the value has no scheme"
        remedy = (
            "write the URL in full, starting https://, such as "
            "https://your-instance.xdr.paloaltonetworks.com"
        )
    else:
        return []
    return [ValidationIssue(
        rule_name="base_url_malformed",
        severity="error",
        file_path="DEMISTO_BASE_URL",
        message=problem,
        consequence=(
            "demisto-sdk sends it as written, so the request fails and is "
            "reported only as a connection failure, which no network change fixes"
        ),
        remediation=remedy,
    )]


def describe_base_url(value: str) -> str:
    """Name a DEMISTO_BASE_URL's host and port, never anything before the host."""
    parsed = urlparse(value.strip())
    try:
        port = parsed.port
    except ValueError:
        port = None
    port = port or {"https": 443, "http": 80}.get(parsed.scheme.lower())
    shown = f"host {parsed.hostname or 'unknown'}"
    if port:
        shown += f", port {port}"
    if parsed.path.strip("/"):
        shown += f", path {parsed.path}"
    return shown


def _overrides(environ, key_var: str, auth_var: str | None) -> str:
    """Say which variable demisto_client sends over the one it ignores.

    A finding about the variable sent is otherwise misread as about the other,
    which may be the one meant to be used.
    """
    notes = []
    if key_var == "DEMISTO_ADVANCED_API_KEY" and environ.get("DEMISTO_API_KEY"):
        notes.append("DEMISTO_ADVANCED_API_KEY is the one sent - it overrides "
                     "DEMISTO_API_KEY, so unset it to use that one")
    if auth_var == "DEMISTO_API_KEY_ID" and environ.get("XSIAM_AUTH_ID"):
        notes.append("DEMISTO_API_KEY_ID is the one sent - it overrides "
                     "XSIAM_AUTH_ID, so unset it to use that one")
    return "".join(f"; {note}" for note in notes)


def _unquoted(value: str) -> str:
    return value.strip().strip("\"'")


def check_credentials(environ=None) -> list[ValidationIssue]:
    """Check the shape of the credentials demisto_client will send, offline.

    Values are never echoed: findings name the variable and describe the
    value's length or kind only.

    Args:
        environ: The environment to read; os.environ when None.

    Returns:
        Findings, all errors. Empty when nothing is wrong or nothing is set.
    """
    environ = os.environ if environ is None else environ
    key_var, auth_var = credential_variables(environ)
    raw_key = environ.get(key_var) or ""
    raw_auth = (environ.get(auth_var) or "") if auth_var else ""
    issues = []

    for name, value in ((key_var, raw_key), (auth_var, raw_auth)):
        if not name or not value:
            continue
        if "\n" in value or "\r" in value:
            noise, remedy = "a line break", LINE_BREAK_FIX
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            noise, remedy = "surrounding quotes", QUOTES_FIX
        else:
            continue
        issues.append(ValidationIssue(
            rule_name="credential_has_noise",
            severity="error",
            file_path=name,
            message=f"the value carries {noise}",
            consequence=(
                "it is sent as part of the credential, so the request fails "
                "and demisto-sdk reports only that it could not connect"
            ),
            remediation=remedy,
        ))

    key, auth_id = _unquoted(raw_key), _unquoted(raw_auth)
    if auth_id and not auth_id.isdigit():
        if key and key.isdigit():
            issues.append(ValidationIssue(
                rule_name="credentials_swapped",
                severity="error",
                file_path=f"{key_var} / {auth_var}",
                message=(
                    f"the two look swapped: {auth_var} holds a "
                    f"{len(auth_id)}-character value and {key_var} a short "
                    f"number"
                ),
                consequence=(
                    "the tenant rejects the request, and demisto-sdk reports "
                    "it only as 'Could not connect to the server'"
                ),
                remediation=(
                    f"swap them: {_key_fix(key_var, auth_var)}"
                    f"{_overrides(environ, key_var, auth_var)}"
                ),
            ))
            return issues
        issues.append(ValidationIssue(
            rule_name="auth_id_not_numeric",
            severity="error",
            file_path=auth_var,
            message=(
                f"holds a {len(auth_id)}-character value that is not a "
                f"number, but an auth ID is the key's numeric ID"
            ),
            consequence="the tenant rejects the request",
            remediation=_key_fix(key_var, auth_var) + _overrides(environ, key_var, auth_var),
        ))

    if key and len(key) < API_KEY_MIN_LENGTH:
        issues.append(ValidationIssue(
            rule_name="api_key_too_short",
            severity="error",
            file_path=key_var,
            message=(
                f"is {len(key)} characters, but a Cortex API key is far "
                f"longer (at least {API_KEY_MIN_LENGTH})"
                + (" - it looks like an auth ID" if key.isdigit() else "")
            ),
            consequence="the tenant rejects the request",
            remediation=_key_fix(key_var, auth_var) + _overrides(environ, key_var, auth_var),
        ))
    return issues


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Follow urllib3's .reason and Python's cause/context links.

    Failing those, an exception carried in the arguments: urllib3 wraps a
    dropped connection as ProtocolError("Connection aborted.", <error>)
    without raising from it.
    """
    chain, current = [], exc
    while current is not None and current not in chain:
        chain.append(current)
        reason = getattr(current, "reason", None)
        carried = [arg for arg in current.args if isinstance(arg, BaseException)]
        current = (
            reason if isinstance(reason, BaseException)
            else current.__cause__ or current.__context__
            or (carried[-1] if carried else None)
        )
    return chain


def _scrub(text: str) -> str:
    """Drop user:password@ from any URL in an error message, and trim it."""
    return re.sub(r"//[^/\s@]+@", "//***@", text)[:200]


def shown_url(url: str) -> str:
    """A URL with anything before its host (user:password@) left out.

    check-init already shows DEMISTO_BASE_URL as host, port and path only;
    upload's banner and two tenant findings printed it whole.
    """
    return re.sub(r"//[^/\s@]+@", "//", url.strip())


def _plain(text: str) -> str:
    """Take errno numbers and OpenSSL's codes and source lines out of text."""
    text = re.sub(r"\[Errno -?\d+\]\s*", "", text)
    text = re.sub(r"\[SSL(?:: [A-Z0-9_]+)?\]\s*", "", text)
    text = re.sub(r"\s*\(_ssl\.c:\d+\)", "", text)
    return _scrub(text.strip())


# What breaks the call is a path after the host. With an auth ID,
# demisto_client turns https://<host> into https://api-<host>/xsoar itself, so
# the console host is right, as the README's own example uses it.
WRONG_URL_FIX = (
    "set DEMISTO_BASE_URL to the tenant's https:// address with no path after "
    "the host, for example https://your-instance.xdr.paloaltonetworks.com"
)


def _endpoint(url: str) -> str:
    """Return a URL's host:port, with the port its scheme implies if none is given.

    The port is what to fix when a known host refuses, so it is always named.
    """
    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80
    return f"{parsed.hostname or url}:{port}"


def _in_words(chain: list[BaseException]) -> str:
    """Say what failed at the socket in words, not in Python's names for it.

    The system's own text for an errno ("connection refused"), else the
    deepest exception's text without errno numbers or OpenSSL locations.
    """
    for error in reversed(chain):
        said = getattr(error, "strerror", None)
        if isinstance(said, str) and said:
            said = _plain(said)
            return said[:1].lower() + said[1:]
    return _plain(str(chain[-1]))


def describe_connection_failure(
    exc: BaseException, target: str, environ=None
) -> ValidationIssue:
    """Turn the exception from GET /about into a finding naming the cause.

    Args:
        exc: What the request raised.
        target: The URL demisto_client actually requested from, after its
            own rewriting of DEMISTO_BASE_URL.
        environ: The environment to read; os.environ when None.
    """
    environ = os.environ if environ is None else environ
    key_var, auth_var = credential_variables(environ)
    host = urlparse(target).hostname or target
    endpoint = _endpoint(target)
    # demisto_client rewrites https://<host> to https://api-<host> when an
    # auth ID is set, so a finding naming the host the user never typed
    # says where it came from.
    given = urlparse((environ.get("DEMISTO_BASE_URL") or "").strip())
    if auth_var and given.hostname and given.hostname != host:
        # The port as typed, never anything before the host.
        try:
            typed_port = f":{given.port}" if given.port else ""
        except ValueError:
            typed_port = ""
        derived = (
            f" (the API host derived from {given.scheme}://{given.hostname}"
            f"{typed_port}, because {auth_var} is set)"
        )
        host += derived
        endpoint += derived

    def issue(rule, message, consequence, remediation, variable="DEMISTO_BASE_URL"):
        return ValidationIssue(
            rule_name=rule, severity="error", file_path=variable,
            message=message, consequence=consequence, remediation=remediation,
        )

    status = getattr(exc, "status", None)
    if isinstance(status, int) and status:
        reason = getattr(exc, "reason", "") or ""
        answered = f"HTTP {status} {reason}".rstrip()
        if status in (401, 403, 404) and not auth_var:
            # upload refuses to run without an auth ID, whatever the server,
            # so "an XSOAR server needs none" was advice it would not take.
            return issue(
                "tenant_auth_id_missing",
                f"is not set, and the tenant refused the request ({answered})",
                "nothing can be uploaded",
                "set XSIAM_AUTH_ID to the key's numeric ID from the console's "
                "API Keys page; upload requires it",
                variable="XSIAM_AUTH_ID",
            )
        if status in (401, 403):
            overridden = _overrides(environ, key_var, auth_var)
            return issue(
                "tenant_auth_rejected",
                f"the tenant rejected the credentials ({answered})",
                "nothing can be uploaded; demisto-sdk reports this only as "
                "'Could not connect to the server'",
                f"{_key_fix(key_var, auth_var)}; check they are not swapped, "
                f"that the key has not expired, and that it has the Instance "
                f"Administrator role{overridden}",
                variable=f"{key_var} / {auth_var}",
            )
        if status == 404:
            return issue(
                "tenant_wrong_url",
                f"nothing answers the Cortex API at {shown_url(target)} (HTTP 404)",
                "nothing can be uploaded",
                WRONG_URL_FIX,
            )
        return issue(
            "tenant_http_error",
            f"the tenant answered {answered}",
            "nothing can be uploaded",
            "retry; if it persists, check the tenant's status in the console",
        )

    chain = _exception_chain(exc)
    names = [type(e).__name__ for e in chain]
    raw = _scrub(str(chain[-1]))
    # Shown without Python's exception names, errno numbers or OpenSSL's
    # source locations: the cause in words is what the user acts on.
    detail = _plain(raw)

    proxy_errors = [e for e in chain if type(e).__name__ == "ProxyError"]
    if proxy_errors:
        # urllib3 raises ProxyError only for the connection to the proxy, so
        # anything beneath it - a DNS or TLS failure - is the proxy's.
        proxy_var = "HTTPS_PROXY" if target.lower().startswith("https") else "HTTP_PROXY"
        proxy_url = environ.get(proxy_var) or ""
        proxy_host = urlparse(proxy_url).hostname or proxy_var
        proxy_at = _endpoint(proxy_url) if urlparse(proxy_url).hostname else proxy_var
        said = _scrub(str(proxy_errors[0].args[0] if proxy_errors[0].args else proxy_errors[0]))
        # Filed under the proxy variable, the one to change.
        if "NameResolutionError" in names or "gaierror" in names:
            message = f"could not resolve the proxy host {proxy_host}"
        elif "only use HTTP" in said or any("SSL" in n for n in names):
            message = f"is https://, but the proxy {proxy_host} speaks plain HTTP"
        else:
            message = f"could not connect to the proxy {proxy_at}: {_in_words(chain)}"
        return issue(
            "tenant_proxy_failed",
            message,
            "the tenant cannot be reached through it",
            f"correct {proxy_var} - a plain HTTP proxy is written http://host:port "
            f"even for https traffic - or unset it if the tenant is reachable "
            f"directly (NO_PROXY is not honoured); its name may resolve only "
            f"over VPN DNS, and it must be passed into the container with -e",
            variable=proxy_var,
        )
    if "NameResolutionError" in names or "gaierror" in names:
        return issue(
            "tenant_dns_failed",
            f"could not resolve {host}",
            "the tenant cannot be reached at all",
            "check the host in DEMISTO_BASE_URL; on a VPN, Docker may not use "
            "the VPN's DNS - compare `nslookup` on the host",
        )
    if any("SSL" in n or "Certificate" in n for n in names):
        if (any(n in ("SSLCertVerificationError", "CertificateError") for n in names)
                or "CERTIFICATE_VERIFY_FAILED" in raw):
            if "mismatch" in raw.casefold():
                # The CA is trusted, so a proxy is not the likely cause.
                return issue(
                    "tenant_tls_failed",
                    f"TLS verification of {host} failed: {detail}",
                    "the connection is refused before any request is made",
                    "the certificate does not name this host: set "
                    "DEMISTO_BASE_URL to the tenant's own https:// host name, "
                    "not an IP address or alias",
                )
            return issue(
                "tenant_tls_failed",
                f"TLS verification of {host} failed: {detail}",
                "the connection is refused before any request is made",
                "this is usually a corporate proxy intercepting TLS: point "
                "SSL_CERT_FILE at its CA bundle; to confirm, retry with "
                "--insecure or -e DEMISTO_VERIFY_SSL=false (diagnosis only)",
            )
        return issue(
            "tenant_tls_failed",
            f"the TLS handshake with {endpoint} failed: {detail}",
            "the connection is refused before any request is made",
            "set DEMISTO_BASE_URL to the tenant's https:// address on its HTTPS "
            "port (443 unless your tenant uses another); a wrong port or a "
            "plain-HTTP endpoint gives this",
        )
    if any("Timeout" in n or n == "timeout" for n in names):
        if "ReadTimeoutError" in names:
            # Connected, so the route and any proxy are fine: the tenant is
            # slow or stuck.
            return issue(
                "tenant_timeout",
                f"{endpoint} accepted the connection but did not answer within "
                f"{PROBE_TIMEOUT[1]}s",
                "the tenant is not answering, so nothing can be uploaded",
                "retry; if it persists, check the tenant's status in the console",
            )
        # demisto_client reads HTTP_PROXY, not HTTPS_PROXY, for an http:// URL.
        proxy_var = "HTTPS_PROXY" if target.lower().startswith("https") else "HTTP_PROXY"
        return issue(
            "tenant_timeout",
            f"{endpoint} did not accept a connection within {PROBE_TIMEOUT[0]}s",
            "the tenant cannot be reached",
            f"check firewall and proxy settings; inside Docker, pass "
            f"{proxy_var} with -e if your network needs one",
        )
    if "RemoteDisconnected" in names or "ConnectionResetError" in names:
        # Connected, so the address was reached: "cannot be reached" and the
        # network-path fix sent the user to check what had worked.
        dropped = "closed" if "RemoteDisconnected" in names else "reset"
        return issue(
            "tenant_unreachable",
            f"{endpoint} {dropped} the connection without an answer",
            "the tenant, or something in front of it, dropped the request",
            "retry; if it persists, check the tenant's status in the console, "
            "and any proxy or firewall on the way to it",
        )
    message = f"could not connect to {endpoint}: {_in_words(chain)}"
    return issue(
        "tenant_unreachable",
        message,
        "the tenant cannot be reached",
        "check DEMISTO_BASE_URL and the network path to it",
    )


def _single_attempt_client(insecure: bool):
    """Configure demisto_client from the environment as demisto-sdk does.

    urllib3's retries are turned off, so PROBE_TIMEOUT bounds each request.

    Returns:
        (client, the URL it requests from after its own rewriting).

    Raises:
        ImportError: demisto_client is not installed.
        Exception: whatever demisto_client.configure raises; its text can
            quote DEMISTO_HTTP_HEADERS, so it is never shown.
    """
    import demisto_client
    from urllib3.util import Retry

    # demisto-sdk's own rule: --insecure turns verification off, otherwise
    # None leaves it to DEMISTO_VERIFY_SSL.
    verify = False if insecure else None
    client = demisto_client.configure(verify_ssl=verify)
    target = (
        getattr(client.api_client.configuration, "host", "")
        or os.environ.get("DEMISTO_BASE_URL", "")
    )
    pool = client.api_client.rest_client.pool_manager
    pool.request = functools.partial(
        pool.request, retries=Retry(connect=0, read=0, other=0)
    )
    return client, target


def verification_disabled(insecure: bool, environ=None) -> str | None:
    """Name what turns certificate verification off, as demisto_client reads it."""
    environ = os.environ if environ is None else environ
    if insecure:
        return "--insecure"
    if (environ.get("DEMISTO_VERIFY_SSL") or "").lower() in ("false", "0", "no"):
        return f"DEMISTO_VERIFY_SSL={environ['DEMISTO_VERIFY_SSL']}"
    return None


# demisto_client's own test of DEMISTO_HTTP_HEADERS (its __init__.py), used
# when it cannot be imported from there.
HTTP_HEADERS_PATTERN = r"^([\w-]+=[^=,\n]+)(,[\w-]+=[^=,\n]+)*$"


def client_config_issue(environ=None) -> ValidationIssue:
    """Say which variable stopped demisto_client from being configured.

    demisto_client checks DEMISTO_HTTP_HEADERS, then
    DEMISTO_CONNECTION_POOL_MAXSIZE, before it contacts anything; the same
    checks here name the variable at fault without its value, which can hold
    a token. Anything else gets the general finding.

    Args:
        environ: The environment to read; os.environ when None.
    """
    environ = os.environ if environ is None else environ
    try:
        from demisto_client import DEMISTO_HTTP_HEADERS_REGEX_PATTERN as headers_pattern
    except ImportError:
        headers_pattern = HTTP_HEADERS_PATTERN
    headers = environ.get("DEMISTO_HTTP_HEADERS") or ""
    pool = environ.get("DEMISTO_CONNECTION_POOL_MAXSIZE") or ""
    consequence = "demisto-sdk fails the same way before contacting the tenant"
    if headers.strip(" ") and not re.match(headers_pattern, headers):
        return ValidationIssue(
            rule_name="tenant_client_config_invalid",
            severity="error",
            file_path="DEMISTO_HTTP_HEADERS",
            message="is not in the form header1=value1,header2=value2",
            consequence=consequence,
            remediation=(
                "write it as name=value pairs separated by commas, with no '=' "
                "or ',' inside a value; its value is not shown, as it can hold "
                "a token"
            ),
        )
    if pool and not pool.isdigit():
        return ValidationIssue(
            rule_name="tenant_client_config_invalid",
            severity="error",
            file_path="DEMISTO_CONNECTION_POOL_MAXSIZE",
            message="is not a number",
            consequence=consequence,
            remediation="set it to a whole number, such as 10, or unset it",
        )
    return ValidationIssue(
        rule_name="tenant_client_config_invalid",
        severity="error",
        file_path="environment",
        message="the API client cannot be configured from these settings",
        consequence=consequence,
        remediation=(
            "check DEMISTO_BASE_URL, DEMISTO_HTTP_HEADERS "
            "(header1=value1,header2=value2), DEMISTO_CONNECTION_POOL_MAXSIZE "
            "(a number) and the credential variables; the error text is not "
            "shown because it can contain a header value"
        ),
    )


def probe_tenant(insecure: bool = False) -> tuple[str | None, ValidationIssue | None]:
    """Make the call demisto-sdk's upload makes first, and explain a failure.

    Returns (server version, None) on success, (None, finding) on failure,
    and (None, None) when demisto_client is unavailable to make the call.
    """
    # urllib3's InsecureRequestWarning (and a FutureWarning on a URL with no
    # scheme) reached stderr from site-packages on every unverified probe;
    # the caller says certificate validation is off in its own words.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _probe_tenant(insecure)


def _probe_tenant(insecure: bool) -> tuple[str | None, ValidationIssue | None]:
    """probe_tenant's body, run with warnings silenced."""
    try:
        client, target = _single_attempt_client(insecure)
    except ImportError:
        return None, None
    except Exception:
        # Raised before any connection, from the environment alone. Its text
        # is not shown: it can quote DEMISTO_HTTP_HEADERS, tokens included.
        return None, client_config_issue()

    try:
        body, _status, _headers = client.generic_request(
            "/about", "GET", _request_timeout=PROBE_TIMEOUT
        )
    except Exception as exc:
        return None, describe_connection_failure(exc, target)

    try:
        version = json.loads(str(body).replace("'", '"')).get("demistoVersion")
    except (ValueError, AttributeError):
        version = None
    if not version:
        return None, ValidationIssue(
            rule_name="tenant_unexpected_response",
            severity="error",
            file_path="DEMISTO_BASE_URL",
            message=f"{shown_url(target)} answered, but not with a Cortex server version",
            consequence=(
                "demisto-sdk treats this as no connection and uploads nothing"
            ),
            remediation=WRONG_URL_FIX,
        )
    return version, None


# demisto-sdk ends a failed upload with a summary table under this line
# (uploader.py print_summary): tabulate's fancy_grid, columns NAME, TYPE and
# ERROR, one row per failed item. NAME is the item's directory name, so a
# pack uploaded whole has a row named after its folder. A cell holding
# several lines spans several lines of the table.
SDK_FAILED_UPLOADS_HEADER = "FAILED UPLOADS:"
SDK_FAILED_UPLOADS_COLUMNS = ["NAME", "TYPE", "ERROR"]

# The ERROR cell of an HTTP failure is demisto-sdk's parse_error_response: the
# HTTP reason phrase alone, except for Bad Request and Forbidden, which give
# the body's error text instead. These are the phrases of 502, 503 and 504,
# which a gateway in front of the tenant answers when the tenant has not
# answered it in time - as when an install is still running behind it.
# nginx words 504 as "Gateway Time-out", the reason phrase older HTTP texts gave.
GATEWAY_REASONS = ("Bad Gateway", "Service Unavailable", "Gateway Timeout", "Gateway Time-out")

# A connection that closed or stalled mid-request reaches the ERROR cell as
# the exception's own text, which names one of these.
CONNECTION_DROP_MARKERS = ("RemoteDisconnected", "Connection aborted", "Read timed out")

# How each of those reads in words, for the finding: the cell itself is a
# Python repr, "('Connection aborted.', RemoteDisconnected('Remote end ...'))".
CONNECTION_DROP_WORDS = (
    ("RemoteDisconnected", "closed without an answer"),
    ("Connection reset", "reset"),
    ("Read timed out", "no answer in time"),
)

# The tenant's refusal while another install holds its cluster lock, passed
# through as the body's error text: "can't aquire cluster lock, state must be
# 'Idle' but it's 'Installing'". Matched on these two parts only, so that a
# corrected spelling of "acquire" still matches.
CLUSTER_LOCK_MARKERS = ("cluster lock", "Installing")

# What parse_error_response appends, on a line of its own, to the error text
# of any refusal whose JSON body carries status 403 (upload/tools.py).
SDK_FORBIDDEN_HINT = "Try checking your API key configuration."

# The tenant's refusal when its dry run of the install fails, passed through
# as the body's error text: "Dry Run failed for pack installation, got error
# (38002)". Seen on 2026-11-24 while no cluster lock was held; the same content,
# from the same commit, installed later that day. No public reference explains
# the code, so the finding quotes it and claims no cause. Named only where
# that whole phrase is followed by a bare code (DRY_RUN_ERROR_CODE), not on
# "Dry Run failed" alone nor on the phrase followed by anything else: a dry
# run refused for a cause the tenant names is not this, and "upload once more"
# would be the wrong advice, so it is left as demisto-sdk reported it.
DRY_RUN_FAILED_MARKER = "Dry Run failed for pack installation"

# The tenant's code in that text, "got error (38002)", read only where it
# follows the phrase, so another code elsewhere in the cell is never quoted.
# A failed dry run is named only when this matches.
DRY_RUN_ERROR_CODE = re.compile(
    r"Dry Run failed for pack installation,? got error \((\d+)\)", re.IGNORECASE
)

# demisto-sdk's upload asks the tenant for its version (GET /about) before it
# uploads anything, and when that fails ends with this line and nothing else
# (uploader.py upload). After spellbook's own check of the same call has
# passed, that means the tenant stopped answering in between.
SDK_CONNECT_FAILED = (
    "Could not connect to the server. Try checking your connection configurations."
)

# The ERROR cell of a 401 on the upload: parse_error_response gives the bare
# reason phrase for any status but Bad Request and Forbidden. upload's check
# has read the tenant's version with the same key by then, so the key can
# read but may not be allowed to install.
SDK_UNAUTHORIZED = "Unauthorized"

# The kinds after which upload reads the tenant's installed version once, for
# information: an interrupted upload may still be installing, and the install
# holding the lock came from an earlier upload, which may have installed this
# version. A failed dry run is the tenant's answer that this upload installed
# nothing, so a version it lists is an earlier install's, and is not read.
INSTALLED_READ_KINDS = ("interrupted", "locked")


def failed_upload_errors(output: str) -> dict[str, str]:
    """Read the FAILED UPLOADS table from demisto-sdk's upload output.

    Args:
        output: The SDK's console output, colour codes and all.

    Returns:
        Each failed item's NAME mapped to its ERROR cell, the lines of a
        multi-line cell joined by spaces. Empty when there is no table, as
        when the SDK died before printing its summary, and when the table's
        columns are not the ones this reads.
    """
    from .sdk_console import ANSI_ESCAPE_PATTERN

    # Split on line breaks only: str.splitlines also breaks at U+2028 and
    # other separators a tenant's error text can hold, which cut a cell short.
    lines = [
        ANSI_ESCAPE_PATTERN.sub("", line).strip()
        for line in re.split(r"\r\n|\n|\r", output)
    ]
    starts = [i for i, line in enumerate(lines) if line == SDK_FAILED_UPLOADS_HEADER]
    if not starts:
        return {}

    rows, cells = [], None
    for line in lines[starts[-1] + 1:]:
        if line.startswith("│"):
            inner = line[1:-1] if line.endswith("│") else line[1:]
            parts = inner.split("│")
            # Only the last column is free text that could hold the divider.
            fields = parts[:2] + ["│".join(parts[2:])]
            if cells is None:
                cells = [[] for _ in SDK_FAILED_UPLOADS_COLUMNS]
            for column, text in zip(cells, fields):
                if text.strip():
                    column.append(text.strip())
        elif line and line[0] in "╒╞├╘":
            if cells is not None:
                rows.append([" ".join(column) for column in cells])
                cells = None
            if line[0] == "╘":
                break
        else:
            break
    if cells is not None:
        rows.append([" ".join(column) for column in cells])

    if not rows or rows[0] != SDK_FAILED_UPLOADS_COLUMNS:
        return {}
    return {row[0]: row[2] for row in rows[1:]}


def classify_upload_failure(error: str) -> str | None:
    """Name the kind of failure an ERROR cell records, when upload explains it.

    Args:
        error: The ERROR cell of the pack's FAILED UPLOADS row.

    Returns:
        "locked" when the tenant refused the upload because another install
        holds its cluster lock, "dry_run_failed" when it refused the upload
        because its dry run of the install failed with a bare error code,
        "interrupted" when a gateway answered for the tenant or the
        connection dropped, and None for anything else, which keeps
        demisto-sdk's own report unexplained. The dry run is read after the
        lock and before the rest: it is the tenant's own answer, so no text
        of it is an interruption, and one that names a cause rather than a
        code is left unexplained. "unauthorized" is a 401 on the upload
        itself, after upload's check read the tenant's version with the same
        credentials.
    """
    text = " ".join(error.split())
    folded = text.casefold()
    if all(marker.casefold() in folded for marker in CLUSTER_LOCK_MARKERS):
        return "locked"
    if DRY_RUN_FAILED_MARKER.casefold() in folded:
        return "dry_run_failed" if DRY_RUN_ERROR_CODE.search(text) else None
    if folded == SDK_UNAUTHORIZED.casefold():
        return "unauthorized"
    if folded in {reason.casefold() for reason in GATEWAY_REASONS}:
        return "interrupted"
    if any(marker in text for marker in CONNECTION_DROP_MARKERS):
        return "interrupted"
    return None


def describe_upload_failure(
    kind: str, error: str, pack_name: str, version: str | None
) -> ValidationIssue:
    """Turn a classified upload failure into a finding that says what to do.

    An interrupted or locked upload tempts an immediate second upload, and
    neither is helped by one: an interrupted upload may still be installing,
    and a refused one met an install that is. A failed dry run is the
    tenant's refusal with a bare code; the same content has been seen to
    install on a later attempt, so the finding names no cause and advises one
    more upload once no install is in progress.

    Args:
        kind: What classify_upload_failure returned: "locked",
            "dry_run_failed", "unauthorized" or "interrupted".
        error: The ERROR cell it was read from, quoted in the message.
        pack_name: The pack's folder name.
        version: The pack's currentVersion, or None when unknown.
    """
    cause = _scrub(" ".join(error.split()))
    expected = f"version {version}" if version else "the version you uploaded"
    if kind == "unauthorized":
        return ValidationIssue(
            rule_name="upload_not_permitted",
            severity="error",
            file_path=pack_name,
            message=(
                f"the tenant refused the upload ({cause}), though upload's check "
                f"read its version with the same key moments before"
            ),
            consequence=(
                "nothing from this upload was installed; the key can read but "
                "may not be allowed to install content"
            ),
            remediation=(
                "give the API key a role that may install content packs, such as "
                "Instance Administrator, on the console's API Keys page, or use "
                "a key that has one; then upload again"
            ),
        )
    if kind == "dry_run_failed":
        code = DRY_RUN_ERROR_CODE.search(cause)
        with_code = f" with error {code.group(1)}" if code else ""
        return ValidationIssue(
            rule_name="upload_dry_run_failed",
            severity="error",
            file_path=pack_name,
            message=(
                f"the tenant refused the upload{with_code} when its dry run of "
                f"the install failed: {cause}"
            ),
            consequence=(
                "nothing from this upload was installed; the same unchanged "
                "content has been seen to install on a later attempt, so this "
                "can be a passing state of the tenant rather than a defect in "
                "the pack"
            ),
            remediation=(
                "confirm in the console that the tenant shows no install in "
                "progress, then upload once more; if it fails the same way "
                "again, treat it as the tenant refusing this content and look "
                "at what changed in the pack since its last good install"
            ),
        )
    if kind == "locked":
        # A refusal whose body carries status 403 gets demisto-sdk's generic
        # API key hint appended; quoted here it read as a bad key.
        cause = cause.removesuffix(SDK_FORBIDDEN_HINT).rstrip()
        return ValidationIssue(
            rule_name="upload_tenant_busy",
            severity="error",
            file_path=pack_name,
            message=f"the tenant refused the upload because it is busy installing: {cause}",
            consequence=(
                "nothing from this upload was installed; the install that holds "
                "the tenant came from an earlier upload, of this pack or another, "
                "and every upload sent while it runs is refused the same way"
            ),
            remediation=(
                "do not re-upload yet: wait until the tenant has finished "
                "installing and is Idle again, check the pack's installed version "
                f"in the console, and upload again only if it is not {expected} "
                "or the pack has changed since the earlier upload"
            ),
        )
    if cause.casefold() in {reason.casefold() for reason in GATEWAY_REASONS}:
        message = (
            f"a gateway answered '{cause}' in the tenant's place, so whether "
            f"the pack installs is unknown"
        )
    else:
        # The cell is the exception's repr; said in words where it is known.
        how = next(
            (words for marker, words in CONNECTION_DROP_WORDS if marker in cause),
            None,
        )
        message = (
            f"the connection to the tenant dropped during the upload "
            f"({how}), so whether the pack installs is unknown" if how else
            f"the connection to the tenant dropped during the upload, so "
            f"whether the pack installs is unknown: {cause}"
        )
    return ValidationIssue(
        rule_name="upload_interrupted",
        severity="error",
        file_path=pack_name,
        message=message,
        consequence=(
            "the tenant may have received the pack and still be installing it, "
            "or may not; an upload sent while an install runs is refused with a "
            "cluster lock, and one sent after it installs the pack again"
        ),
        remediation=(
            "do not re-upload straight away: check the pack's installed version "
            "in the console, wait until no install is in progress, and upload "
            f"again only if the tenant does not show {expected}"
        ),
    )


def describe_page_refusal(output: str, pack_name: str) -> ValidationIssue | None:
    """Name demisto-sdk's crash on an upload refused with a page, not JSON.

    A firewall, proxy or gateway in front of the tenant that refuses the
    upload answers with its own page, usually HTML. demisto-sdk json-decodes
    the body of every Bad Request or Forbidden answer and dies on it, so the
    page's words reached the console only inside an exception's repr, under
    about 95 lines of traceback, and nothing said what had happened. The
    traceback stays in the log (sdk_console.SDK_EXPLAINED_CRASHES).

    Args:
        output: The SDK's console output, colour codes and all.
        pack_name: The pack's folder name.

    Returns:
        The finding when output ends in that crash, else None.
    """
    from .sdk_console import ANSI_ESCAPE_PATTERN, SDK_PAGE_REFUSAL_CRASH

    plain = ANSI_ESCAPE_PATTERN.sub("", output).rstrip()
    if not SDK_PAGE_REFUSAL_CRASH.search(plain):
        return None
    status = re.search(r"ApiException: \((\d+)\)\s*\nReason: ([^\n]*)", plain)
    answered = (
        f"HTTP {status.group(1)} {status.group(2).strip()}".rstrip() if status
        else "an HTTP error"
    )
    # The page itself, from the decode error's repr of it: one line, whatever
    # the page's own line breaks.
    body = ""
    quoted = re.search(r"JSONDecodeError: input: (.*), error: [^\n]*\Z", plain)
    if quoted:
        try:
            body = ast.literal_eval(quoted.group(1))
        except (ValueError, SyntaxError):
            body = ""
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        if not isinstance(body, str):
            body = ""
    page = re.search(r"<\s*(?:!doctype|html|head|body|title|h1)\b", body, re.IGNORECASE)
    words = re.sub(r"(?is)<(head|script|style)\b.*?</\1\s*>", " ", body)
    words = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", words)).split())
    if status:
        # A page usually repeats its status as a heading.
        words = words.removeprefix(f"{status.group(1)} {status.group(2).strip()}").strip()
    words = _scrub(words)
    return ValidationIssue(
        rule_name="upload_refused_by_page",
        severity="error",
        file_path=pack_name,
        message=(
            f"the upload was refused with {answered} and "
            f"{'an HTML page' if page else 'an answer that is not JSON'}, not the "
            f"tenant's API answer" + (f": {words}" if words else "")
        ),
        consequence=(
            "a firewall, proxy or gateway between you and the tenant answers "
            "this way, so the upload most likely never reached the tenant; "
            "demisto-sdk cannot read such an answer and stops with a traceback"
        ),
        remediation=(
            "check for a firewall or proxy between you and the tenant that "
            "refuses the upload, then upload again"
        ),
    )


def describe_sdk_connect_failure(output: str, pack_name: str) -> ValidationIssue | None:
    """Name demisto-sdk's own connection failure after spellbook's check passed.

    upload's check makes the same first call demisto-sdk makes, so when the
    SDK's fails moments later the tenant stopped answering in between. The
    user saw "[OK] Tenant: reachable" followed by the SDK's bare "Could not
    connect to the server", and nothing from spellbook.

    Args:
        output: The SDK's console output, colour codes and all.
        pack_name: The pack's folder name.

    Returns:
        The finding when output holds the SDK's connection failure, else None.
    """
    from .sdk_console import ANSI_ESCAPE_PATTERN

    if SDK_CONNECT_FAILED not in ANSI_ESCAPE_PATTERN.sub("", output):
        return None
    return ValidationIssue(
        rule_name="upload_tenant_unreachable",
        severity="error",
        file_path=pack_name,
        message=(
            "demisto-sdk could not reach the tenant moments after spellbook's "
            "check did"
        ),
        consequence=(
            "nothing was uploaded: demisto-sdk asks the tenant for its version "
            "first and stops when it gets no answer; the tenant may be "
            "restarting or briefly overloaded"
        ),
        remediation=(
            "upload again in a minute; if the tenant cannot be reached then, "
            "upload's own check names the cause before demisto-sdk runs"
        ),
    )


def installed_pack_version(
    pack_id: str, insecure: bool = False
) -> tuple[str | None, str | None]:
    """Read once which version of a pack the tenant lists as installed.

    For information after an upload that ended without a clear answer, never
    as its outcome: whether the tenant lists a version while its install is
    still running, or keeps listing it after the install fails, is not
    known.

    Args:
        pack_id: The pack's id, which is its folder name, not its display name.
        insecure: Skip certificate verification, as upload --insecure does.

    Returns:
        (version, None) when the tenant lists the pack, ("", None) when it
        lists the pack without a version, (None, None) when it does not list
        it, and (None, why) when the list could not be read.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _installed_pack_version(pack_id, insecure)


def _installed_pack_version(pack_id: str, insecure: bool) -> tuple[str | None, str | None]:
    """installed_pack_version's body, run with warnings silenced."""
    try:
        client, target = _single_attempt_client(insecure)
    except ImportError:
        return None, "demisto_client is not available"
    except Exception:
        return None, "the API client cannot be configured from these settings"
    try:
        body, _status, _headers = client.generic_request(
            "/contentpacks/metadata/installed", "GET",
            response_type="object", _request_timeout=PROBE_TIMEOUT,
        )
    except Exception as exc:
        return None, describe_connection_failure(exc, target).message
    if not isinstance(body, list):
        return None, "the tenant did not answer with a list of packs"
    for pack in body:
        if isinstance(pack, dict) and pack.get("id") == pack_id:
            version = pack.get("currentVersion")
            # The list was read, so this is not a failure to read it.
            return (str(version) if version else ""), None
    return None, None
