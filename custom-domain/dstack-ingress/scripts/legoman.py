#!/usr/bin/env python3
"""Certificate management for the tls-alpn-01 path, backed by lego.

certbot is not usable here. Its standalone plugin is HTTP-01 only, the
maintainers declined to add tls-alpn-01 (certbot/certbot#6724), and the acme
library dropped the challenge entirely in 4.2.0 -- the last release carrying
`acme.standalone.TLSALPN01Server` is 4.1.1, where it is already marked
deprecated. Building on that would mean pinning both `certbot` and `acme` to a
deleted, unmaintained API inside a component whose whole job is TLS.

lego implements tls-alpn-01 as a first-class challenge and ships as a single
static binary. It binds a loopback address (`--tls.address`); haproxy forwards
only `acme-tls/1` ClientHellos there, so issuance never disturbs serving
traffic.

Targets the lego 5.x CLI, which differs from 4.x in ways that matter here:
`renew` folded into `run --renew-days`, `--tls.port` became `--tls.address`,
flags moved from global to per-command, and the account document renamed
`registration.uri` to `registration.accountURL`. 5.x also added
`accounts register`, which lets us create the account -- and therefore know its
URI -- before the first certificate exists, so the CAA record can be printed
with `accounturi` up front.

dns-01 also runs here: native lego providers, or `--dns exec` with EXEC_MODE=RAW
when DELEGATION_ZONE is set. --key-type is always passed (lego 5.9+ defaults
to EC384).
"""

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import acme_account
import deterministic_key
from acme_common import (
    EXIT_ACME_TRANSIENT,
    EXIT_CHANGED,
    EXIT_TRANSIENT,
    EXIT_UNCHANGED,
    classify_acme_error,
    clear_domain_failure,
    directory_supports_profile,
    needs_shortlived_replacement,
    parse_acme_profile,
    redact,
    safe_domain_key,
    update_fallback_marker,
    write_domain_failure,
)

LEGO_BIN = os.environ.get("LEGO_BIN", "/usr/local/bin/lego")
LEGO_PATH = os.environ.get("LEGO_PATH", "/etc/letsencrypt/lego")
ACME_PROD = "https://acme-v02.api.letsencrypt.org/directory"
ACME_STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"
# lego's account directory name when there is no email.
NO_EMAIL_ACCOUNT = "noemail@example.com"

# Exit codes: 0 changed, 2 nothing to do, 1/10/11/12 failed.
EXIT_ERROR = EXIT_TRANSIENT

RUN_TIMEOUT = 600
REGISTER_TIMEOUT = 120


def acme_server() -> str:
    # Same override as certman.py, for local test servers such as Pebble.
    custom = os.environ.get("ACME_DIRECTORY_URL", "").strip()
    if custom:
        return custom
    # CERTBOT_STAGING is the historical name and still works, but there is no
    # certbot on this path: the ACME client here is lego.
    staging = os.environ.get("ACME_STAGING") or os.environ.get("CERTBOT_STAGING", "false")
    return ACME_STAGING if staging == "true" else ACME_PROD


def server_dir() -> str:
    """lego namespaces account storage by the CA host (plus port, if any)."""
    parsed = urlparse(acme_server())
    host = parsed.hostname or "acme"
    return f"{host}_{parsed.port}" if parsed.port else host


def account_file(email: str) -> str:
    """The account `lego run` uses: lego keys accounts by server and email, with
    a placeholder of its own when there is no email.

    Any other account in the directory -- one for a previous ACME_EMAIL, say --
    is not the one issuing, so publishing it would name the wrong account.
    """
    return os.path.join(LEGO_PATH, "accounts", server_dir(),
                        email or NO_EMAIL_ACCOUNT, "account.json")


def account_uri(email: str) -> Optional[str]:
    path = account_file(email)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"Warning: cannot read lego account file {path}: {exc}", file=sys.stderr)
        return None
    registration = data.get("registration") or {}
    # lego 5.x renamed this from "uri"; accept both so a directory written by an
    # older binary still resolves.
    return registration.get("accountURL") or registration.get("uri")


def cert_paths(domain: str) -> Tuple[str, str]:
    base = os.path.join(LEGO_PATH, "certificates", domain)
    return f"{base}.crt", f"{base}.key"


def certificate_exists(domain: str) -> bool:
    crt, key = cert_paths(domain)
    return os.path.isfile(crt) and os.path.isfile(key)


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def issuing_origin(domain: str) -> Optional[str]:
    """The CA the current certificate came from, by the URL lego recorded."""
    path = os.path.join(LEGO_PATH, "certificates", f"{domain}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            url = json.load(fh).get("certUrl")
    except (OSError, ValueError, AttributeError):
        return None
    return _origin(url) if url else None


def _renewed_marker(domain: str) -> str:
    return os.path.join(LEGO_PATH, f".renewed-{domain}")


def key_type() -> str:
    """lego --key-type. Always passed: v5.9.0 defaulted to EC384."""
    return "EC256" if deterministic_key.tls_key_type() == "P-256" else "EC384"


def apply_dns_credentials() -> None:
    """Copy ingress credential names to the ones lego's providers read."""
    mapping = (
        ("CLOUDFLARE_API_TOKEN", "CF_DNS_API_TOKEN"),
        ("LINODE_API_TOKEN", "LINODE_TOKEN"),
        ("NAMECHEAP_USERNAME", "NAMECHEAP_API_USER"),
        ("AWS_ROLE_ARN", "AWS_ASSUME_ROLE_ARN"),
    )
    for src, dst in mapping:
        value = os.environ.get(src)
        if value and dst not in os.environ:
            os.environ[dst] = value


def _dns_flags() -> List[str]:
    if os.environ.get("DELEGATION_ZONE", "").strip():
        os.environ["EXEC_MODE"] = "RAW"
        os.environ.setdefault("EXEC_PATH", "/scripts/acme-dns-alias-hook.sh")
        return ["--dns", "exec"]
    provider = (os.environ.get("DNS_PROVIDER") or "").lower()
    names = {
        "cloudflare": "cloudflare",
        "route53": "route53",
        "linode": "linode",
        "namecheap": "namecheap",
    }
    if provider not in names:
        raise ValueError(f"unsupported DNS_PROVIDER for lego: {provider!r}")
    return ["--dns", names[provider]]


def _account_key_type() -> str:
    """ACME account key stays P-256; TLS_KEY_TYPE only applies to certificates."""
    return "EC256"


def _account_flags(email: str) -> List[str]:
    flags = ["--path", LEGO_PATH, "--server", acme_server()]
    # The ACME contact address is optional (RFC 8555 §7.3), and Let's Encrypt
    # stopped sending expiry notifications in 2025, so it buys little. It is
    # also published: the account document is served as evidence, so an address
    # set here becomes public. Omit it unless the operator wants it.
    if email:
        flags += ["--email", email]
    return flags


def _common_flags(email: str) -> List[str]:
    # register and run need --accept-tos. accounts recover does not accept it.
    return _account_flags(email) + ["--accept-tos"]


def _run(cmd: List[str], timeout: int = RUN_TIMEOUT, stdin: str = "") -> Tuple[int, str]:
    masked = [
        arg if not (i > 0 and cmd[i - 1] in ("--email", "-m")) else "<email>"
        for i, arg in enumerate(cmd)
    ]
    print(f"Executing: {' '.join(masked)}", flush=True)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, input=stdin or None
        )
    except subprocess.TimeoutExpired:
        print(f"lego timed out after {timeout}s", file=sys.stderr)
        return 124, ""
    output = (result.stdout or "") + (result.stderr or "")
    for line in output.strip().splitlines():
        print(f"  lego| {redact(line)}", flush=True)
    return result.returncode, output


def _profile_flags(server_url: str) -> List[str]:
    profile, required = parse_acme_profile()
    if not profile:
        return []
    if not required and directory_supports_profile(server_url, profile) is False:
        print(
            f"Warning: ACME server {server_url} does not advertise profile {profile!r}; "
            f"falling back to CA default",
            file=sys.stderr,
            flush=True,
        )
        return []
    return ["--profile", profile]


def _fallback_marker_path(domain: str) -> str:
    return os.path.join(LEGO_PATH, f".profile-fallback-{safe_domain_key(domain)}")


def certbot_lineage_domain(name: str) -> str:
    if name.startswith("_wildcard."):
        return "*." + name[len("_wildcard."):]
    return name


def import_certbot_lineages(live_dir: str = "/etc/letsencrypt/live") -> int:
    """Copy certbot live certs into lego's store so the first pass is a renewal."""
    if not os.path.isdir(live_dir):
        return 0
    try:
        names = os.listdir(live_dir)
    except OSError:
        return 0
    imported = 0
    os.makedirs(os.path.join(LEGO_PATH, "certificates"), exist_ok=True)
    for name in names:
        src_crt = os.path.join(live_dir, name, "fullchain.pem")
        src_key = os.path.join(live_dir, name, "privkey.pem")
        if not (os.path.isfile(src_crt) and os.path.isfile(src_key)):
            continue
        domain = certbot_lineage_domain(name)
        dst_crt, dst_key = cert_paths(domain)
        if os.path.isfile(dst_crt) and os.path.isfile(dst_key):
            continue
        shutil.copyfile(src_crt, dst_crt)
        shutil.copyfile(src_key, dst_key)
        os.chmod(dst_key, 0o600)
        print(f"Imported certbot lineage {name} -> {domain}")
        imported += 1
    return imported


def import_certbot_account(email: str) -> bool:
    """Recover a certbot account key into lego so CAA accounturi stays valid."""
    if os.path.isfile(account_file(email)):
        return False
    parsed = urlparse(acme_server())
    pattern = os.path.join(
        "/etc/letsencrypt/accounts",
        parsed.netloc + parsed.path,
        "*",
        "private_key.json",
    )
    try:
        matches = sorted(glob.glob(pattern))
    except OSError:
        return False
    if not matches:
        return False
    try:
        with open(matches[0], encoding="utf-8") as fh:
            jwk = json.load(fh)
        pem_path = os.path.join(LEGO_PATH, ".imported-certbot-account.key")
        deterministic_key.write_file(pem_path, acme_account.pem_from_jwk(jwk))
    except (OSError, ValueError, KeyError) as exc:
        print(f"Warning: could not import certbot account: {exc}", file=sys.stderr)
        return False
    recover_flags = _account_flags(email)
    if not email:
        recover_flags += ["--account-id", NO_EMAIL_ACCOUNT]
    code, _ = _run(
        [LEGO_BIN, "accounts", "recover"] + recover_flags + ["--private-key", pem_path, "--key-type", _account_key_type()],
        timeout=REGISTER_TIMEOUT,
        stdin="y\n",
    )
    return code == 0 and os.path.isfile(account_file(email))


def register(email: str) -> int:
    """Create the ACME account without issuing anything."""
    import_certbot_lineages()
    if acme_account.enabled():
        return _register_derived(email)
    if import_certbot_account(email):
        print("Imported certbot ACME account into lego")
        return EXIT_CHANGED
    if os.path.isfile(account_file(email)):
        print("ACME account already exists")
        return EXIT_UNCHANGED

    print("Registering ACME account")
    code, output = _run(
        [LEGO_BIN, "accounts", "register"]
        + _common_flags(email)
        + ["--key-type", _account_key_type()],
        timeout=REGISTER_TIMEOUT,
    )
    if code == 0 and os.path.isfile(account_file(email)):
        print("✓ ACME account registered")
        return EXIT_CHANGED
    print(f"✗ ACME account registration failed (exit code {code})", file=sys.stderr)
    if code == 124:
        return EXIT_ACME_TRANSIENT
    err_code, _, _ = classify_acme_error(output)
    return err_code


def _register_derived(email: str) -> int:
    """Register the app-derived key, then import it into lego.

    lego's `accounts register` generates a random key, which would give each
    replica its own account. We register with ACME ourselves and then
    `accounts recover` writes lego's files from that key.
    """
    print("Registering ACME account")
    try:
        key = acme_account.account_key()
        acme_account.new_account(acme_server(), key, email)
        pem = os.path.join(LEGO_PATH, ".derived-account.key")
        deterministic_key.write_file(pem, deterministic_key.key_pem(key))
    except subprocess.CalledProcessError as exc:
        print(f"✗ ACME account key derivation failed: {exc}", file=sys.stderr)
        return EXIT_TRANSIENT
    except Exception as exc:
        print(f"✗ ACME account registration failed: {exc}", file=sys.stderr)
        return classify_acme_error(str(exc))[0]
    recover_flags = _account_flags(email)
    if not email:
        recover_flags += ["--account-id", NO_EMAIL_ACCOUNT]
    try:
        code, output = _run(
            [LEGO_BIN, "accounts", "recover"]
            + recover_flags
            + ["--private-key", pem, "--key-type", _account_key_type()],
            timeout=REGISTER_TIMEOUT,
            stdin="y\n",
        )
    finally:
        try:
            os.remove(pem)
        except OSError:
            pass
    if code == 0 and os.path.isfile(account_file(email)):
        print("✓ ACME account registered")
        return EXIT_CHANGED
    print(f"✗ ACME account registration failed (exit code {code})", file=sys.stderr)
    if code == 124:
        return EXIT_ACME_TRANSIENT
    err_code, _, _ = classify_acme_error(output)
    return err_code


def _challenge_flags() -> List[str]:
    if os.environ.get("CHALLENGE_TYPE", "tls-alpn-01") == "dns-01":
        apply_dns_credentials()
        return _dns_flags()
    address = os.environ.get("TLSALPN_ADDRESS", "127.0.0.1")
    port = os.environ.get("TLSALPN_PORT", "9443")
    return ["--tls", "--tls.address", f"{address}:{port}"]


def run_cert(domain: str, email: str) -> int:
    """`lego run` both obtains and renews, deciding by remaining lifetime."""
    challenge = os.environ.get("CHALLENGE_TYPE", "tls-alpn-01")
    if challenge == "dns-01":
        import_certbot_lineages()
    if challenge == "tls-alpn-01" and domain.startswith("*."):
        print(
            f"Error: cannot issue a wildcard certificate for {domain} with tls-alpn-01. "
            f"RFC 8737 forbids it; use CHALLENGE_TYPE=dns-01 for wildcards.",
            file=sys.stderr,
        )
        return EXIT_ERROR

    # Let lego decide whether a renewal is due: it consults the CA's ARI
    # endpoint (RFC 9773) as well as the local window, and the CA can ask for
    # early renewal during an incident. Deciding here from notAfter would
    # override that.
    #
    # We only need to know whether it acted, and lego says so itself:
    # --deploy-hook runs "in cases where a certificate is successfully
    # created/renewed" and stays silent otherwise. That beats inferring it --
    # matching log text is not stable (4.x wrote "no renewal", 5.x writes
    # "Skip renewal"), and the exit code is 0 either way.
    marker = _renewed_marker(domain)
    if os.path.exists(marker):
        os.remove(marker)

    crt, key_file = cert_paths(domain)
    key = None
    target = ["--domains", domain]
    force: List[str] = []
    if deterministic_key.enabled():
        # With --csr lego renews on its usual schedule but never rewrites the
        # .key file, so it is kept in step below.
        key = deterministic_key.private_key(domain)
        base = os.path.join(LEGO_PATH, "deterministic", domain)
        deterministic_key.write_file(f"{base}.csr", deterministic_key.csr_pem(key, domain))
        deterministic_key.write_file(f"{base}.key", deterministic_key.key_pem(key))
        target = ["--csr", f"{base}.csr", "--private-key", f"{base}.key"]
        if certificate_exists(domain) and not deterministic_key.cert_matches(crt, key):
            print(f"Certificate for {domain} does not carry the derived key, re-issuing")
            force = ["--renew-force"]

    # The certificate volume outlives the configuration. After a switch of CA,
    # lego would keep the old CA's certificate until it is due, and then fail:
    # its ARI request names a certificate the new CA never issued.
    server_url = acme_server()
    origin = issuing_origin(domain)
    if certificate_exists(domain) and origin and origin != _origin(server_url):
        print(f"Certificate for {domain} came from {origin}, replacing it from {server_url}")
        force = ["--renew-force", "--ari-disable"]

    profile, required = parse_acme_profile()
    fallback_marker = _fallback_marker_path(domain)
    if certificate_exists(domain) and needs_shortlived_replacement(
        crt, profile, required, server_url, fallback_marker
    ):
        print(
            f"Certificate for {domain} has >10d lifetime; replacing immediately "
            f"under ACME_PROFILE={os.environ.get('ACME_PROFILE', '')}"
        )
        if "--renew-force" not in force:
            force.append("--renew-force")

    cmd = (
        [LEGO_BIN, "run"]
        + _common_flags(email)
        + ["--key-type", key_type()]
        + target
        + force
        + _profile_flags(server_url)
        + _challenge_flags()
        + ["--deploy-hook", f"touch {marker}"]
        # lego otherwise sleeps up to 8 minutes before a due renewal, most of
        # RUN_TIMEOUT.
        + ["--no-random-sleep"]
    )
    renew_days = os.environ.get("RENEW_DAYS_BEFORE", "")
    if renew_days:
        cmd += ["--renew-days", renew_days]

    print(
        f"{'Renewing' if certificate_exists(domain) else 'Obtaining'} "
        f"certificate for {domain} via {challenge}"
    )
    code, output = _run(cmd)
    if code != 0:
        print(f"✗ lego failed for {domain} (exit code {code})", file=sys.stderr)
        if code == 124:
            write_domain_failure(domain, EXIT_ACME_TRANSIENT, f"lego timed out after {RUN_TIMEOUT}s")
            return EXIT_ACME_TRANSIENT
        err_code, reason, retry_after = classify_acme_error(output)
        write_domain_failure(domain, err_code, reason, retry_after)
        return err_code
    if not certificate_exists(domain):
        msg = f"lego reported success but no certificate for {domain}"
        print(f"✗ {msg}", file=sys.stderr)
        write_domain_failure(domain, EXIT_ERROR, msg)
        return EXIT_ERROR

    clear_domain_failure(domain)
    update_fallback_marker(crt, profile, required, fallback_marker)

    key_rewritten = False
    if key is not None:
        if not deterministic_key.cert_matches(crt, key):
            print(f"✗ Certificate for {domain} does not carry the derived key", file=sys.stderr)
            return EXIT_ERROR
        pem = deterministic_key.key_pem(key)
        with open(key_file, "rb") as fh:
            key_rewritten = fh.read() != pem
        if key_rewritten:
            deterministic_key.write_file(key_file, pem)

    renewed = os.path.exists(marker)
    if renewed:
        os.remove(marker)
    if not renewed and not key_rewritten:
        print(f"Certificate for {domain} is still current; nothing to do")
        return EXIT_UNCHANGED

    print(f"✓ Certificate ready for {domain}")
    return EXIT_CHANGED


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=["obtain", "renew", "auto", "register", "account-uri", "account-file",
                 "cert-path"],
    )
    parser.add_argument("--domain", help="Domain name")
    parser.add_argument("--email", help="Email for ACME registration")
    args = parser.parse_args()

    email = args.email or os.environ.get("ACME_EMAIL") or os.environ.get("CERTBOT_EMAIL", "")

    if args.action == "account-uri":
        uri = account_uri(email)
        if not uri:
            return EXIT_ERROR
        print(uri)
        return EXIT_CHANGED

    if args.action == "account-file":
        path = account_file(email)
        if not os.path.isfile(path):
            print(f"Error: lego account file not found at {path}", file=sys.stderr)
            return EXIT_ERROR
        print(path)
        return EXIT_CHANGED

    if args.action == "cert-path":
        if not args.domain:
            print("Error: --domain is required", file=sys.stderr)
            return EXIT_ERROR
        crt, key = cert_paths(args.domain)
        print(f"{crt} {key}")
        return EXIT_CHANGED

    if not os.path.isfile(LEGO_BIN):
        print(f"Error: lego binary not found at {LEGO_BIN}", file=sys.stderr)
        return EXIT_ERROR

    os.makedirs(LEGO_PATH, exist_ok=True)

    if args.action == "register":
        code = register(email)
        # "already registered" is success for callers that just need it to exist.
        return EXIT_CHANGED if code == EXIT_UNCHANGED else code

    if not args.domain:
        print("Error: --domain is required", file=sys.stderr)
        return EXIT_ERROR

    # obtain / renew / auto all map onto `lego run`, which decides for itself.
    return run_cert(args.domain, email)


if __name__ == "__main__":
    sys.exit(main())
