#!/bin/bash
# certbot --manual auth/cleanup hook for ACME DNS-01 challenge delegation.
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
# certbot invokes this with $CERTBOT_DOMAIN and $CERTBOT_VALIDATION set, and
# runs it as either:  acme-dns-alias-hook.sh auth  |  acme-dns-alias-hook.sh cleanup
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
if [ -z "${CERTBOT_DOMAIN:-}" ]; then
    echo "acme-dns-alias-hook: CERTBOT_DOMAIN not set (must be invoked by certbot)" >&2
    exit 1
fi

# certbot always passes the base domain (no leading "*.") in CERTBOT_DOMAIN.
record="_acme-challenge.${CERTBOT_DOMAIN}.${zone}"

case "$action" in
    auth)
        : "${CERTBOT_VALIDATION:?CERTBOT_VALIDATION not set}"
        echo "acme-dns-alias-hook: writing challenge TXT to delegated record $record"
        # Add our value only. Replacing the whole set would delete another
        # replica's in-flight challenge. A leftover value is harmless: the CA
        # accepts the record set as long as one value matches.
        dnsman.py set_txt --add --domain "$record" --content="$CERTBOT_VALIDATION"
        # certbot asks Let's Encrypt to validate immediately after this hook
        # returns, so wait for the record to propagate before returning.
        #
        # This has to outlast the record's own TTL, not just the time the write
        # takes. dnsman.py publishes TXT with a 60s TTL, so a resolver that saw
        # the *previous* challenge value keeps serving it for up to that long --
        # which is exactly the situation on the second of the two issuance
        # attempts. At 30s Let's Encrypt's multi-perspective check fails with
        # "During secondary validation: Incorrect TXT record found". The dns-01
        # plugin path waits 120s for the same reason.
        prop="$(sanitize_nonnegative_integer "${DELEGATION_PROPAGATION_SECONDS:-120}" DELEGATION_PROPAGATION_SECONDS)"
        sleep "$prop"
        # Route53/Namecheap add is read-modify-write. A concurrent replica can
        # drop our value after we wrote it. Re-read at the *end* of the wait so
        # a later overwrite is visible; re-add once if missing.
        if ! dnsman.py has_txt --domain "$record" --content="$CERTBOT_VALIDATION"; then
            echo "acme-dns-alias-hook: challenge TXT missing after wait; writing again" >&2
            dnsman.py set_txt --add --domain "$record" --content="$CERTBOT_VALIDATION"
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
            if ! dnsman.py has_txt --domain "$record" --content="$CERTBOT_VALIDATION"; then
                echo "acme-dns-alias-hook: challenge TXT still missing after re-add" >&2
                exit 1
            fi
        fi
        ;;
    cleanup)
        echo "acme-dns-alias-hook: removing challenge TXT $record"
        # Delete only our value. Wiping the name would remove another replica's
        # in-flight challenge. Non-fatal: a leftover value is harmless.
        : "${CERTBOT_VALIDATION:?CERTBOT_VALIDATION not set}"
        dnsman.py unset_txt --domain "$record" --content="$CERTBOT_VALIDATION" || true
        ;;
    *)
        echo "acme-dns-alias-hook: usage: $0 <auth|cleanup>" >&2
        exit 1
        ;;
esac
