#!/usr/bin/env python3

import argparse
import contextlib
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from importlib import metadata
from typing import List, Optional, Tuple
from urllib.parse import urlparse

from cryptography import x509

# Add script directory to path to import dns_providers and acme_common
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import acme_account  # noqa: E402
import deterministic_key  # noqa: E402
from acme_common import (  # noqa: E402
    EXIT_ACME_TRANSIENT,
    EXIT_CONFIG_ERROR,
    EXIT_TRANSIENT,
    classify_acme_error,
    clear_domain_failure,
    needs_shortlived_replacement,
    parse_acme_profile,
    redact,
    safe_domain_key,
    update_fallback_marker,
    write_domain_failure,
)

LETSENCRYPT_DIR = "/etc/letsencrypt"


def renewal_due(cert: x509.Certificate, now: datetime) -> bool:
    """certbot's renewal thresholds, for certificates it does not manage.

    RENEW_DAYS_BEFORE if set, otherwise two thirds into the lifetime (half for
    lifetimes under ten days).
    """
    not_before, not_after = cert.not_valid_before_utc, cert.not_valid_after_utc
    days = os.environ.get("RENEW_DAYS_BEFORE", "").strip()
    if days.isdigit() and int(days) > 0:
        return now >= not_after - timedelta(days=int(days))
    lifetime = not_after - not_before
    return now >= not_before + (lifetime / 2 if lifetime < timedelta(days=10) else lifetime * 2 / 3)


def _cert_names(path: str) -> Optional[List[str]]:
    """The DNS names a certificate file is for, or None if it cannot be read."""
    try:
        with open(path, "rb") as fh:
            cert = x509.load_pem_x509_certificate(fh.read())
        return cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    except (OSError, ValueError, x509.ExtensionNotFound):
        return None


def staging_enabled() -> bool:
    """Whether to use Let's Encrypt staging.

    entrypoint.sh normalises the two names, but certman.py is also runnable on
    its own, so accept both here as well. ACME_STAGING wins: the setting is
    about the ACME server, not about certbot.
    """
    value = os.environ.get("ACME_STAGING") or os.environ.get("CERTBOT_STAGING", "false")
    return value == "true"


ACME_PROD = "https://acme-v02.api.letsencrypt.org/directory"
ACME_STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"


def acme_server() -> str:
    """The ACME directory to use. ACME_DIRECTORY_URL allows local test servers
    (for example Pebble) without changing the production/staging defaults."""
    return (os.environ.get("ACME_DIRECTORY_URL", "").strip()
            or (ACME_STAGING if staging_enabled() else ACME_PROD))


def account_file() -> Optional[str]:
    """certbot's account for acme_server(), stored under the directory URL's
    host and path."""
    parsed = urlparse(acme_server())
    base = os.path.join(LETSENCRYPT_DIR, "accounts", parsed.netloc + parsed.path)
    if acme_account.enabled():
        try:
            key = acme_account.account_key()
            derived = os.path.join(
                base, acme_account.certbot_account_id(key), "regr.json"
            )
            if os.path.isfile(derived):
                return derived
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
            pass
    matches = sorted(glob.glob(os.path.join(base, "*", "regr.json")))
    return matches[0] if matches else None


# Time a certbot run needs on top of the DNS propagation wait: ACME round
# trips, plugin setup, the cleanup hook, and certbot's own bookkeeping.
CERTBOT_TIMEOUT_HEADROOM = 180

# Never allow less than the cap this replaced. route53 declares no propagation
# wait at all, so sizing purely from the wait would cut its budget from 300s to
# 180s and fail renewals that used to fit. The sizing exists to raise the cap
# where a provider needs more, not to lower it anywhere.
CERTBOT_TIMEOUT_FLOOR = 300


class CertManager:
    """Certificate management using DNS provider infrastructure."""

    def __init__(self, provider_type: Optional[str] = None):
        """Initialize cert manager with DNS provider."""
        # Imported here: the provider SDKs take most of a second to load, and
        # cert-dir, which dns01.sh runs for every certificate path, does not
        # need them.
        from dns_providers import DNSProviderFactory
        self.provider_type = provider_type or DNSProviderFactory._detect_provider_type()
        self.provider = DNSProviderFactory.create_provider(self.provider_type)

    def install_plugin(self) -> bool:
        """Install certbot plugin for the current provider."""
        if not self.provider.CERTBOT_PACKAGE:
            print(f"No certbot package defined for {self.provider_type}")
            return False

        try:
            self._ensure_certbot_in_env()
            __import__(self.provider.CERTBOT_PLUGIN_MODULE)
            print(f"Plugin {self.provider.CERTBOT_PACKAGE} is available")
            return True
        except (ImportError, RuntimeError) as exc:
            print(f"Required certbot dependency is missing from the measured image: {exc}", file=sys.stderr)
            return False

    def _ensure_certbot_in_env(self) -> None:
        """Ensure certbot is installed in the current Python environment."""

        # Try to import certbot to check if it's installed
        try:
            import certbot
            print(f"✓ Certbot module available in current environment")
            return
        except ImportError as exc:
            raise RuntimeError("certbot is missing from the measured image") from exc

    def _get_certbot_command(self) -> List[str]:
        """Get the correct certbot command that uses the same Python environment."""

        # Always use certbot from the same Python environment
        python_dir = os.path.dirname(sys.executable)
        venv_certbot = os.path.join(python_dir, "certbot")

        if os.path.exists(venv_certbot):
            cmd = [venv_certbot]
            print(f"Using certbot from virtual environment: {venv_certbot}")
            return cmd

        # If certbot doesn't exist in venv, this is an error condition
        raise RuntimeError(
            f"Certbot not found in virtual environment: {venv_certbot}. "
            f"This indicates the environment setup failed. "
            f"Python executable: {sys.executable}"
        )

    def _debug_plugin_registration(self) -> None:
        """Debug why plugin is not being registered by certbot."""
        try:
            print("=== Plugin Registration Debug ===")

            # Show which certbot we're using
            certbot_cmd = self._get_certbot_command()
            print(f"Using certbot: {' '.join(certbot_cmd)}")

            # Check entry points
            try:
                entry_points = list(metadata.entry_points(group='certbot.plugins'))
                print(f"Found {len(entry_points)} certbot plugins:")
                for ep in entry_points:
                    print(f"  - {ep.name}: {ep.value}")

                # Look specifically for our plugin
                plugin_eps = [ep for ep in entry_points if ep.name ==
                              self.provider.CERTBOT_PLUGIN]
                if plugin_eps:
                    print(
                        f"✓ Found {self.provider.CERTBOT_PLUGIN} entry point: {plugin_eps[0]}")
                else:
                    print(
                        f"✗ {self.provider.CERTBOT_PLUGIN} entry point not found")
            except Exception as ep_error:
                print(f"Entry point check failed: {ep_error}")

            # Check if certbot can import the plugin module
            try:
                imported_module = __import__(
                    self.provider.CERTBOT_PLUGIN_MODULE)
                print(f"✓ Plugin module can be imported")

                # Check if it has the right class
                if hasattr(imported_module, 'Authenticator'):
                    print(f"✓ Authenticator class found")
                else:
                    print(f"✗ Authenticator class not found")
            except Exception as import_error:
                print(f"✗ Plugin module import failed: {import_error}")

            print("=== End Debug ===")
        except Exception as debug_error:
            print(f"Debug failed: {debug_error}")

    def setup_credentials(self) -> bool:
        """Setup credentials file for certbot using provider implementation."""
        result = self.provider.setup_certbot_credentials()
        if not result:
            print(f"Failed to setup credentials file for {self.provider_type}")
        return result

    def _profile_cli_args(self) -> List[str]:
        profile, required = parse_acme_profile()
        if not profile:
            return []
        flag = "--required-profile" if required else "--preferred-profile"
        return [flag, profile]

    def _fallback_marker_path(self, domain: str) -> str:
        return os.path.join(LETSENCRYPT_DIR, f".profile-fallback-{safe_domain_key(domain)}")

    def _account_cli_args(self) -> List[str]:
        """Pin certbot to the derived account when several dirs exist."""
        if not acme_account.enabled():
            return []
        path = account_file()
        if not path:
            return []
        return ["--account", os.path.basename(os.path.dirname(path))]

    def _build_certbot_command(self, action: str, domain: str, email: str,
                               extra_args: Tuple[str, ...] = ()) -> List[str]:
        """Build certbot command using provider configuration."""
        certbot_cmd = self._get_certbot_command()

        # Challenge-delegation mode: when DELEGATION_ZONE is set, answer the
        # DNS-01 challenge in a delegated zone via a manual hook instead of the
        # provider's certbot plugin, so our DNS token never needs access to the
        # served domain's own zone. See scripts/acme-dns-alias-hook.sh.
        if os.environ.get("DELEGATION_ZONE", "").strip():
            hook = "/scripts/acme-dns-alias-hook.sh"
            base_cmd = certbot_cmd + [action, "--non-interactive", "-v"]
            if action == "certonly":
                base_cmd.extend([
                    "--manual",
                    "--preferred-challenges=dns",
                    f"--manual-auth-hook={hook} auth",
                    f"--manual-cleanup-hook={hook} cleanup",
                    "--agree-tos", "--no-eff-email",
                ])
                base_cmd.extend(self._account_cli_args())
                # Same optional-contact handling as the plugin path below.
                if email:
                    base_cmd.extend(["--email", email])
                else:
                    base_cmd.append("--register-unsafely-without-email")
                base_cmd.extend(extra_args)
                base_cmd.extend(self._profile_cli_args())
                base_cmd.extend(["-d", domain])
            # For `renew`, certbot reuses the authenticator + hooks saved in the
            # renewal config from the initial `certonly`, so we don't re-specify
            # them here (and must not fall back to the DNS plugin).
            if "--csr" not in extra_args:
                base_cmd.extend(["--cert-name", self._lineage_name(domain)])
            if action == "renew":
                base_cmd.append("--no-random-sleep-on-renew")
            # Explicit on `renew` too: certbot would otherwise take the server
            # saved in the lineage, whatever the configuration says now.
            base_cmd.extend(["--server", acme_server()])
            masked = [a if not (i > 0 and base_cmd[i - 1] == "--email") else "<email>"
                      for i, a in enumerate(base_cmd)]
            print(f"Executing (challenge-delegation): {' '.join(masked)}")
            return base_cmd

        plugin = self.provider.CERTBOT_PLUGIN
        if not plugin:
            raise ValueError(
                f"No certbot plugin configured for {self.provider_type}")

        # Use Python module execution to ensure same environment
        base_cmd = certbot_cmd + [action, "-a",
                                  plugin, "--non-interactive", "-v"]

        # Add credentials file if configured
        if self.provider.CERTBOT_CREDENTIALS_FILE:
            credentials_file = os.path.expanduser(
                self.provider.CERTBOT_CREDENTIALS_FILE)
            if os.path.exists(credentials_file):
                base_cmd.extend([f"--{plugin}-credentials={credentials_file}"])
            else:
                raise ValueError(
                    f"Credentials file does not exist: {credentials_file}")

        if action == "certonly":
            base_cmd.extend(extra_args)
            base_cmd.extend(self._profile_cli_args())
            base_cmd.extend(self._account_cli_args())
            base_cmd.extend(["--agree-tos", "--no-eff-email"])
            # The ACME contact address is optional (RFC 8555 section 7.3), and
            # it is published: the account document is served as attestation
            # evidence, so an address set here is readable by anyone who
            # fetches it. certbot will not simply omit the flag, so ask for a
            # contactless account explicitly. Its "unsafely" naming predates
            # Let's Encrypt dropping expiry notification mail in 2025.
            if email:
                base_cmd.extend(["--email", email])
            else:
                base_cmd.append("--register-unsafely-without-email")
            base_cmd.extend(["-d", domain])
        if "--csr" not in extra_args:
            # Without this, `certbot renew` renews *every* lineage in
            # /etc/letsencrypt/renewal. run_pass calls this once per domain, so
            # N domains meant N passes over all N lineages, and the result was
            # then reported against whichever domain happened to ask. On
            # `certonly` it picks the lineage (see _lineage_name); --csr
            # issues outside any lineage.
            base_cmd.extend(["--cert-name", self._lineage_name(domain)])
        if action == "renew":
            # Without a TTY, certbot also sleeps up to 8 minutes before a due
            # renewal, which overruns _certbot_timeout and gets the run killed.
            base_cmd.append("--no-random-sleep-on-renew")
        base_cmd.extend(["--server", acme_server()])

        if getattr(self.provider, 'CERTBOT_PROPAGATION_SECONDS'):
            propagation_seconds = self.provider.CERTBOT_PROPAGATION_SECONDS
            propagation_param = f"--dns-{self.provider_type}-propagation-seconds={propagation_seconds}"
            base_cmd.extend([propagation_param])

        # Log command with masked email for debugging
        masked_cmd = [arg if not (i > 0 and base_cmd[i-1] == "--email") else "<email>"
                      for i, arg in enumerate(base_cmd)]
        print(f"Executing: {' '.join(masked_cmd)}")

        return base_cmd

    def obtain_certificate(self, domain: str, email: str, replace: bool = False) -> bool:
        """Obtain a new certificate for the domain.

        replace: re-issue even though the current certificate is not due.
        """
        print(f"Obtaining certificate for {domain} using {self.provider_type}")

        self.last_error_code = EXIT_TRANSIENT

        # Ensure plugin is installed
        if not self.install_plugin():
            msg = f"Failed to install plugin for {self.provider_type}"
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_CONFIG_ERROR
            write_domain_failure(domain, EXIT_CONFIG_ERROR, msg)
            return False

        # Validate credentials before proceeding
        if not self.provider.validate_credentials():
            msg = f"Failed to validate credentials for {self.provider_type}"
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_CONFIG_ERROR
            write_domain_failure(domain, EXIT_CONFIG_ERROR, msg)
            return False

        # Setup credentials file
        if not self.setup_credentials():
            msg = f"Failed to setup credentials for {self.provider_type}"
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_CONFIG_ERROR
            write_domain_failure(domain, EXIT_CONFIG_ERROR, msg)
            return False

        key = None
        extra_args: Tuple[str, ...] = ()
        if deterministic_key.enabled():
            key = deterministic_key.private_key(domain)
            # certbot refuses to overwrite an explicit --cert-path, so issue
            # into a fresh directory and move the result into place.
            root = os.path.dirname(self.cert_dir(domain))
            os.makedirs(root, exist_ok=True)
            staging = tempfile.mkdtemp(dir=root, prefix=".issue-")
            csr = os.path.join(staging, "request.csr")
            deterministic_key.write_file(csr, deterministic_key.csr_pem(key, domain))
            extra_args = ("--csr", csr) + tuple(
                arg for name in ("cert", "chain", "fullchain")
                for arg in (f"--{name}-path", os.path.join(staging, f"{name}.pem")))
        elif replace:
            # certbot keeps a lineage that is not yet due, and refuses to
            # replace a trusted certificate with a staging one.
            extra_args = ("--force-renewal", "--break-my-certs")

        cmd = self._build_certbot_command("certonly", domain, email, extra_args)
        timeout = self._certbot_timeout()

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout)

            if result.returncode == 0:
                if key is not None and not self._install_deterministic(domain, staging, key):
                    self.last_error_code = EXIT_TRANSIENT
                    write_domain_failure(
                        domain, EXIT_TRANSIENT,
                        f"Certificate issued for {domain} does not carry the derived key",
                    )
                    return False
                clear_domain_failure(domain)
                profile, required = parse_acme_profile()
                fullchain = os.path.join(self.cert_dir(domain), "fullchain.pem")
                update_fallback_marker(
                    fullchain, profile, required, self._fallback_marker_path(domain)
                )
                print(f"✓ Certificate obtained successfully for {domain}")
                return True
            else:
                print(
                    f"✗ Certificate obtaining failed (exit code: {result.returncode})")

                # Check for specific error patterns
                error_output = result.stderr.strip() if result.stderr else ""
                stdout_output = result.stdout.strip() if result.stdout else ""

                if "unrecognized arguments" in error_output:
                    print(f"Plugin arguments not recognized by certbot")
                    print(f"This suggests the plugin is not properly registered")
                elif "DNS problem" in error_output or "DNS problem" in stdout_output:
                    print(f"DNS validation failed - check domain configuration")
                elif "Rate limited" in error_output or "Rate limited" in stdout_output:
                    print(f"Rate limited by Let's Encrypt")

                if error_output:
                    print(f"stderr: {redact(error_output)}")
                if stdout_output:
                    print(f"stdout: {redact(stdout_output)}")

                code, reason, retry_after = classify_acme_error(
                    f"{error_output}\n{stdout_output}"
                )
                self.last_error_code = code
                write_domain_failure(domain, code, reason, retry_after)
                return False

        except subprocess.TimeoutExpired:
            msg = f"Certbot command timed out after {timeout} seconds"
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_ACME_TRANSIENT
            write_domain_failure(domain, EXIT_ACME_TRANSIENT, msg)
            return False
        except Exception as e:
            msg = f"Error running certbot: {redact(str(e))}"
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_TRANSIENT
            write_domain_failure(domain, EXIT_TRANSIENT, msg)
            return False
        finally:
            if key is not None:
                shutil.rmtree(staging, ignore_errors=True)

    def _install_deterministic(self, domain: str, staging: str, key) -> bool:
        if not deterministic_key.cert_matches(os.path.join(staging, "cert.pem"), key):
            print(f"✗ Certificate issued for {domain} does not carry the derived key",
                  file=sys.stderr)
            return False
        target = self.cert_dir(domain)
        deterministic_key.write_file(os.path.join(target, "privkey.pem"),
                                     deterministic_key.key_pem(key))
        for name in ("cert.pem", "chain.pem", "fullchain.pem"):
            os.replace(os.path.join(staging, name), os.path.join(target, name))
        deterministic_key.write_file(os.path.join(target, "server"), acme_server().encode())
        return True

    def _clear_legacy_live(self, domain: str) -> None:
        """Clear the plain files 2.4-2.6 wrote into live/ for derived keys.

        certbot only links files into live/, so plain ones there come from the
        old `--csr` issuance, which nothing renews and which blocks certbot from
        creating the lineage. With the flag on they move to the deterministic
        directory, which keeps them served until the next pass re-issues them if
        they do not carry this domain's derived key. certbot's failed attempts
        to create the lineage over them left an empty renewal config, which
        would push the next lineage to <name>-0001.
        """
        base = domain[2:] if domain.startswith("*.") else domain
        conf = os.path.join(LETSENCRYPT_DIR, "renewal", f"{base}.conf")
        if os.path.isfile(conf) and os.path.getsize(conf) == 0:
            os.remove(conf)
        live = os.path.join(LETSENCRYPT_DIR, "live", base)
        privkey = os.path.join(live, "privkey.pem")
        if not os.path.isfile(privkey) or os.path.islink(privkey):
            return
        target = self.cert_dir(domain)
        if deterministic_key.enabled() and not os.path.exists(target):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(live, target)
        else:
            shutil.rmtree(live)

    def _deterministic_renewal_due(self, domain: str) -> bool:
        fullchain = os.path.join(self.cert_dir(domain), "fullchain.pem")
        if not deterministic_key.cert_matches(fullchain, deterministic_key.private_key(domain)):
            print(f"Certificate for {domain} does not carry the derived key, re-issuing")
            return True
        with open(fullchain, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
        return renewal_due(cert, datetime.now(timezone.utc))

    def renew_certificate(self, domain: str, email: str = "") -> Tuple[bool, bool]:
        """Renew certificates.

        Returns:
            (success, renewed): success status and whether renewal was actually performed
        """
        self.last_error_code = EXIT_TRANSIENT
        if deterministic_key.enabled():
            if not self._deterministic_renewal_due(domain):
                print(f"Certificate for {domain} is not due for renewal")
                clear_domain_failure(domain)
                return True, False
            success = self.obtain_certificate(domain, email)
            return success, success

        print(f"Renewing certificate using {self.provider_type}")

        # Ensure plugin is installed
        if not self.install_plugin():
            msg = "Failed to install plugin for renewal"
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_CONFIG_ERROR
            write_domain_failure(domain, EXIT_CONFIG_ERROR, msg)
            return False, False

        self.apply_renewal_window(domain)
        self.apply_acme_profile(domain)
        cmd = self._build_certbot_command("renew", domain, "")
        timeout = self._certbot_timeout()

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout)

            stdout_output = result.stdout.strip() if result.stdout else ""
            error_output = result.stderr.strip() if result.stderr else ""

            if result.returncode == 0:
                clear_domain_failure(domain)
                # Check if certbot actually renewed anything
                if "No renewals were attempted" in stdout_output:
                    print("No certificates need renewal")
                    return True, False
                profile, required = parse_acme_profile()
                fullchain = os.path.join(self.cert_dir(domain), "fullchain.pem")
                update_fallback_marker(
                    fullchain, profile, required, self._fallback_marker_path(domain)
                )
                print(f"✓ Certificate renewal completed")
                return True, True
            else:
                print(
                    f"✗ Certificate renewal failed (exit code: {result.returncode})")

                # Check for specific error patterns
                if "unrecognized arguments" in error_output:
                    print(f"Plugin arguments not recognized by certbot")
                elif "No renewals were attempted" in stdout_output:
                    print(f"No certificates need renewal")
                    clear_domain_failure(domain)
                    return True, False  # Success but no renewal needed
                elif "DNS problem" in error_output or "DNS problem" in stdout_output:
                    print(f"DNS validation failed during renewal")

                if error_output:
                    print(f"stderr: {redact(error_output)}")
                if stdout_output:
                    print(f"stdout: {redact(stdout_output)}")

                code, reason, retry_after = classify_acme_error(
                    f"{error_output}\n{stdout_output}"
                )
                self.last_error_code = code
                write_domain_failure(domain, code, reason, retry_after)
                return False, False

        except subprocess.TimeoutExpired:
            msg = (
                f"Certbot renew for {domain} timed out after {timeout} seconds. "
                f"If this provider needs a longer DNS propagation wait, raise "
                f"CERTBOT_TIMEOUT."
            )
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_ACME_TRANSIENT
            write_domain_failure(domain, EXIT_ACME_TRANSIENT, msg)
            return False, False
        except Exception as e:
            msg = f"Error running certbot: {redact(str(e))}"
            print(msg, file=sys.stderr)
            self.last_error_code = EXIT_TRANSIENT
            write_domain_failure(domain, EXIT_TRANSIENT, msg)
            return False, False

    @classmethod
    def cert_dir(cls, domain: str) -> str:
        """Where the certificate served for domain lives."""
        if not deterministic_key.enabled():
            return cls._live_dir(domain)
        # certbot cannot keep a lineage for a key it did not generate, so
        # certificates for derived keys live apart from its lineages, and
        # certman.py renews them itself. A wildcard's is apart from its base
        # domain's, which may be served too.
        name = f"_wildcard.{domain[2:]}" if domain.startswith("*.") else domain
        return os.path.join(LETSENCRYPT_DIR, "deterministic", name)

    def certificate_exists(self, domain: str) -> bool:
        """Check if certificate already exists for domain."""
        return os.path.isfile(os.path.join(self.cert_dir(domain), "fullchain.pem"))

    @staticmethod
    def _lineage_name(domain: str) -> str:
        """The lineage holding exactly this domain, else the name to create.

        Left to itself certbot named a wildcard's lineage after the bare name,
        the same as the base domain's, so with both in DOMAINS one became
        <name>-0001. Existing lineages are therefore found by content. A new
        wildcard lineage is _wildcard.<name>: an underscore cannot appear in a
        certificate host name, so it never collides with a domain.
        """
        base = domain[2:] if domain.startswith("*.") else domain
        new = f"_wildcard.{base}" if domain.startswith("*.") else domain
        renewal = os.path.join(LETSENCRYPT_DIR, "renewal")
        pattern = re.compile(rf"(_wildcard\.)?{re.escape(base)}(-\d{{4}})?")
        existing = sorted(os.path.basename(p)[:-len(".conf")]
                          for p in glob.glob(os.path.join(renewal, "*.conf")))
        for name in [new] + [n for n in existing if pattern.fullmatch(n)]:
            if _cert_names(os.path.join(LETSENCRYPT_DIR, "live", name, "cert.pem")) == [domain]:
                return name
        name, n = new, 0
        while name in existing:
            n += 1
            name = f"{new}-{n:04d}"
        return name

    @classmethod
    def _live_dir(cls, domain: str) -> str:
        return os.path.join(LETSENCRYPT_DIR, "live", cls._lineage_name(domain))

    def _renewal_conf_path(self, domain: str) -> str:
        """Where certbot keeps this lineage's renewal config."""
        return os.path.join(LETSENCRYPT_DIR, "renewal", f"{self._lineage_name(domain)}.conf")

    def _issuing_server(self, domain: str) -> Optional[str]:
        """The ACME server the current certificate came from."""
        try:
            if deterministic_key.enabled():
                with open(os.path.join(self.cert_dir(domain), "server"),
                          encoding="utf-8") as fh:
                    return fh.read().strip()
            with open(self._renewal_conf_path(domain), encoding="utf-8") as fh:
                for line in fh:
                    match = re.match(r"\s*server\s*=\s*(\S+)", line)
                    if match:
                        return match.group(1)
        except OSError as err:
            print(f"Warning: unable to read issuing server for {domain}: {err}", file=sys.stderr)
        return None

    def _certbot_timeout(self) -> int:
        """How long one certbot run may take.

        The dominant term is the DNS propagation wait, which the plugin -- or,
        under delegation, the auth hook -- sleeps through inside the process.
        A single fixed cap cannot fit every provider: linode's own default
        propagation is 300s, so a 300s cap could never be met and dns-01 on
        linode timed out every time, on issuance as well as renewal.

        Size the cap from the wait instead, and let a deployment override it.
        Never below CERTBOT_TIMEOUT_FLOOR: a provider that declares no
        propagation wait (route53) still spends time on ACME round trips, and
        this change should not shorten anyone's budget. An explicit
        CERTBOT_TIMEOUT is taken literally -- that one is the operator's call.
        """
        override = os.environ.get("CERTBOT_TIMEOUT", "").strip()
        if override.isdigit() and int(override) > 0:
            return int(override)

        if os.environ.get("DELEGATION_ZONE", "").strip():
            # Kept in step with acme-dns-alias-hook.sh, which does the sleeping.
            wait = os.environ.get("DELEGATION_PROPAGATION_SECONDS", "").strip()
            propagation = int(wait) if wait.isdigit() else 120
        else:
            propagation = getattr(
                self.provider, "CERTBOT_PROPAGATION_SECONDS", None) or 0

        return max(CERTBOT_TIMEOUT_FLOOR, propagation + CERTBOT_TIMEOUT_HEADROOM)

    def apply_renewal_window(self, domain: str) -> None:
        """Make RENEW_DAYS_BEFORE mean the same thing here as it does for lego.

        lego takes the renewal window as a flag (`--renew-days`). certbot has no
        equivalent: it reads `renew_before_expiry` out of the lineage's renewal
        config, so the setting has to be written there before `certbot renew`
        runs. Without this the variable is silently tls-alpn-01 only, which also
        left the dns-01 renewal branch with no way to be exercised on demand.

        Unsetting it has to remove the setting again, not merely stop writing
        it: the lineage config lives in the certificate volume and outlives the
        container, so a value written once would otherwise be permanent, and
        the documented way to leave the renewal window -- unset the variable --
        would do nothing while the certificate stayed permanently due.

        This assumes the container owns the lineage config: clearing removes
        any active renew_before_expiry, including one a human put there, since
        nothing distinguishes the two. That holds for the volume this image
        manages. Mounting a certbot directory maintained elsewhere is out of
        scope -- set RENEW_DAYS_BEFORE to the value you want in that case,
        rather than leaving it unset and expecting the file to be left alone.
        """
        # entrypoint.sh has already rejected anything but a positive integer.
        days = os.environ.get("RENEW_DAYS_BEFORE", "").strip()

        path = self._renewal_conf_path(domain)
        if not os.path.isfile(path):
            # No lineage yet: the first issuance has not happened, and certbot
            # writes this file itself. Nothing to do.
            return

        setting = f"renew_before_expiry = {days} days" if days else None
        try:
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError as exc:
            print(f"Warning: cannot read {path}: {exc}", file=sys.stderr)
            return

        out, replaced, removed = [], False, False
        for line in lines:
            # The key ships commented out, so match both forms when writing.
            # When clearing, drop only the active setting: the commented
            # template is certbot's own and carries no value.
            active = re.match(r"\s*renew_before_expiry\s*=", line)
            if setting is not None and re.match(
                r"\s*#?\s*renew_before_expiry\s*=", line
            ):
                if not replaced:
                    out.append(setting)
                    replaced = True
                continue
            if setting is None and active:
                removed = True
                continue
            out.append(line)

        if setting is not None and not replaced:
            # Must land before the first section header; the key is top-level.
            insert_at = next(
                (i for i, line in enumerate(out) if line.strip().startswith("[")),
                len(out),
            )
            out.insert(insert_at, setting)
            replaced = True

        if out == lines:
            # Nothing to do: already correct, or already absent. Rewriting the
            # file every pass would only add noise and a chance to corrupt it.
            return

        # Write through a temporary file and rename over the original. Opening
        # the live config with "w" truncates it before anything is written, so
        # a crash or a full disk mid-write would leave certbot with a truncated
        # lineage config -- and a lineage certbot cannot parse is one it cannot
        # renew. os.replace is atomic, so a reader sees the old file or the new
        # one, never a half-written one.
        tmp = f"{path}.dstack-tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(out) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            print(f"Warning: cannot write {path}: {exc}", file=sys.stderr)
            try:
                os.unlink(tmp)
            except OSError as cleanup_exc:
                print(
                    f"Warning: cleanup failed for temporary file {tmp}: {cleanup_exc}",
                    file=sys.stderr,
                )
            return

        if removed:
            print(
                f"Renewal window for {domain} cleared; "
                f"certbot's default applies again"
            )
            return
        print(f"Renewal window for {domain} set to {days} days before expiry")

    def apply_acme_profile(self, domain: str) -> None:
        """Persist or clear required_profile / preferred_profile in [renewalparams]."""
        profile, required = parse_acme_profile()
        path = self._renewal_conf_path(domain)
        if not os.path.isfile(path):
            return

        try:
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError as exc:
            print(f"Warning: cannot read {path}: {exc}", file=sys.stderr)
            return

        desired_key = "required_profile" if required else "preferred_profile"
        desired_line = f"{desired_key} = {profile}" if profile else None

        out: List[str] = []
        in_renewalparams = False
        inserted = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("["):
                if in_renewalparams and desired_line and not inserted:
                    out.append(desired_line)
                    inserted = True
                in_renewalparams = stripped == "[renewalparams]"
                out.append(line)
                continue
            if in_renewalparams and re.match(
                r"\s*(required_profile|preferred_profile)\s*=", line
            ):
                continue
            out.append(line)

        if desired_line and not inserted:
            if not in_renewalparams:
                out.append("[renewalparams]")
            out.append(desired_line)

        if out == lines:
            return

        tmp = f"{path}.dstack-tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(out) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            print(f"Warning: cannot write {path}: {exc}", file=sys.stderr)
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            return

        if desired_line:
            print(f"ACME profile for {domain} set to {desired_line}")
        else:
            print(f"ACME profile for {domain} cleared; CA default applies")

    def register_account(self, email: str) -> bool:
        """Create the ACME account without issuing, so the CAA can name it
        before the first order."""
        self.last_error_code = EXIT_TRANSIENT
        if acme_account.enabled():
            try:
                key = acme_account.account_key()
                acme_account.ensure_certbot_account(
                    LETSENCRYPT_DIR,
                    acme_server(),
                    key,
                    email,
                    renewal_dir=os.path.join(LETSENCRYPT_DIR, "renewal"),
                )
            except subprocess.CalledProcessError as exc:
                print(f"ACME account key derivation failed: {exc}", file=sys.stderr)
                return False
            except Exception as exc:
                err = str(exc)
                print(
                    f"ACME account registration failed: {redact(err)}",
                    file=sys.stderr,
                )
                self.last_error_code, _, _ = classify_acme_error(err)
                return False
            print(f"✓ ACME account registered with {acme_server()}")
            return True
        cmd = self._get_certbot_command() + [
            "register", "--non-interactive", "--agree-tos", "--no-eff-email",
            "--server", acme_server()]
        # Contactless unless an address is given; see _build_certbot_command.
        cmd += ["--email", email] if email else ["--register-unsafely-without-email"]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            print("ACME account registration timed out", file=sys.stderr)
            self.last_error_code = EXIT_ACME_TRANSIENT
            return False
        if result.returncode != 0 or not self.acme_account_exists():
            err = f"{result.stderr or ''}\n{result.stdout or ''}"
            print(f"ACME account registration failed: {redact(result.stderr.strip())}", file=sys.stderr)
            self.last_error_code, _, _ = classify_acme_error(err)
            return False
        print(f"✓ ACME account registered with {acme_server()}")
        return True

    def _lineage_account_current(self, domain: str) -> bool:
        """Whether `certbot renew` would find the account the lineage names.

        certbot renews with the account recorded in the lineage and fails once
        that one is gone, and register_account runs before every pass, so
        "an account exists" no longer tells. Deterministic certificates are
        issued outside any lineage, with whatever account is current. A
        lineage that records no account is left to certbot rather than
        replaced on every pass.
        """
        current = account_file()
        if current is None:
            return False
        if deterministic_key.enabled():
            return True
        recorded = None
        try:
            with open(self._renewal_conf_path(domain), encoding="utf-8") as fh:
                for line in fh:
                    match = re.match(r"\s*account\s*=\s*(\S+)", line)
                    if match:
                        recorded = match.group(1)
        except OSError:
            pass
        return recorded is None or recorded == os.path.basename(os.path.dirname(current))

    def acme_account_exists(self) -> bool:
        """Check if an ACME account exists for the current server."""
        return account_file() is not None

    def run_action(
        self, domain: str, email: str, action: str = "auto"
    ) -> Tuple[bool, bool]:
        """High-level certificate management.

        Returns:
            (success, needs_evidence): success status and whether evidence should be generated
        """
        self._clear_legacy_live(domain)
        if action == "auto":
            if not self.certificate_exists(domain):
                success = self.obtain_certificate(domain, email)
                return success, success  # Always generate evidence for new certificates
            # The certificate volume outlives the configuration: after a switch
            # between staging and production (or ACME_DIRECTORY_URL), the
            # certificate in place came from the other server.
            server = self._issuing_server(domain)
            if server is None and not deterministic_key.enabled():
                # certbot always records the server; a lineage without one has
                # a broken renewal config, which re-issuing would not repair.
                server = acme_server()
            if server == acme_server() and self._lineage_account_current(domain):
                profile, required = parse_acme_profile()
                fullchain = os.path.join(self.cert_dir(domain), "fullchain.pem")
                if needs_shortlived_replacement(
                    fullchain,
                    profile,
                    required,
                    acme_server(),
                    self._fallback_marker_path(domain),
                ):
                    print(
                        f"Certificate for {domain} has >10d lifetime; replacing immediately "
                        f"under ACME_PROFILE={os.environ.get('ACME_PROFILE', '')}"
                    )
                    success = self.obtain_certificate(domain, email, replace=True)
                    return success, success
                success, renewed = self.renew_certificate(domain, email)
                return success, renewed  # Only generate evidence if actually renewed
            if server != acme_server():
                print(f"Certificate for {domain} came from {server or 'an unknown ACME server'}, "
                      f"replacing it from {acme_server()}")
            else:
                print(f"Certificate for {domain} belongs to an ACME account that is gone, "
                      f"re-obtaining")
            success = self.obtain_certificate(domain, email, replace=True)
            return success, success
        elif action == "obtain":
            success = self.obtain_certificate(domain, email)
            return success, success
        elif action == "renew":
            success, renewed = self.renew_certificate(domain, email)
            return success, renewed
        else:
            raise ValueError(f"Invalid action: {action}")


def main():
    parser = argparse.ArgumentParser(
        description="Manage SSL certificates with certbot using DNS providers"
    )
    parser.add_argument(
        "action", choices=["obtain", "renew", "auto", "setup", "cert-dir",
                            "account-file", "register"],
        help="Action to perform"
    )
    parser.add_argument("--domain", help="Domain name")
    parser.add_argument("--email", help="Email for Let's Encrypt registration")
    parser.add_argument(
        "--provider", help="DNS provider (cloudflare, linode, etc)")

    args = parser.parse_args()

    if args.action == "account-file":
        path = account_file()
        if not path:
            print(f"Error: no ACME account found for {acme_server()}", file=sys.stderr)
            sys.exit(1)
        print(path)
        return
    if args.action == "register" and account_file() and not acme_account.enabled():
        return  # every pass asks; skip loading the provider SDKs
    if args.action == "cert-dir":
        if not args.domain:
            parser.error("--domain is required")
        print(CertManager.cert_dir(args.domain))
        return

    try:
        manager = CertManager(args.provider)

        # Handle setup action
        if args.action == "setup":
            if not manager.install_plugin():
                sys.exit(1)
            if not manager.setup_credentials():
                sys.exit(1)
            print(f"Setup completed for {manager.provider_type} provider")
            return

        # The contact address is optional; see _build_certbot_command.
        if not args.email:
            args.email = os.environ.get("ACME_EMAIL") or os.environ.get(
                "CERTBOT_EMAIL", ""
            )

        if args.action == "register":
            if manager.register_account(args.email):
                sys.exit(0)
            sys.exit(getattr(manager, "last_error_code", EXIT_TRANSIENT))

        # Domain is required for certificate operations
        if not args.domain:
            print(
                "Error: --domain is required for certificate operations",
                file=sys.stderr,
            )
            sys.exit(1)

        success, needs_evidence = manager.run_action(
            args.domain, args.email, args.action
        )

        if not success:
            sys.exit(getattr(manager, "last_error_code", EXIT_TRANSIENT))

        # Exit with code 2 if no evidence generation is needed (no renewal was performed)
        if not needs_evidence:
            sys.exit(2)

    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
