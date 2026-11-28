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
content has been seen to install on a later attempt. The failure stays a
failure.
"""

import functools
import json
import os
import re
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
            noise = "a line break"
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            noise = "surrounding quotes"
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
            remediation=(
                "remove them; note that `docker run --env-file` keeps quotes "
                "literally, so write KEY=value with none"
            ),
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
                remediation=f"swap them: {_key_fix(key_var, auth_var)}",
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
            remediation=_key_fix(key_var, auth_var),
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
            remediation=_key_fix(key_var, auth_var),
        ))
    return issues


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Follow urllib3's .reason and Python's cause/context links."""
    chain, current = [], exc
    while current is not None and current not in chain:
        chain.append(current)
        reason = getattr(current, "reason", None)
        current = (
            reason if isinstance(reason, BaseException)
            else current.__cause__ or current.__context__
        )
    return chain


def _scrub(text: str) -> str:
    """Drop user:password@ from any URL in an error message, and trim it."""
    return re.sub(r"//[^/\s@]+@", "//***@", text)[:200]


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

    def issue(rule, message, consequence, remediation):
        return ValidationIssue(
            rule_name=rule, severity="error", file_path="DEMISTO_BASE_URL",
            message=message, consequence=consequence, remediation=remediation,
        )

    status = getattr(exc, "status", None)
    if isinstance(status, int) and status:
        reason = getattr(exc, "reason", "") or ""
        answered = f"HTTP {status} {reason}".rstrip()
        if status in (401, 403, 404) and not auth_var:
            return issue(
                "tenant_auth_id_missing",
                f"the tenant refused the request ({answered}), and no auth "
                f"ID is set",
                "nothing can be uploaded",
                "Cortex Platform and XSIAM tenants need the key's numeric ID: "
                "set XSIAM_AUTH_ID; an XSOAR server needs none, so there "
                f"check {key_var}",
            )
        if status in (401, 403):
            overridden = (
                "; DEMISTO_API_KEY_ID is the one sent - it overrides "
                "XSIAM_AUTH_ID"
                if auth_var == "DEMISTO_API_KEY_ID" and environ.get("XSIAM_AUTH_ID")
                else ""
            )
            return issue(
                "tenant_auth_rejected",
                f"the tenant rejected the credentials ({answered})",
                "nothing can be uploaded; demisto-sdk reports this only as "
                "'Could not connect to the server'",
                f"{_key_fix(key_var, auth_var)}; check they are not swapped, "
                f"that the key has not expired, and that it has the Instance "
                f"Administrator role{overridden}",
            )
        if status == 404:
            return issue(
                "tenant_wrong_url",
                f"nothing answers the Cortex API at {target} (HTTP 404)",
                "nothing can be uploaded",
                "use the API URL, https://api-<tenant>..., not the console "
                "URL, with no path after the host",
            )
        return issue(
            "tenant_http_error",
            f"the tenant answered {answered}",
            "nothing can be uploaded",
            "retry; if it persists, check the tenant's status in the console",
        )

    chain = _exception_chain(exc)
    names = [type(e).__name__ for e in chain]
    detail = _scrub(str(chain[-1]))

    proxy_errors = [e for e in chain if type(e).__name__ == "ProxyError"]
    if proxy_errors:
        # urllib3 raises ProxyError only for the connection to the proxy, so
        # anything beneath it - a DNS or TLS failure - is the proxy's.
        proxy_var = "HTTPS_PROXY" if target.lower().startswith("https") else "HTTP_PROXY"
        proxy_url = environ.get(proxy_var) or ""
        proxy_host = urlparse(proxy_url).hostname or proxy_var
        said = _scrub(str(proxy_errors[0].args[0] if proxy_errors[0].args else proxy_errors[0]))
        if "NameResolutionError" in names or "gaierror" in names:
            message = f"could not resolve the proxy host {proxy_host} ({proxy_var})"
        elif "only use HTTP" in said or any("SSL" in n for n in names):
            message = (
                f"{proxy_var} is https://, but the proxy {proxy_host} speaks "
                f"plain HTTP"
            )
        else:
            message = f"could not connect to the proxy {proxy_host} ({proxy_var}): {detail}"
        return issue(
            "tenant_proxy_failed",
            message,
            "the tenant cannot be reached through it",
            f"correct {proxy_var} - a plain HTTP proxy is written http://host:port "
            f"even for https traffic - or unset it if the tenant is reachable "
            f"directly (NO_PROXY is not honoured); its name may resolve only "
            f"over VPN DNS, and it must be passed into the container with -e",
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
                or "CERTIFICATE_VERIFY_FAILED" in detail):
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
            f"the TLS handshake with {host} failed: {detail}",
            "the connection is refused before any request is made",
            "DEMISTO_BASE_URL must be the https:// API URL on its TLS port; a "
            "wrong port or a plain-HTTP endpoint gives this",
        )
    if any("Timeout" in n or n == "timeout" for n in names):
        return issue(
            "tenant_timeout",
            f"{host} did not answer within {PROBE_TIMEOUT[0]}s to connect "
            f"or {PROBE_TIMEOUT[1]}s to respond",
            "the tenant cannot be reached",
            "check firewall and proxy settings; inside Docker, pass "
            "HTTPS_PROXY with -e if your network needs one",
        )
    return issue(
        "tenant_unreachable",
        f"could not connect to {host}: {names[-1]}: {detail}",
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


def probe_tenant(insecure: bool = False) -> tuple[str | None, ValidationIssue | None]:
    """Make the call demisto-sdk's upload makes first, and explain a failure.

    Returns (server version, None) on success, (None, finding) on failure,
    and (None, None) when demisto_client is unavailable to make the call.
    """
    try:
        client, target = _single_attempt_client(insecure)
    except ImportError:
        return None, None
    except Exception as exc:
        # Raised before any connection, from the environment alone. Its text
        # is not shown: it can quote DEMISTO_HTTP_HEADERS, tokens included.
        return None, ValidationIssue(
            rule_name="tenant_client_config_invalid",
            severity="error",
            file_path="environment",
            message=(
                f"the API client cannot be configured from the environment "
                f"({type(exc).__name__})"
            ),
            consequence=(
                "demisto-sdk fails the same way before contacting the tenant"
            ),
            remediation=(
                "check DEMISTO_BASE_URL, DEMISTO_HTTP_HEADERS "
                "(header1=value1,header2=value2), DEMISTO_CONNECTION_POOL_MAXSIZE "
                "(a number) and the credential variables; the error text is not "
                "shown because it can contain a header value"
            ),
        )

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
            message=f"{target} answered, but not with a Cortex server version",
            consequence=(
                "demisto-sdk treats this as no connection and uploads nothing"
            ),
            remediation=(
                "use the API URL, https://api-<tenant>..., not the console "
                "URL, with no path after the host"
            ),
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

# The tenant's refusal while another install holds its cluster lock, passed
# through as the body's error text: "can't aquire cluster lock, state must be
# 'Idle' but it's 'Installing'". Matched on these two parts only, so that a
# corrected spelling of "acquire" still matches.
CLUSTER_LOCK_MARKERS = ("cluster lock", "Installing")

# The tenant's refusal when its dry run of the install fails, passed through
# as the body's error text: "Dry Run failed for pack installation, got error
# (38002)". Seen on 2026-11-24 while no cluster lock was held; the same content,
# from the same commit, installed later that day. No public reference explains
# the code, so the finding quotes it and claims no cause. Matched on that whole
# phrase, not on "Dry Run failed" alone: a dry run refused for a cause the
# tenant names is not this, and "upload once more" would be the wrong advice.
DRY_RUN_FAILED_MARKER = "Dry Run failed for pack installation"

# The tenant's code in that text, "got error (38002)", read only where it
# follows the phrase, so another code elsewhere in the cell is never quoted.
DRY_RUN_ERROR_CODE = re.compile(
    r"Dry Run failed for pack installation,? got error \((\d+)\)", re.IGNORECASE
)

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
        because its dry run of the install failed, "interrupted" when a
        gateway answered for the tenant or the connection dropped, and None
        for anything else, which keeps demisto-sdk's own report unexplained.
        The dry run is read after the lock and before the rest: it is the
        tenant's own answer, so no text of it is an interruption.
    """
    text = " ".join(error.split())
    folded = text.casefold()
    if all(marker.casefold() in folded for marker in CLUSTER_LOCK_MARKERS):
        return "locked"
    if DRY_RUN_FAILED_MARKER.casefold() in folded:
        return "dry_run_failed"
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
            "dry_run_failed" or "interrupted".
        error: The ERROR cell it was read from, quoted in the message.
        pack_name: The pack's folder name.
        version: The pack's currentVersion, or None when unknown.
    """
    cause = _scrub(" ".join(error.split()))
    expected = f"version {version}" if version else "the version you uploaded"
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
        message = (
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
        (version, None) when the tenant lists the pack, (None, None) when it
        does not, and (None, why) when the list could not be read.
    """
    try:
        client, target = _single_attempt_client(insecure)
    except ImportError:
        return None, "demisto_client is not available"
    except Exception as exc:
        return None, f"the API client cannot be configured ({type(exc).__name__})"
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
            if not version:
                return None, "the tenant lists the pack without a version"
            return str(version), None
    return None, None
