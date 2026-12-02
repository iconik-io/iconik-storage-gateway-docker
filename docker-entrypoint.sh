#!/bin/sh
# Entrypoint of the iconik Storage Gateway image.
#
#   isg (default)  Run the gateway. With the config.ini of ISG_CONFIG (written by `setup`) when it
#                  exists, as the iconik user. Otherwise from the environment as before:
#                  ICONIK_URL, APP_ID, AUTH_TOKEN and STORAGE_ID.
#   setup [...]    The setup tool of the Local S3 test kit, see `setup --help`.
#   anything else  Is run as it is, e.g. `iconik_storage_gateway --config=/my_isg_config/config.ini`.
#
# Environment:
#   ISG_CONFIG           the config.ini of the gateway, default /config/config.ini
#   ISG_WAIT_FOR_CONFIG  1: `isg` waits for ISG_CONFIG to be written instead of starting without it
#   PUID, PGID           uid and gid of the iconik user, e.g. of the owner of the mounted storage
#   CERTS_DIR            CA certificates to trust (PEM or DER: *.crt, *.pem, *.cer, *.der),
#                        default /certs
#   FILE_STORAGE_MOUNT   where the FILE storage is mounted, default /storage
set -eu

ISG_BIN=/opt/iconik/iconik_storage_gateway/iconik_storage_gateway
ISG_CONFIG=${ISG_CONFIG:-/config/config.ini}
CONFIG_DIR=$(dirname "$ISG_CONFIG")
CERTS_DIR=${CERTS_DIR:-/certs}
FILE_STORAGE_MOUNT=${FILE_STORAGE_MOUNT:-/storage}

# The CA certificates of CERTS_DIR are added to the system trust store, which ISG verifies the
# servers with when `use-system-trust-store = true` (the setup sets it when there are any). PEM or
# DER (a .cer exported from a browser or the macOS Keychain), update-ca-certificates takes PEM.
install_ca_certificates() {
    found=
    for cert in "$CERTS_DIR"/*; do
        [ -f "$cert" ] || continue
        case "$cert" in
            *.crt | *.pem | *.cer | *.der) ;;
            *) continue ;;
        esac
        name=$(basename "$cert")
        target="/usr/local/share/ca-certificates/${name%.*}.crt"
        # PEM is copied as it is (it can hold a chain), anything else is converted from DER.
        # Not with `openssl x509 -in` as the test: OpenSSL 3 reads DER with it too.
        if grep -q -- "-----BEGIN CERTIFICATE-----" "$cert"; then
            cp "$cert" "$target"
        elif ! openssl x509 -inform DER -in "$cert" -out "$target" 2>/dev/null; then
            echo "Skipping $cert: not a PEM or DER certificate"
            continue
        fi
        found=1
    done
    if [ -n "$found" ]; then
        update-ca-certificates >/dev/null
        echo "Trusting the CA certificates of $CERTS_DIR"
    fi
}

# The iconik user gets the uid and gid of PUID and PGID, so that the files ISG writes to the
# mounted storage belong to the owner of the storage directory on the host.
prepare_iconik_user() {
    if [ -n "${PGID:-}" ] && [ "$(id -g iconik)" != "$PGID" ]; then
        groupmod -o -g "$PGID" iconik
    fi
    if [ -n "${PUID:-}" ] && [ "$(id -u iconik)" != "$PUID" ]; then
        usermod -o -u "$PUID" iconik
    fi
    mkdir -p "$CONFIG_DIR" /var/iconik/iconik_storage_gateway/data /var/log/iconik/iconik_storage_gateway
    chown -R iconik:iconik "$CONFIG_DIR" /var/iconik /var/log/iconik
    # Docker creates a missing bind mount source as an empty directory of root: hand it over. A
    # storage with files in it is never changed.
    if [ -d "$FILE_STORAGE_MOUNT" ] && [ -z "$(ls -A "$FILE_STORAGE_MOUNT")" ]; then
        chown iconik:iconik "$FILE_STORAGE_MOUNT" 2>/dev/null || true
    fi
}

as_iconik() {
    exec setpriv --reuid="$(id -u iconik)" --regid="$(id -g iconik)" --init-groups "$@"
}

run_isg() {
    if [ ! -f "$ISG_CONFIG" ] && [ "${ISG_WAIT_FOR_CONFIG:-}" = 1 ]; then
        echo "Waiting for $ISG_CONFIG, run the setup: docker compose run --rm setup"
        while [ ! -f "$ISG_CONFIG" ]; do
            sleep 5
        done
    fi
    install_ca_certificates
    if [ -f "$ISG_CONFIG" ]; then
        prepare_iconik_user
        as_iconik "$ISG_BIN" --config="$ISG_CONFIG"
    fi

    # Without a config.ini: the settings of the environment, as the image always did. An empty
    # one is left out, so that ISG can read it from its secrets (e.g. ISG_SECRET_AUTH_TOKEN).
    set -- "$ISG_BIN" --iconik-url="${ICONIK_URL:-https://app-lb.iconik.io/}"
    if [ -n "${AUTH_TOKEN:-}" ]; then set -- "$@" --auth-token="$AUTH_TOKEN"; fi
    if [ -n "${APP_ID:-}" ]; then set -- "$@" --app-id="$APP_ID"; fi
    if [ -n "${STORAGE_ID:-}" ]; then set -- "$@" --storage-id="$STORAGE_ID"; fi
    if [ -n "${PUID:-}" ]; then
        prepare_iconik_user
        as_iconik "$@"
    fi
    exec "$@"
}

run_setup() {
    install_ca_certificates
    prepare_iconik_user
    status=0
    isg-setup "$@" || status=$?
    # the files the setup wrote are the gateway's
    chown -R iconik:iconik "$CONFIG_DIR"
    exit "$status"
}

command=${1:-isg}
if [ $# -gt 0 ]; then shift; fi
case "$command" in
    isg) run_isg ;;
    setup) run_setup "$@" ;;
    *) exec "$command" "$@" ;;
esac
