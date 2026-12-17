#!/usr/bin/env python3
"""Per-domain certificate issuance/renewal loop with classified backoff and structured logging."""

import argparse
import hashlib
import json
import os
import random
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, TextIO

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from acme_common import (  # noqa: E402
    EXIT_ACME_TRANSIENT,
    EXIT_CHANGED,
    EXIT_CONFIG_ERROR,
    EXIT_RATE_LIMITED,
    EXIT_TRANSIENT,
    EXIT_UNCHANGED,
    _atomic_write_text,
    cert_metadata,
    clear_domain_failure,
    parse_acme_profile,
    read_domain_failure,
    redact,
    state_dir,
)

ERROR_CLASSES = {
    EXIT_RATE_LIMITED: "rate_limited",
    EXIT_CONFIG_ERROR: "config_error",
    EXIT_ACME_TRANSIENT: "acme_transient",
    EXIT_TRANSIENT: "transient",
}


def compute_backoff(
    exit_code: int,
    attempts: int,
    retry_after: Optional[int],
    now: float,
    jitter_fn: Optional[Callable[[int, int], int]] = None,
) -> int:
    """Compute retry delay in seconds from error class, attempt count, and Retry-After."""
    jitter = jitter_fn or random.randint
    exp = max(0, attempts - 1)

    if exit_code == EXIT_RATE_LIMITED:
        if retry_after is not None and retry_after > now:
            return max(1, int(retry_after - now) + jitter(30, 120))
        base = min(3600 * (2**exp), 21600)
    elif exit_code == EXIT_CONFIG_ERROR:
        base = min(900 * (2**exp), 7200)
    elif exit_code == EXIT_ACME_TRANSIENT:
        base = min(300 * (2**exp), 3600)
    else:
        base = min(60 * (2**exp), 1800)

    extra = jitter(0, max(1, int(base * 0.05)))
    return base + extra


def _file_sha256(path: Optional[str]) -> str:
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


def _fmt_hours(val: Optional[float]) -> str:
    if val is None:
        return "none"
    return str(int(round(val)))


def _quote_reason(reason: str) -> str:
    cleaned = redact(reason or "unknown error").replace('"', "'")
    cleaned = " ".join(cleaned.split())
    return f'"{cleaned}"'


class CertLoop:
    """Manages per-domain certificate checks, backoff, evidence collection, and HAProxy reload."""

    def __init__(
        self,
        mode: str,
        renew_interval: Optional[int] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        jitter_fn: Optional[Callable[[int, int], int]] = None,
        domains_fn: Optional[Callable[[], List[str]]] = None,
        process_fn: Optional[Callable[[str, bool], int]] = None,
        cert_path_fn: Optional[Callable[[str], str]] = None,
        collect_evidence_fn: Optional[Callable[[], bool]] = None,
        reload_fn: Optional[Callable[[], bool]] = None,
        schedule_path: Optional[str] = None,
        stdout: Optional[TextIO] = None,
        stderr: Optional[TextIO] = None,
    ):
        self.mode = mode
        self.renew_interval = (
            renew_interval
            if renew_interval is not None
            else int(os.environ.get("RENEW_INTERVAL", "43200"))
        )
        self.clock = clock or time.time
        self.sleep_fn = sleep_fn or time.sleep
        self.jitter_fn = jitter_fn or random.randint
        self.domains_fn = domains_fn or self._default_domains
        self.process_fn = process_fn or self._default_process
        self.cert_path_fn = cert_path_fn or self._default_cert_path
        self.collect_evidence_fn = collect_evidence_fn or self._default_collect_evidence
        self.reload_fn = reload_fn or self._default_reload
        self.schedule_path = schedule_path or os.path.join(state_dir(), "schedule.json")
        self.stdout = stdout or sys.stdout
        self.stderr = stderr or sys.stderr

        self.first_pass: bool = True
        self.reload_pending: bool = False
        self.evidence_pending: bool = True
        self.local_attempts: int = 0
        self.local_next_at: float = 0.0
        self.domains: Dict[str, Dict[str, object]] = {}

    def _mode_script(self) -> str:
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(
            scripts_dir, "dns01.sh" if self.mode == "dns-01" else "tlsalpn.sh"
        )

    def _run_mode_bash(
        self, snippet: str, first_pass: bool = False, capture: bool = False
    ) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["DSTACK_LIB_ONLY"] = "true"
        env["FIRST_PASS"] = "true" if first_pass else "false"
        cmd = [
            "bash",
            "-e",
            "-c",
            f"source {shlex.quote(self._mode_script())}\n{snippet}",
        ]
        return subprocess.run(cmd, env=env, capture_output=capture, text=True)

    def _default_domains(self) -> List[str]:
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        res = subprocess.run(
            [os.path.join(scripts_dir, "get-all-domains.sh")],
            capture_output=True,
            text=True,
            check=True,
        )
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def _default_cert_path(self, domain: str) -> str:
        res = self._run_mode_bash(
            f"cert_fullchain_path {shlex.quote(domain)}", capture=True
        )
        return res.stdout.strip()

    def _default_process(self, domain: str, first_pass: bool) -> int:
        res = self._run_mode_bash(
            f"process_domain {shlex.quote(domain)}", first_pass=first_pass
        )
        return res.returncode

    def _default_collect_evidence(self) -> bool:
        res = self._run_mode_bash("collect_evidence")
        return res.returncode == 0

    def _default_reload(self) -> bool:
        res = self._run_mode_bash("build_combined_pems && haproxy_reload")
        return res.returncode == 0

    def load_state(self) -> None:
        if not os.path.isfile(self.schedule_path):
            return
        try:
            with open(self.schedule_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        self.first_pass = bool(data.get("first_pass", True))
        self.reload_pending = bool(data.get("reload_pending", False))
        self.evidence_pending = bool(data.get("evidence_pending", True))
        try:
            self.local_attempts = int(data.get("local_attempts", 0))
        except (TypeError, ValueError):
            self.local_attempts = 0
        try:
            self.local_next_at = float(data.get("local_next_at", 0.0))
        except (TypeError, ValueError):
            self.local_next_at = 0.0
        raw_domains = data.get("domains")
        if isinstance(raw_domains, dict):
            self.domains = raw_domains

    def save_state(self) -> None:
        payload = {
            "first_pass": self.first_pass,
            "reload_pending": self.reload_pending,
            "evidence_pending": self.evidence_pending,
            "local_attempts": self.local_attempts,
            "local_next_at": self.local_next_at,
            "domains": self.domains,
        }
        try:
            _atomic_write_text(self.schedule_path, json.dumps(payload))
        except OSError as exc:
            self._log_err(f"Warning: could not save certificate schedule state: {exc}")

    def _log_out(self, msg: str) -> None:
        print(redact(msg), file=self.stdout, flush=True)

    def _log_err(self, msg: str) -> None:
        print(redact(msg), file=self.stderr, flush=True)

    def _emit_cert_ready(self, domain: str, cert_path: str, now_dt: datetime) -> None:
        meta = cert_metadata(cert_path, now=now_dt)
        profile, _ = parse_acme_profile()
        profile_label = profile or "default"
        if meta is None:
            self._log_out(
                f"[dstack-ingress] event=cert_ready domain={domain} profile={profile_label}"
            )
            return
        expires_at = meta["not_after"].strftime("%Y-%m-%dT%H:%M:%SZ")
        self._log_out(
            f"[dstack-ingress] event=cert_ready domain={domain} profile={profile_label} "
            f"lifetime_h={_fmt_hours(meta['lifetime_hours'])} "
            f"expires_at={expires_at} expires_in_h={_fmt_hours(meta['expires_in_hours'])}"
        )

    def _emit_cert_error(
        self,
        domain: str,
        err_class: str,
        attempts: int,
        retry_in: int,
        cert_path: str,
        reason: str,
        now_dt: datetime,
    ) -> None:
        meta = cert_metadata(cert_path, now=now_dt)
        expires_in_h = meta["expires_in_hours"] if meta else None
        self._log_err(
            f"[dstack-ingress] event=cert_error domain={domain} class={err_class} "
            f"attempt={attempts} retry_in_s={retry_in} "
            f"cert_expires_in_h={_fmt_hours(expires_in_h)} reason={_quote_reason(reason)}"
        )
        if meta is not None:
            threshold = 36.0 if meta["lifetime_hours"] < 240.0 else 168.0
            if expires_in_h is not None and expires_in_h < threshold:
                self._log_err(
                    f"[dstack-ingress] event=cert_expiry_warning level=CRITICAL "
                    f"domain={domain} cert_expires_in_h={_fmt_hours(expires_in_h)}"
                )

    def run_once(self) -> int:
        """Run one pass over due domains and apply any pending evidence/reload."""
        now = self.clock()
        now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
        domains = self.domains_fn()
        any_failed = False
        changed = False

        for domain in domains:
            dstate = self.domains.setdefault(
                domain, {"next_at": 0.0, "attempts": 0, "last_class": None}
            )
            if now < float(dstate.get("next_at", 0.0)):
                continue

            cert_path = self.cert_path_fn(domain)
            before = _file_sha256(cert_path)
            clear_domain_failure(domain)
            status = self.process_fn(domain, self.first_pass)
            after = _file_sha256(cert_path)
            if after != before:
                changed = True

            if status in (EXIT_CHANGED, EXIT_UNCHANGED):
                if status == EXIT_CHANGED:
                    changed = True
                prev_attempts = int(dstate.get("attempts", 0))
                prev_class = dstate.get("last_class")
                dstate["attempts"] = 0
                dstate["last_class"] = None
                dstate["next_at"] = now + self.renew_interval
                clear_domain_failure(domain)

                if prev_attempts > 0 and prev_class:
                    meta = cert_metadata(cert_path, now=now_dt)
                    exp_h = meta["expires_in_hours"] if meta else None
                    self._log_out(
                        f"[dstack-ingress] event=cert_recovered domain={domain} "
                        f"previous_class={prev_class} attempts={prev_attempts} "
                        f"cert_expires_in_h={_fmt_hours(exp_h)}"
                    )
                if status == EXIT_CHANGED or after != before:
                    self._emit_cert_ready(domain, cert_path, now_dt)
            else:
                any_failed = True
                meta_failure = read_domain_failure(domain) or {}
                raw_code = meta_failure.get("exit_code")
                try:
                    eff_code = int(raw_code) if raw_code is not None else int(status or EXIT_TRANSIENT)
                except (TypeError, ValueError):
                    eff_code = int(status or EXIT_TRANSIENT)
                if eff_code not in ERROR_CLASSES:
                    eff_code = EXIT_TRANSIENT
                err_class = ERROR_CLASSES[eff_code]
                attempts = int(dstate.get("attempts", 0)) + 1
                raw_retry_after = meta_failure.get("retry_after")
                try:
                    retry_after = int(raw_retry_after) if raw_retry_after is not None else None
                except (TypeError, ValueError):
                    retry_after = None
                reason = str(
                    meta_failure.get("reason")
                    or f"certificate management failed (exit {status})"
                )
                delay = compute_backoff(
                    eff_code, attempts, retry_after, now, self.jitter_fn
                )
                dstate["attempts"] = attempts
                dstate["last_class"] = err_class
                dstate["next_at"] = now + delay
                self._emit_cert_error(
                    domain, err_class, attempts, delay, cert_path, reason, now_dt
                )

        if changed:
            self.reload_pending = True
            self.evidence_pending = True

        if now >= self.local_next_at:
            local_failed = False
            if self.evidence_pending:
                if self.collect_evidence_fn():
                    self.evidence_pending = False
                else:
                    local_failed = True
                    self._log_err("Evidence generation failed; retrying on the next pass")
            if self.reload_pending:
                if self.reload_fn():
                    self.reload_pending = False
                else:
                    local_failed = True
                    self._log_err("Certificate apply failed; retrying on the next pass")
            if local_failed:
                self.local_attempts += 1
                self.local_next_at = now + compute_backoff(
                    EXIT_TRANSIENT, self.local_attempts, None, now, self.jitter_fn
                )
            else:
                self.local_attempts = 0
                self.local_next_at = 0.0

        self.first_pass = False
        self.save_state()

        if any_failed:
            return 1
        if self.reload_pending or self.evidence_pending:
            return 3
        return 0

    def next_wakeup(self) -> float:
        now = self.clock()
        candidates = [
            float(dstate.get("next_at", now + self.renew_interval))
            for dstate in self.domains.values()
        ]
        if self.reload_pending or self.evidence_pending:
            candidates.append(self.local_next_at)
        if not candidates:
            return max(1.0, float(self.renew_interval))
        return max(1.0, min(candidates) - now)

    def run_daemon(self, initial_delay: int = 0) -> None:
        try:
            self.load_state()
        except Exception as exc:
            self._log_err(
                f"[dstack-ingress] event=loop_error attempt=0 retry_in_s=0 "
                f"reason={_quote_reason(str(exc) or type(exc).__name__)}"
            )
        if initial_delay > 0:
            self._log_out(f"Next certificate check in {initial_delay}s")
            self.sleep_fn(initial_delay)
        loop_errors = 0
        while True:
            try:
                self.run_once()
                delay = int(self.next_wakeup())
                loop_errors = 0
            except Exception as exc:
                loop_errors += 1
                delay = compute_backoff(
                    EXIT_TRANSIENT, loop_errors, None, self.clock(), self.jitter_fn
                )
                self._log_err(
                    f"[dstack-ingress] event=loop_error attempt={loop_errors} "
                    f"retry_in_s={delay} reason={_quote_reason(str(exc) or type(exc).__name__)}"
                )
            self._log_out(f"Next certificate check in {delay}s")
            self.sleep_fn(delay)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["dns-01", "tls-alpn-01"], required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--once", action="store_true")
    group.add_argument("--daemon", action="store_true")
    parser.add_argument("--initial-delay", type=int, default=0)
    args = parser.parse_args()

    loop = CertLoop(mode=args.mode)
    if args.once:
        return loop.run_once()
    loop.run_daemon(initial_delay=args.initial_delay)
    return 0


if __name__ == "__main__":
    sys.exit(main())
