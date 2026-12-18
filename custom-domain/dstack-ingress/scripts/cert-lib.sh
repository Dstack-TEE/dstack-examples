#!/bin/bash
# cert-lib.sh - the certificate pass and loop, identical in every mode.
#
# The modes differ in how a domain gets its certificate and where it lands on
# disk, not in what happens around that. The sourcing mode defines:
#   process_domain DOMAIN   issue or renew; 0 = changed, 2 = nothing to do
#   cert_fullchain_path DOMAIN, cert_privkey_path DOMAIN
#   acme_account_file       print the path of the ACME account document

# shellcheck disable=SC2034 # read by the mode scripts
FIRST_PASS=${FIRST_PASS:-true}
EVIDENCE_PENDING=true

build_combined_pems() {
    local domain fullchain privkey combined
    mkdir -p /etc/haproxy/certs
    while IFS= read -r domain; do
        [[ -n "$domain" ]] || continue
        fullchain=$(cert_fullchain_path "$domain")
        privkey=$(cert_privkey_path "$domain")
        combined="/etc/haproxy/certs/${domain}.pem"
        if [ -f "$fullchain" ] && [ -f "$privkey" ]; then
            cat "$fullchain" "$privkey" > "$combined"
            chmod 600 "$combined"
            echo "Combined PEM created: ${combined}"
        elif [ -f "$combined" ]; then
            # tls-alpn-01 seeds a placeholder here before its first certificate
            # exists, so haproxy can bind and forward acme-tls/1. Leave it alone.
            echo "No certificate for ${domain} yet; serving the existing PEM"
        else
            echo "Warning: no certificate for ${domain}, skipping"
        fi
    done <<<"$(get-all-domains.sh)"
}

collect_evidence() {
    local account domain
    if ! account=$(acme_account_file); then
        echo "Error: cannot generate evidence without the ACME account file" >&2
        return 1
    fi
    evidence_reset || return 1
    evidence_collect_account "$account"
    while IFS= read -r domain; do
        [[ -n "$domain" ]] || continue
        evidence_collect_cert "$domain" "$(cert_fullchain_path "$domain")"
    done <<<"$(get-all-domains.sh)"
    evidence_finalize
}

# Empty when the domain has no certificate yet.
cert_checksum() { sha256sum "$(cert_fullchain_path "$1")" 2>/dev/null || true; }

# Run once, just before haproxy starts. haproxy reads the PEMs itself, so there
# is nothing to reload yet. What the last run left in /evidences attests a
# container that may no longer be running, so republish the evidence unless a
# startup pass already has -- it is local and quick -- or, if that is not
# possible yet, serve none. A first start has no ACME account to collect yet.
prepare_serving() {
    build_combined_pems
    [ "$EVIDENCE_PENDING" = true ] || return 0
    if acme_account_file >/dev/null 2>&1 && collect_evidence; then
        EVIDENCE_PENDING=false
    else
        evidence_withdraw
    fi
}
