#!/bin/bash
# lego dns exec hook (EXEC_MODE=RAW) for ACME DNS-01 challenge delegation.
#
# Instead of writing the `_acme-challenge` TXT into the served domain's own
# zone (which requires a DNS token for that zone), this writes it into a
# delegated zone that our token controls (DELEGATION_ZONE). The served
# domain's zone only needs one static, operator-managed CNAME:
#
#   _acme-challenge.<domain>  CNAME  _acme-challenge.<domain>.<DELEGATION_ZONE>
#
# Let's Encrypt follows that CNAME during validation and reads the TXT from the
# delegated zone, so the enclave's token never needs access to the served
# domain's (production) zone.
#
# RAW args: present|cleanup -- <domain> <token> <keyAuth>
# (providers/dns/exec/exec.go). The TXT value is base64url(sha256(keyAuth)).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=functions.sh
source "${HERE}/functions.sh"

action="${1:-}"

zone="${DELEGATION_ZONE:-}"
if [ -z "$zone" ]; then
    echo "acme-dns-alias-hook: DELEGATION_ZONE is not set" >&2
    exit 1
fi

dns01_txt() {
    python3 -c 'import base64, hashlib, sys; print(base64.urlsafe_b64encode(hashlib.sha256(sys.argv[1].encode()).digest()).rstrip(b"=").decode())' "$1"
}

case "$action" in
    present|cleanup)
        if [ "${2:-}" != "--" ] || [ -z "${3:-}" ] || [ -z "${5:-}" ]; then
            echo "acme-dns-alias-hook: usage: $0 present|cleanup -- <domain> <token> <keyAuth>" >&2
            exit 1
        fi
        domain="${3#\*.}"
        validation="$(dns01_txt "$5")"
        record="_acme-challenge.${domain}.${zone}"
        ;;
    *)
        echo "acme-dns-alias-hook: usage: $0 present|cleanup -- <domain> <token> <keyAuth>" >&2
        exit 1
        ;;
esac

case "$action" in
    present)
        echo "acme-dns-alias-hook: writing challenge TXT to delegated record $record"
        # Add our value only. Replacing the whole set would delete another
        # replica's in-flight challenge. A leftover value is harmless: the CA
        # accepts the record set as long as one value matches.
        dnsman.py set_txt --add --domain "$record" --content="$validation"
        # lego asks Let's Encrypt to validate after this hook returns, so wait
        # for the record to propagate. This has to outlast the record's own
        # TTL. dnsman.py publishes TXT with a 60s TTL.
        prop="$(sanitize_nonnegative_integer "${DELEGATION_PROPAGATION_SECONDS:-120}" DELEGATION_PROPAGATION_SECONDS)"
        sleep "$prop"
        # Route53/Namecheap add is read-modify-write. A concurrent replica can
        # drop our value after we wrote it. Re-read at the *end* of the wait so
        # a later overwrite is visible; re-add once if missing.
        if ! dnsman.py has_txt --domain "$record" --content="$validation"; then
            echo "acme-dns-alias-hook: challenge TXT missing after wait; writing again" >&2
            dnsman.py set_txt --add --domain "$record" --content="$validation"
            # Must outlast the 60s TXT TTL: a resolver that cached the RRset
            # while our value was missing would otherwise fail secondary
            # validation the same way a 30s first wait did. Default to the
            # same propagation wait as the first write.
            if [ -n "${DELEGATION_RECHECK_SECONDS:-}" ]; then
                recheck="$(sanitize_nonnegative_integer "$DELEGATION_RECHECK_SECONDS" DELEGATION_RECHECK_SECONDS)"
            else
                recheck="$prop"
            fi
            sleep "$recheck"
            if ! dnsman.py has_txt --domain "$record" --content="$validation"; then
                echo "acme-dns-alias-hook: challenge TXT still missing after re-add" >&2
                exit 1
            fi
        fi
        ;;
    cleanup)
        echo "acme-dns-alias-hook: removing challenge TXT $record"
        # Delete only our value. Non-fatal: a leftover value is harmless.
        dnsman.py unset_txt --domain "$record" --content="$validation" || true
        ;;
esac
