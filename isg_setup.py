#!/opt/isg-kit/venv/bin/python
"""
Setup of the iconik Storage Gateway Local S3 test kit.

It makes a standalone ISG Pro in iconik: a FILE storage (the directory mounted at /storage), a Local
S3 storage (a bucket of the S3 server under test) and the storage gateway that has both. The S3
server is checked first, the way ISG talks to it. Then the config.ini and the secrets that the
gateway runs with are written.

The S3 keys and the iconik token are never sent to iconik, nor written to the state file. They are
only kept in the secrets directory next to the config.ini, in files of mode 0600, where ISG reads
them from.

Run it in the kit container: docker compose run --rm setup --help
"""
import argparse
import configparser
import dataclasses
import getpass
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

CONFIG_PATH = os.environ.get("ISG_CONFIG") or "/config/config.ini"
CONFIG_DIR = os.path.dirname(CONFIG_PATH)
SECRETS_DIR = os.path.join(CONFIG_DIR, "secrets")
STATE_PATH = os.path.join(CONFIG_DIR, "kit-state.json")
PACKAGED_CONFIG = "/etc/iconik/iconik_storage_gateway/config.ini"
FILE_STORAGE_MOUNT = os.environ.get("FILE_STORAGE_MOUNT") or "/storage"
CERTS_DIR = os.environ.get("CERTS_DIR") or "/certs"
# the system trust store, the CA certificates of CERTS_DIR are added to it by the entrypoint
SYSTEM_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"

DEFAULT_ICONIK_URL = "https://preview.iconik.cloud/"
DEFAULT_ISG_NAME = "ISG Local S3 test kit"
USER_AGENT = "iconik-isg-local-s3-kit"
AUTH_TOKEN_SECRET = "auth-token"

MIB = 1024 * 1024
# ISG uploads in parts of 50 MiB and downloads in ranges of 1 MiB. The check uploads smaller parts
# (5 MiB is the S3 minimum) to keep the test object small, and downloads like ISG does.
CHECK_UPLOAD_PART_SIZE = 5 * MIB
CHECK_MULTIPART_SIZE = 12 * MIB
ISG_UPLOAD_PART_SIZE = 50 * MIB
ISG_DOWNLOAD_PART_SIZE = 1 * MIB

ENVIRONMENT_HELP = """
The answers default to these environment variables (the kit's .env), with --non-interactive they
are the only source:

  ICONIK_URL, ICONIK_APP_ID, ICONIK_AUTH_TOKEN   iconik and an admin's application token
  ISG_NAME, FILE_STORAGE_NAME                    names in iconik
  LOCAL_S3_NAME, LOCAL_S3_ENDPOINT, LOCAL_S3_REGION, LOCAL_S3_BUCKET, LOCAL_S3_PATH
  LOCAL_S3_ACCESS_KEY, LOCAL_S3_SECRET_KEY       the keys of the bucket
  LOCAL_S3_DELETE, LOCAL_S3_AUTO_SCAN            true / false
  LOCAL_S3_WRITE_TEST                            true / false: the upload, download and delete checks
"""


class KitError(Exception):
    """A problem to report to the user, without a traceback."""


class IconikError(KitError):
    def __init__(self, method: str, path: str, status: int, body: bytes):
        self.status = status
        self.detail = describe_error_body(body)
        super().__init__(f"iconik refused {method} {path} ({status}): {self.detail}")


def describe_error_body(body: bytes) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        return body.decode(errors="replace").strip()[:300] or "no details"
    if isinstance(data, dict):
        for key in ("errors", "error", "message"):
            if data.get(key):
                value = data[key]
                return value if isinstance(value, str) else json.dumps(value)
    return json.dumps(data)[:300]


# --- output ---------------------------------------------------------------------------------------


def say(message: str = "") -> None:
    print(message, flush=True)


def heading(title: str) -> None:
    say()
    say(f"== {title}")


def ok(message: str) -> None:
    say(f"  OK    {message}")


def warn(message: str) -> None:
    say(f"  WARN  {message}")


def fail(message: str) -> None:
    say(f"  FAIL  {message}")


# --- input ----------------------------------------------------------------------------------------


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or "").strip() or default


def env_bool(name: str, default: bool) -> bool:
    value = env(name).lower()
    if not value:
        return default
    return value in ("1", "true", "yes", "y", "on")


def env_int(name: str, default: int) -> int:
    value = env(name)
    try:
        return int(value) if value else default
    except ValueError:
        raise KitError(f"{name} must be a number, not {value!r}") from None


class Prompter:
    def __init__(self, interactive: bool):
        self.interactive = interactive

    def text(self, label, env_name=None, default="", required=True, check=None) -> str:
        default = (env(env_name) if env_name else "") or default
        if not self.interactive:
            if required and not default:
                raise KitError(f"{label}: set {env_name}" if env_name else f"{label} is required")
            problem = check(default) if check and default else None
            if problem:
                raise KitError(f"{label}: {problem}")
            return default
        while True:
            shown = f" [{default}]" if default else ""
            value = input(f"{label}{shown}: ").strip() or default
            if not value and required:
                say("  A value is required.")
                continue
            problem = check(value) if check and value else None
            if problem:
                say(f"  {problem}")
                continue
            return value

    def secret(self, label, env_name) -> str:
        value = env(env_name)
        if value:
            say(f"{label}: (from {env_name})")
            return value
        if not self.interactive:
            raise KitError(f"{label}: set {env_name}")
        while True:
            value = getpass.getpass(f"{label} (hidden): ").strip()
            if value:
                return value
            say("  A value is required.")

    def confirm(self, question, default=True, env_name=None) -> bool:
        if env_name and env(env_name):
            return env_bool(env_name, default)
        if not self.interactive:
            return default
        choices = "Y/n" if default else "y/N"
        while True:
            answer = input(f"{question} [{choices}]: ").strip().lower()
            if not answer:
                return default
            if answer in ("y", "yes"):
                return True
            if answer in ("n", "no"):
                return False


def check_url(value: str) -> str | None:
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "Enter a URL such as https://s3.example.com"
    return None


def normalize_iconik_url(value: str) -> str:
    return value if value.endswith("/") else value + "/"


# --- files ----------------------------------------------------------------------------------------


def write_file(path: str, content: str, mode: int) -> None:
    """Write the file atomically, it never exists with another mode."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def write_secret(name: str, value: str) -> None:
    os.makedirs(SECRETS_DIR, mode=0o700, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)
    write_file(os.path.join(SECRETS_DIR, name), value, 0o600)


def read_secret(name: str) -> str | None:
    try:
        with open(os.path.join(SECRETS_DIR, name), encoding="utf-8") as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def s3_secret_name(storage_id: str) -> str:
    """The secret of the keys of a Local S3 storage, as ISG looks it up."""
    return f"s3-{storage_id}"


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise KitError(f"{STATE_PATH} is not valid JSON ({exc}): fix or remove it") from None


def save_state(state: dict) -> None:
    write_file(STATE_PATH, json.dumps(state, indent=2) + "\n", 0o644)


def has_ca_certificates() -> bool:
    try:
        # the extensions the entrypoint adds to the trust store
        return any(
            name.endswith((".crt", ".pem", ".cer", ".der")) for name in os.listdir(CERTS_DIR)
        )
    except FileNotFoundError:
        return False


def write_config(iconik_url: str, app_id: str, gateway_id: str) -> None:
    """The config.ini of the package with the settings of the kit. Changes made to the config.ini of
    the kit by hand are kept."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read([PACKAGED_CONFIG, CONFIG_PATH], encoding="utf-8")
    if not parser.has_section("main"):
        parser.add_section("main")
    main = parser["main"]
    main["iconik-url"] = iconik_url
    main["app-id"] = app_id
    main["storage-gateway-id"] = gateway_id
    # the token is in the secrets, and a storage-id is for a gateway without storage-gateway-id
    for key in ("auth-token", "storage-id"):
        parser.remove_option("main", key)
    if has_ca_certificates():
        main["use-system-trust-store"] = "true"
    content = io.StringIO()
    content.write(
        "# Written by the setup of the Local S3 test kit, which keeps the changes made here.\n"
        "# The secrets (the iconik token, the S3 keys) are in secrets/.\n\n"
    )
    parser.write(content)
    write_file(CONFIG_PATH, content.getvalue(), 0o644)


# --- iconik ---------------------------------------------------------------------------------------


class IconikAPI:
    def __init__(self, url: str, app_id: str, token: str):
        self.url = url
        self.base = urllib.parse.urljoin(url, "/API/")
        self.headers = {
            "App-ID": app_id,
            "Auth-Token": token,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }

    def call(self, method: str, path: str, body=None, missing_ok=False, params=None):
        data = None if body is None else json.dumps(body).encode()
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, data=data, method=method, headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and missing_ok:
                return None
            raise IconikError(method, path, exc.code, exc.read()) from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise KitError(f"Cannot reach iconik at {self.base}: {reason}") from None
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            raise KitError(f"{method} {path}: the answer of iconik is not JSON") from None

    def get_storage(self, storage_id: str | None) -> dict | None:
        if not storage_id:
            return None
        return self.call("GET", f"files/v1/storages/{storage_id}/", missing_ok=True)

    def get_gateway(self, gateway_id: str | None) -> dict | None:
        if not gateway_id:
            return None
        return self.call("GET", f"files/v1/storage_gateways/{gateway_id}/", missing_ok=True)

    def add_gateway_storages(self, gateway: dict, mounts: dict) -> dict:
        storages = dict(gateway.get("storages") or {})
        if all(storage_id in storages for storage_id in mounts):
            return gateway
        storages.update({k: v for k, v in mounts.items() if k not in storages})
        return self.call(
            "PATCH", f"files/v1/storage_gateways/{gateway['id']}/", {"storages": storages}
        )


def check_iconik(api: IconikAPI) -> None:
    try:
        user = api.call("GET", "users/v1/users/current/")
    except IconikError as exc:
        if exc.status in (401, 403):
            raise KitError(
                f"iconik doesn't accept the application token ({exc.status}). Check the App ID "
                f"and the token, and that they are of {api.url}"
            ) from None
        raise
    domain_id = str(user.get("system_domain_id") or "")
    ok(
        f"Signed in to {api.url} as {user.get('email') or user.get('id')}, "
        f"domain {domain_id or '(unknown)'}"
    )
    if user.get("is_admin") is False:
        raise KitError(
            "The application token must be of an iconik admin, it creates storages and a "
            "storage gateway"
        )
    try:
        api.call("GET", "files/v1/storage_gateways/")
    except IconikError as exc:
        if exc.status == 403 and "ISG PRO" in exc.detail.upper():
            raise KitError(
                "ISG Pro is not enabled for this iconik domain, Local S3 storages need it. Ask "
                "your iconik contact to enable it, then run the setup again."
            ) from None
        raise
    ok("ISG Pro is enabled for the domain")


def saved_api(state: dict) -> IconikAPI:
    token = read_secret(AUTH_TOKEN_SECRET)
    if not state.get("iconik_url") or not state.get("app_id") or not token:
        raise KitError("The kit is not set up yet, run: docker compose run --rm setup")
    return IconikAPI(state["iconik_url"], state["app_id"], token)


def file_storage_payload(name: str) -> dict:
    return {
        "name": name,
        "method": "FILE",
        "purpose": "FILES",
        "settings": {
            "mount_point": FILE_STORAGE_MOUNT,
            "scan": True,
            "read": True,
            "write": True,
            "delete": True,
            "enable_collection_directory_mapping": True,
            # what the web UI sets for a new FILE storage
            "enable_auto_versioning": True,
        },
    }


def local_s3_payload(name: str, target: "S3Target", delete: bool, auto_scan: bool) -> dict:
    # A Local S3 storage can only be an ARCHIVE storage. Its keys are not part of it: they are in
    # the secrets of the gateway.
    return {
        "name": name,
        "method": "LOCAL_S3",
        "purpose": "ARCHIVE",
        "settings": {
            "endpoint": target.endpoint,
            "region": target.region,
            "bucket": target.bucket,
            "path": target.path.strip("/"),
            "scan": True,
            "read": True,
            "write": True,
            "delete": delete,
            "enable_collection_directory_mapping": True,
            "auto_scan": auto_scan,
            "auto_scan_hours_interval": 24,
        },
    }


def gateway_mounts(file_storage_id: str | None, local_s3_ids) -> dict:
    """The storages of the gateway. A Local S3 storage has no mount point."""
    mounts = {sid: {"mount_point": ""} for sid in local_s3_ids}
    if file_storage_id:
        mounts[file_storage_id] = {"mount_point": FILE_STORAGE_MOUNT}
    return mounts


# --- S3 -------------------------------------------------------------------------------------------


@dataclasses.dataclass
class S3Target:
    endpoint: str
    region: str
    bucket: str
    path: str
    access_key: str = dataclasses.field(default="", repr=False)
    secret_key: str = dataclasses.field(default="", repr=False)

    @property
    def prefix(self) -> str:
        """The key prefix of the storage as ISG makes it from the path: no leading /, a trailing /"""
        path = self.path.strip("/")
        return f"{path}/" if path else ""

    @property
    def where(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}"

    @classmethod
    def from_storage(cls, storage: dict) -> "S3Target":
        settings = storage.get("settings") or {}
        return cls(
            endpoint=settings.get("endpoint") or "",
            region=settings.get("region") or "",
            bucket=settings.get("bucket") or "",
            path=settings.get("path") or "",
        )

    def secret_value(self) -> str:
        return json.dumps({"access_key": self.access_key, "secret_key": self.secret_key})


S3_ERROR_HINTS = {
    "InvalidAccessKeyId": "the server doesn't know the access key",
    "SignatureDoesNotMatch": "the secret key is wrong, or the server signs the requests differently",
    "AccessDenied": "the keys have no permission for this",
    "NoSuchBucket": "the bucket doesn't exist",
    "PermanentRedirect": "the bucket is in another region or needs another endpoint",
    "AuthorizationHeaderMalformed": "check the region",
    "RequestTimeTooSkewed": "the clocks of this host and of the server are too far apart",
}
S3_STATUS_HINTS = {
    301: "the bucket is in another region or needs another endpoint",
    400: "check the region",
    403: "the keys are refused, or have no permission for this",
    404: "the bucket doesn't exist",
}


def describe_s3_error(exc: Exception, target: S3Target) -> str:
    from botocore.exceptions import ClientError
    from botocore.exceptions import ConnectTimeoutError
    from botocore.exceptions import EndpointConnectionError
    from botocore.exceptions import ReadTimeoutError
    from botocore.exceptions import SSLError

    if isinstance(exc, SSLError):
        if has_ca_certificates():
            return (
                f"TLS failed ({exc}), although certs/ has certificates: check that one of them is "
                "the CA (or the self-signed certificate) of the server, and that the host name of "
                "the endpoint is one of the names of its certificate"
            )
        return (
            f"TLS failed ({exc}). If the certificate of the server is of a private CA, or "
            "self-signed, put that certificate (PEM or DER) into certs/ and run the setup again"
        )
    if isinstance(exc, (EndpointConnectionError, ConnectTimeoutError)):
        return f"cannot connect to {target.endpoint} ({exc})"
    if isinstance(exc, ReadTimeoutError):
        return f"the server didn't answer in time ({exc})"
    if isinstance(exc, ClientError):
        error = exc.response.get("Error") or {}
        code = str(error.get("Code") or "")
        status = (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        message = error.get("Message") or ""
        hint = S3_ERROR_HINTS.get(code) or S3_STATUS_HINTS.get(status)
        text = " ".join(x for x in (code or str(status), message) if x)
        return f"{text} ({hint})" if hint else text
    return f"{type(exc).__name__}: {exc}"


def make_s3_client(target: S3Target):
    """A client with the settings of ISG (LocalS3Storage.client)."""
    import boto3
    from botocore.config import Config as BotoConfig

    return boto3.client(
        "s3",
        aws_access_key_id=target.access_key,
        aws_secret_access_key=target.secret_key,
        region_name=target.region or None,
        endpoint_url=target.endpoint or None,
        config=BotoConfig(
            connect_timeout=30,
            read_timeout=60,
            retries={"max_attempts": 3, "mode": "standard"},
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_supported",
        ),
        verify=SYSTEM_CA_BUNDLE if has_ca_certificates() else True,
    )


def s3_checks(target: S3Target, write_test: bool) -> bool:
    """Check that ISG can use the bucket: list it and, with write_test, upload, download and
    delete two test objects. :return: True if all of them passed"""
    from boto3.s3.transfer import TransferConfig
    from botocore.exceptions import ClientError

    client = make_s3_client(target)

    def check(title, action) -> bool:
        try:
            detail = action()
        except Exception as exc:
            fail(f"{title}: {describe_s3_error(exc, target)}")
            return False
        ok(f"{title}: {detail}" if detail else title)
        return True

    def list_prefix():
        response = client.list_objects_v2(
            Bucket=target.bucket, Prefix=target.prefix, Delimiter="/", MaxKeys=1000
        )
        files = len(response.get("Contents") or [])
        directories = len(response.get("CommonPrefixes") or [])
        more = " or more" if response.get("IsTruncated") else ""
        return f"{files} objects and {directories} directories{more} at the top"

    def head_bucket():
        try:
            client.head_bucket(Bucket=target.bucket)
        except ClientError as exc:
            # the answer to a HEAD has no body: a listing tells the error code, e.g. that the
            # signature doesn't match
            if (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode") in (400, 403):
                client.list_objects_v2(Bucket=target.bucket, MaxKeys=1)
            raise

    if not check(f"Bucket {target.bucket} at {target.endpoint}", head_bucket):
        return False
    if not check(f"Listing {target.where}", list_prefix):
        return False
    if not write_test:
        return True

    base_key = f"{target.prefix}.iconik-isg-kit-check-{uuid.uuid4().hex[:12]}"
    small_key, large_key = f"{base_key}-small", f"{base_key}-multipart"
    small, large = os.urandom(64 * 1024), os.urandom(CHECK_MULTIPART_SIZE)
    upload_config = TransferConfig(
        multipart_threshold=ISG_UPLOAD_PART_SIZE, multipart_chunksize=ISG_UPLOAD_PART_SIZE
    )
    multipart_config = TransferConfig(
        multipart_threshold=CHECK_UPLOAD_PART_SIZE,
        multipart_chunksize=CHECK_UPLOAD_PART_SIZE,
        max_concurrency=4,
    )
    download_config = TransferConfig(
        multipart_threshold=ISG_DOWNLOAD_PART_SIZE,
        multipart_chunksize=ISG_DOWNLOAD_PART_SIZE,
        max_concurrency=4,
    )

    # the test objects that may be in the bucket, they are deleted at the end
    leftovers = set()

    def upload(key, data, config):
        def action():
            leftovers.add(key)
            client.upload_fileobj(io.BytesIO(data), target.bucket, key, Config=config)
            size = client.head_object(Bucket=target.bucket, Key=key)["ContentLength"]
            if size != len(data):
                raise RuntimeError(f"the object has {size} bytes instead of {len(data)}")

        return action

    def download(key, data):
        def action():
            output = io.BytesIO()
            client.download_fileobj(target.bucket, key, output, Config=download_config)
            if hashlib.md5(output.getvalue()).digest() != hashlib.md5(data).digest():
                raise RuntimeError(
                    f"the downloaded data differs ({len(output.getvalue())} of {len(data)} bytes)"
                )

        return action

    def delete():
        for key in sorted(leftovers):
            client.delete_object(Bucket=target.bucket, Key=key)
            leftovers.discard(key)
            try:
                client.head_object(Bucket=target.bucket, Key=key)
            except ClientError as exc:
                if (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode") == 404:
                    continue
                raise
            raise RuntimeError(f"{key} is still there after its deletion")

    parts = -(-CHECK_MULTIPART_SIZE // CHECK_UPLOAD_PART_SIZE)
    passed = True
    try:
        passed = check(f"Upload of {small_key}", upload(small_key, small, upload_config)) and passed
        passed = check("Download of it", download(small_key, small)) and passed
        passed = (
            check(
                f"Multipart upload of {CHECK_MULTIPART_SIZE // MIB} MiB in {parts} parts "
                f"(ISG uploads in parts of {ISG_UPLOAD_PART_SIZE // MIB} MiB)",
                upload(large_key, large, multipart_config),
            )
            and passed
        )
        passed = (
            check(
                f"Download of it in ranges of {ISG_DOWNLOAD_PART_SIZE // MIB} MiB, as ISG does",
                download(large_key, large),
            )
            and passed
        )
        passed = check("Deletion of the test objects", delete) and passed
    finally:
        for key in sorted(leftovers):
            try:
                client.delete_object(Bucket=target.bucket, Key=key)
            except Exception:
                warn(f"Could not delete the test object {key}, delete it by hand")
    return passed


def ask_s3_location(p: Prompter) -> S3Target:
    endpoint = p.text(
        "S3 endpoint URL, e.g. https://s3.example.com:9000", "LOCAL_S3_ENDPOINT", check=check_url
    )
    host = (urllib.parse.urlparse(endpoint).hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        warn(
            "In the container localhost is the container itself. For a server on this host use "
            "host.docker.internal, or the address of the host."
        )
    region = p.text(
        "Region (any value if the server doesn't use regions)",
        "LOCAL_S3_REGION",
        default="us-east-1",
    )
    bucket = p.text("Bucket", "LOCAL_S3_BUCKET")
    path = p.text(
        "Path in the bucket (a prefix, empty for the whole bucket)", "LOCAL_S3_PATH", required=False
    )
    return S3Target(endpoint=endpoint, region=region, bucket=bucket, path=path)


def ask_s3_keys(p: Prompter, target: S3Target) -> None:
    target.access_key = p.secret("Access key", "LOCAL_S3_ACCESS_KEY")
    target.secret_key = p.secret("Secret key", "LOCAL_S3_SECRET_KEY")


def check_s3_or_stop(p: Prompter, target: S3Target, write_test_default=True) -> None:
    write_test = p.confirm(
        f"Check uploads, downloads and deletes too? Two test objects are written to "
        f"{target.where} and deleted",
        default=write_test_default,
        env_name="LOCAL_S3_WRITE_TEST",
    )
    if s3_checks(target, write_test):
        return
    if not p.confirm("The S3 checks failed. Continue anyway?", default=False):
        raise KitError("Stopped: fix the S3 settings and run the setup again")


def check_file_storage() -> None:
    if not os.path.isdir(FILE_STORAGE_MOUNT):
        raise KitError(
            f"The FILE storage directory {FILE_STORAGE_MOUNT} is missing: check FILE_STORAGE_PATH"
        )
    uid, gid = env_int("PUID", os.geteuid()), env_int("PGID", os.getegid())
    if can_write_as(uid, gid, FILE_STORAGE_MOUNT):
        ok(f"ISG (uid {uid}) can write to the FILE storage directory {FILE_STORAGE_MOUNT}")
    else:
        st = os.stat(FILE_STORAGE_MOUNT)
        warn(
            f"ISG runs with uid {uid} and gid {gid} and can't write to {FILE_STORAGE_MOUNT} "
            f"({st.st_uid}:{st.st_gid}, {stat.filemode(st.st_mode)}), so restores to it will "
            "fail. Set PUID and PGID in .env to the owner of FILE_STORAGE_PATH."
        )


def can_write_as(uid: int, gid: int, directory: str) -> bool:
    """Write a file to the directory as uid:gid. The mode bits can't tell: with the file sharing of
    Docker Desktop the owner seen in the container is not the one that counts."""
    probe = os.path.join(directory, f".iconik-isg-kit-write-check-{uuid.uuid4().hex[:12]}")
    command = ["sh", "-c", ': > "$1" && rm -f "$1"', "sh", probe]
    if os.geteuid() == 0 and (uid, gid) != (0, 0):
        command = ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", *command]
    return subprocess.run(command, stderr=subprocess.DEVNULL).returncode == 0


def print_next_steps(state: dict) -> None:
    url = state["iconik_url"]
    say()
    say("Next:")
    say("  docker compose up -d isg                        start the gateway (a running one")
    say("                                                  picks up the configuration by itself)")
    say("  docker compose run --rm setup status --wait 300 wait until iconik sees it online")
    say(f"  {url}admin/isg        the gateway in iconik")
    say(f"  {url}admin/storages   its storages")


# --- commands -------------------------------------------------------------------------------------


def cmd_init(args, p: Prompter) -> int:
    state = load_state()

    heading("iconik")
    iconik_url = normalize_iconik_url(
        p.text(
            "iconik URL",
            "ICONIK_URL",
            default=state.get("iconik_url") or DEFAULT_ICONIK_URL,
            check=check_url,
        )
    )
    if state and state.get("iconik_url") != iconik_url:
        warn(f"The kit was set up for {state.get('iconik_url')} before, starting over")
        state = {}
    app_id = p.text(
        "App ID of the application token (of an iconik admin)",
        "ICONIK_APP_ID",
        default=state.get("app_id", ""),
    )
    token = read_secret(AUTH_TOKEN_SECRET) if app_id == state.get("app_id") else None
    if token and not env("ICONIK_AUTH_TOKEN"):
        say("Auth token: (the saved one)")
        api = IconikAPI(iconik_url, app_id, token)
        try:
            check_iconik(api)
        except KitError as exc:
            warn(f"The saved token doesn't work: {exc}")
            token = None
    else:
        token = None
    if not token:
        token = p.secret("Auth token", "ICONIK_AUTH_TOKEN")
        api = IconikAPI(iconik_url, app_id, token)
        check_iconik(api)
    state.update(iconik_url=iconik_url, app_id=app_id)
    state.setdefault("created_storage_ids", [])

    gateway = api.get_gateway(state.get("gateway_id"))
    if gateway:
        ok(f"Using the gateway {gateway['name']} ({gateway['id']}) made before")
        isg_name = gateway["name"]
    else:
        isg_name = p.text("Name of the storage gateway", "ISG_NAME", default=DEFAULT_ISG_NAME)

    heading("FILE storage")
    check_file_storage()
    file_storage = api.get_storage(state.get("file_storage_id"))
    if file_storage:
        ok(f"Using the FILE storage {file_storage['name']} ({file_storage['id']}) made before")
        file_name = file_storage["name"]
    else:
        file_name = p.text(
            "Name of the FILE storage", "FILE_STORAGE_NAME", default=f"{isg_name} FILE"
        )

    heading("Local S3 storage")
    s3_storages = [s for s in map(api.get_storage, state.get("local_s3_storage_ids") or []) if s]
    new_s3 = None
    if s3_storages:
        for storage in s3_storages:
            ok(f"Using the Local S3 storage {storage['name']} ({storage['id']}) made before")
            if not read_secret(s3_secret_name(storage["id"])):
                warn("Its keys are missing")
                target = S3Target.from_storage(storage)
                ask_s3_keys(p, target)
                check_s3_or_stop(p, target)
                write_secret(s3_secret_name(storage["id"]), target.secret_value())
    else:
        target = ask_s3_location(p)
        ask_s3_keys(p, target)
        say()
        say("Checking the S3 server:")
        check_s3_or_stop(p, target)
        say()
        s3_name = p.text(
            "Name of the Local S3 storage", "LOCAL_S3_NAME", default=f"{isg_name} Local S3"
        )
        delete = p.confirm(
            "Delete the objects from the bucket when their files are deleted in iconik?",
            default=True,
            env_name="LOCAL_S3_DELETE",
        )
        auto_scan = p.confirm(
            "Scan the bucket automatically, every 24 hours?",
            default=False,
            env_name="LOCAL_S3_AUTO_SCAN",
        )
        new_s3 = (s3_name, target, delete, auto_scan)

    to_create = [
        what
        for what, needed in (
            (f"the FILE storage {file_name}, of {FILE_STORAGE_MOUNT}", not file_storage),
            (f"the Local S3 storage {new_s3[0]}, of {new_s3[1].where}" if new_s3 else "", new_s3),
            (f"the storage gateway {isg_name}, with these storages", not gateway),
        )
        if needed
    ]
    if to_create:
        heading("Summary")
        say(f"In {iconik_url}, the setup creates:")
        for what in to_create:
            say(f"  - {what}")
        if not p.confirm("Create them now?", default=True):
            say("Stopped, nothing was created.")
            return 1

    heading("Setup")
    if not file_storage:
        file_storage = api.call("POST", "files/v1/storages/", file_storage_payload(file_name))
        state["file_storage_id"] = file_storage["id"]
        state["created_storage_ids"].append(file_storage["id"])
        save_state(state)
        ok(f"Created the FILE storage {file_name} ({file_storage['id']})")
    if new_s3:
        s3_name, target, delete, auto_scan = new_s3
        storage = api.call(
            "POST", "files/v1/storages/", local_s3_payload(s3_name, target, delete, auto_scan)
        )
        write_secret(s3_secret_name(storage["id"]), target.secret_value())
        state.setdefault("local_s3_storage_ids", []).append(storage["id"])
        state["created_storage_ids"].append(storage["id"])
        save_state(state)
        s3_storages.append(storage)
        ok(f"Created the Local S3 storage {s3_name} ({storage['id']}), its keys are in secrets/")
    mounts = gateway_mounts(file_storage["id"], [s["id"] for s in s3_storages])
    if gateway:
        gateway = api.add_gateway_storages(gateway, mounts)
    else:
        gateway = api.call(
            "POST",
            "files/v1/storage_gateways/",
            {
                "name": isg_name,
                "description": "Standalone ISG Pro of the Local S3 test kit",
                "enabled": True,
                "storages": mounts,
            },
        )
        ok(f"Created the storage gateway {isg_name} ({gateway['id']})")
    state["gateway_id"] = gateway["id"]
    save_state(state)

    write_secret(AUTH_TOKEN_SECRET, token)
    write_config(iconik_url, app_id, gateway["id"])
    ok(f"Wrote {CONFIG_PATH} and the secrets")
    print_next_steps(state)
    return 0


def cmd_preflight(args, p: Prompter) -> int:
    target = ask_s3_location(p)
    ask_s3_keys(p, target)
    write_test = p.confirm(
        f"Check uploads, downloads and deletes too? Two test objects are written to "
        f"{target.where} and deleted",
        default=True,
        env_name="LOCAL_S3_WRITE_TEST",
    )
    say()
    return 0 if s3_checks(target, write_test) else 1


def cmd_add_s3(args, p: Prompter) -> int:
    state = load_state()
    api = saved_api(state)
    gateway = api.get_gateway(state.get("gateway_id"))
    if not gateway:
        raise KitError("The storage gateway of the kit is gone from iconik, run the setup again")

    if args.storage_id:
        storage = api.get_storage(args.storage_id)
        if not storage:
            raise KitError(f"There is no storage {args.storage_id} in iconik")
        if storage.get("method") != "LOCAL_S3":
            raise KitError(f"{storage['name']} is a {storage.get('method')} storage, not LOCAL_S3")
        target = S3Target.from_storage(storage)
        say(f"Local S3 storage {storage['name']}: {target.where} at {target.endpoint}")
        ask_s3_keys(p, target)
        check_s3_or_stop(p, target)
    else:
        storage = None
        target = ask_s3_location(p)
        ask_s3_keys(p, target)
        check_s3_or_stop(p, target)
        name = p.text("Name of the Local S3 storage", "LOCAL_S3_NAME", default=target.bucket)
        delete = p.confirm(
            "Delete the objects from the bucket when their files are deleted in iconik?",
            default=True,
            env_name="LOCAL_S3_DELETE",
        )
        auto_scan = p.confirm(
            "Scan the bucket automatically, every 24 hours?",
            default=False,
            env_name="LOCAL_S3_AUTO_SCAN",
        )
        storage = api.call(
            "POST", "files/v1/storages/", local_s3_payload(name, target, delete, auto_scan)
        )
        state.setdefault("created_storage_ids", []).append(storage["id"])
        ok(f"Created the Local S3 storage {name} ({storage['id']})")

    write_secret(s3_secret_name(storage["id"]), target.secret_value())
    ids = state.setdefault("local_s3_storage_ids", [])
    if storage["id"] not in ids:
        ids.append(storage["id"])
    save_state(state)
    api.add_gateway_storages(gateway, gateway_mounts(None, [storage["id"]]))
    ok(
        f"{storage['name']} is a storage of the gateway {gateway['name']} now. The gateway picks "
        "it up by itself (it restarts when its Local S3 storages change)."
    )
    return 0


def cmd_set_s3_keys(args, p: Prompter) -> int:
    state = load_state()
    api = saved_api(state)
    storage = api.get_storage(args.storage_id)
    if not storage or storage.get("method") != "LOCAL_S3":
        raise KitError(f"There is no Local S3 storage {args.storage_id} in iconik")
    target = S3Target.from_storage(storage)
    say(f"Local S3 storage {storage['name']}: {target.where} at {target.endpoint}")
    ask_s3_keys(p, target)
    check_s3_or_stop(p, target, write_test_default=False)
    write_secret(s3_secret_name(storage["id"]), target.secret_value())
    ok("Saved the keys, the gateway uses them from its next request on")
    return 0


def cmd_status(args, p: Prompter) -> int:
    state = load_state()
    api = saved_api(state)
    deadline = time.monotonic() + max(args.wait, 0)
    while True:
        gateway = api.get_gateway(state.get("gateway_id"))
        if not gateway:
            raise KitError(
                "The storage gateway of the kit is gone from iconik, run the setup again"
            )
        status = gateway.get("status") or "UNKNOWN"
        if status == "ACTIVE" or time.monotonic() >= deadline:
            break
        say(f"  {status}, waiting...")
        time.sleep(10)

    say(f"Storage gateway {gateway['name']} ({gateway['id']})")
    say(f"  status:  {status}{'' if gateway.get('enabled') else ', disabled'}")
    for storage_id, mount in (gateway.get("storages") or {}).items():
        storage = api.get_storage(storage_id)
        if not storage:
            warn(f"storage {storage_id}: gone from iconik")
            continue
        line = f"  {storage['method']:<8} {storage['name']} ({storage_id})"
        if storage["method"] == "LOCAL_S3":
            target = S3Target.from_storage(storage)
            keys = "keys saved" if read_secret(s3_secret_name(storage_id)) else "KEYS MISSING"
            line += f", {target.where} at {target.endpoint}, {keys}"
        else:
            line += f", {mount.get('mount_point') or (storage.get('settings') or {}).get('mount_point')}"
        say(line)
    if status != "ACTIVE":
        say()
        say("Not online. Is the gateway running? docker compose ps; docker compose logs isg")
        return 1
    return 0


# --- teardown -------------------------------------------------------------------------------------

JOB_END_STATUSES = ("FINISHED", "SKIPPED", "FAILED", "ABORTED")


def count_storage_files(api: IconikAPI, storage_id: str) -> int | None:
    """The number of files iconik has on a storage, None if it is unknown"""
    try:
        result = api.call("GET", f"files/v1/storages/{storage_id}/files/", params={"per_page": 1})
    except IconikError:
        return None
    total = (result or {}).get("total")
    return total if isinstance(total, int) else None


def recycle_mapped_collections(api: IconikAPI, storage_id: str) -> int:
    """Moves the collections mapped to the directories of a deleted storage to the recycle bin.
    Only the top ones are sent: iconik recycles their sub-collections with them. For a FILE storage
    iconik would ask the gateway to delete the directories of the collections, not once the storage
    is deleted. :return: the number of top collections"""
    collections = []
    params = {
        "storage_id": storage_id,
        "status": "ACTIVE",
        "is_root": "any",
        "per_page": 500,
        "scroll": "true",
    }
    while True:
        result = api.call("GET", "assets/v1/collections/", params=params) or {}
        objects = result.get("objects") or []
        collections.extend(objects)
        if not objects or not result.get("scroll_id"):
            break
        params["scroll_id"] = result["scroll_id"]
    ids = {c["id"] for c in collections}
    top_ids = [c["id"] for c in collections if c.get("parent_id") not in ids]
    for start in range(0, len(top_ids), 100):
        api.call(
            "POST", "assets/v1/delete_queue/collections/", {"ids": top_ids[start : start + 100]}
        )
    return len(top_ids)


def storage_jobs(api: IconikAPI, storage_id: str) -> dict:
    """The latest delete jobs of a storage, by id"""
    result = api.call(
        "GET",
        "jobs/v1/jobs/",
        params={
            "object_type": "storages",
            "object_id": storage_id,
            "type": "DELETE",
            "sort": "date_created,desc",
            "per_page": 20,
        },
    )
    return {job["id"]: job for job in (result or {}).get("objects") or []}


def wait_for_new_job(api: IconikAPI, storage_id: str, known: set, deadline: float) -> dict | None:
    """The job of a cleanup just requested, once it has ended. None at the deadline"""
    while time.monotonic() < deadline:
        jobs = storage_jobs(api, storage_id)
        new = [job for job_id, job in jobs.items() if job_id not in known]
        if new and all(job.get("status") in JOB_END_STATUSES for job in new):
            return new[0]
        time.sleep(5)
    return None


def clear_missing_files(api: IconikAPI, storage: dict, wait: int) -> bool:
    """Clears the files of a deleted storage from iconik, with the assets left without files (they
    go to the recycle bin). iconik marks the files of a deleted storage missing in the background,
    and a cleanup only clears the files that are missing by then: it is repeated until as many
    files as the storage had are cleared. storage["cleared"] counts them, across teardowns.
    :return: True if they are"""
    expected = storage.get("files")
    deadline = time.monotonic() + wait
    while True:
        known = set(storage_jobs(api, storage["id"]))
        api.call(
            "DELETE",
            f"files/v1/files/missing/storages/{storage['id']}/",
            params={"remove_assets": "true"},
        )
        job = wait_for_new_job(api, storage["id"], known, deadline)
        if job is None:
            break
        status = job.get("status")
        if status == "FINISHED":
            storage["cleared"] = storage.get("cleared", 0) + int(job.get("progress_processed") or 0)
        elif status in ("FAILED", "ABORTED"):
            warn(f"The cleanup failed: {job.get('error_message') or status}")
            break
        # SKIPPED: no files are missing yet, or another cleanup of the storage is running
        cleared = storage.get("cleared", 0)
        if expected is not None and cleared >= expected:
            return True
        if expected is None and cleared and status == "SKIPPED":
            return True
        if time.monotonic() + 10 >= deadline:
            break
        time.sleep(10)
    total = f" of {expected}" if expected is not None else ""
    warn(f"Cleared {storage.get('cleared', 0)}{total} files so far")
    return False


def cmd_teardown(args, p: Prompter) -> int:
    state = load_state()
    api = saved_api(state)
    gateway = api.get_gateway(state.get("gateway_id"))
    storages = [s for s in map(api.get_storage, state.get("created_storage_ids") or []) if s]
    # storages deleted by an earlier teardown that couldn't clear up after them
    pending = [
        s for s in state.get("cleanup_storages") or [] if s["id"] not in {x["id"] for x in storages}
    ]
    say("Stop the gateway first: docker compose stop isg")
    say(f"In {state['iconik_url']}, this")
    if gateway:
        say(f"  - deletes the storage gateway {gateway['name']} ({gateway['id']})")
    for storage in storages:
        say(f"  - deletes the {storage['method']} storage {storage['name']} ({storage['id']})")
    for storage in pending:
        say(
            f"  - finishes clearing up after the deleted storage {storage['name']} ({storage['id']})"
        )
    say("  - moves the mapped collections of the storages to the recycle bin")
    say("  - clears the files of the storages, and moves the assets that have no other files to")
    say("    the recycle bin")
    say("The objects in the buckets and the files in the FILE storage directory stay.")
    if not args.keep_local:
        say(f"And locally: {CONFIG_PATH}, the secrets and the state of the kit.")
    if not args.yes:
        if not p.interactive:
            raise KitError("Add --yes to delete without asking")
        expected = gateway["name"] if gateway else "delete"
        if input(f"Type {expected!r} to delete: ").strip() != expected:
            say("Nothing was deleted.")
            return 1

    failed = False
    if gateway:
        api.call("DELETE", f"files/v1/storage_gateways/{gateway['id']}/", missing_ok=True)
        ok(f"Deleted the storage gateway {gateway['name']}")
    deleted = list(pending)
    for storage in storages:
        # counted before the storage is deleted, iconik has no list of its files after
        files = count_storage_files(api, storage["id"])
        try:
            api.call("DELETE", f"files/v1/storages/{storage['id']}/", missing_ok=True)
        except IconikError as exc:
            fail(f"Could not delete the storage {storage['name']}: {exc.detail}")
            failed = True
            continue
        ok(f"Deleted the storage {storage['name']}")
        deleted.append({"id": storage["id"], "name": storage["name"], "files": files})
        # saved at once: a teardown that is stopped now clears up after it the next time
        state["cleanup_storages"] = deleted
        save_state(state)

    # Only once the storages are deleted: iconik then doesn't ask a gateway to delete the
    # directories of the collections
    remaining = []
    for index, storage in enumerate(deleted):
        heading(f"Clearing up after {storage['name']}")
        try:
            count = recycle_mapped_collections(api, storage["id"])
            if count:
                ok(f"Moved {count} mapped collections, with their sub-collections, to the bin")
            else:
                ok("No mapped collections")
            if storage.get("files") == 0:
                ok("No files")
            elif clear_missing_files(api, storage, args.wait):
                ok("Cleared its files, and moved the assets left without files to the bin")
            else:
                remaining.append(storage)
        except IconikError as exc:
            fail(f"Could not clear up: {exc.detail}")
            remaining.append(storage)
        # with the files cleared so far, for a teardown that is stopped
        state["cleanup_storages"] = remaining + deleted[index + 1 :]
        save_state(state)
    if remaining:
        warn(
            "Not everything is cleared up yet (iconik marks the files of a deleted storage missing "
            "in the background). Run the teardown again later to finish: "
            "docker compose run --rm setup teardown"
        )
        if not args.keep_local:
            say("The local configuration is kept for that.")
        return 1

    if not args.keep_local:
        shutil.rmtree(SECRETS_DIR, ignore_errors=True)
        for path in (CONFIG_PATH, STATE_PATH):
            if os.path.exists(path):
                os.remove(path)
        ok("Removed the local configuration")
    return 1 if failed else 0


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--non-interactive",
        action="store_true",
        default=argparse.SUPPRESS,
        help="don't ask anything, take the answers from the environment",
    )
    parser = argparse.ArgumentParser(
        prog="setup",
        parents=[common],
        description="Setup of the Local S3 test kit: a standalone ISG Pro with a FILE storage "
        "and Local S3 storages.",
        epilog=ENVIRONMENT_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", metavar="command")
    commands.add_parser(
        "init",
        parents=[common],
        help="set up the gateway with a FILE and a Local S3 storage, the default command. "
        "Running it again reuses what it made before.",
    )
    commands.add_parser("preflight", parents=[common], help="only check an S3 server")
    add_s3 = commands.add_parser(
        "add-s3", parents=[common], help="add another Local S3 storage to the gateway"
    )
    add_s3.add_argument(
        "--storage-id", help="an existing Local S3 storage, e.g. one made in the iconik web UI"
    )
    set_keys = commands.add_parser(
        "set-s3-keys", parents=[common], help="set or replace the keys of a Local S3 storage"
    )
    set_keys.add_argument("storage_id")
    status = commands.add_parser(
        "status", parents=[common], help="show the gateway and its storages as iconik sees them"
    )
    status.add_argument(
        "--wait", type=int, default=0, metavar="SECONDS", help="wait for the gateway to be online"
    )
    teardown = commands.add_parser(
        "teardown",
        parents=[common],
        help="delete the gateway and the storages the kit made from iconik, recycle their mapped "
        "collections, clear their files and assets, and remove the local configuration",
    )
    teardown.add_argument("--yes", action="store_true", help="don't ask")
    teardown.add_argument(
        "--wait",
        type=int,
        default=10,
        metavar="SECONDS",
        help="how long to wait for iconik to clear the files of each storage (default 10)",
    )
    teardown.add_argument(
        "--keep-local", action="store_true", help="keep the config.ini, the secrets and the state"
    )
    args = parser.parse_args(argv)

    prompter = Prompter(interactive=not getattr(args, "non_interactive", False))
    handlers = {
        "init": cmd_init,
        "preflight": cmd_preflight,
        "add-s3": cmd_add_s3,
        "set-s3-keys": cmd_set_s3_keys,
        "status": cmd_status,
        "teardown": cmd_teardown,
    }
    try:
        return handlers[args.command or "init"](args, prompter)
    except KitError as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1
    except EOFError:
        print(
            "\nError: no input. Run it in a terminal, or with --non-interactive",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("\nStopped", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
