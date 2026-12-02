# Local S3 test kit

> [!CAUTION]
>
> This kit is for testing the Local Object storage integration.

The kit runs a standalone **ISG Pro** in Docker, connected to iconik, with two storages:

- a **FILE storage**: a directory of the Docker host, that iconik ingests from, archives from and
  restores to
- a **Local S3 storage**: a bucket of your S3-compatible server, used as an archive

iconik never talks to your S3 server: the gateway does, from inside your network. The keys of the
bucket stay on the Docker host, they are never sent to iconik.

Once it is set up, everything is done in the iconik web UI: archive, restore, scan the bucket,
delete.

## What you need

- A Linux host with Docker Engine and Docker Compose v2.
- Outbound HTTPS from the host to iconik, and access to your S3 endpoint.
- An iconik domain with ISG Pro enabled, and an admin user in it. Your iconik contact sets it up
  for you.
- An application token of that admin user: in iconik, under Admin > Settings > Application Tokens
  (`<iconik URL>/admin/site_settings/app_tokens`). The setup needs its App ID and its token.
- A bucket, and an access key and a secret key for it. Temporary credentials (a session token)
  aren't supported. The keys need to list the bucket, read, write and delete objects, upload in
  parts, and restore objects if you test cold storage classes.

## Quick start

```bash
cd local-s3-kit
cp .env.example .env    # then fill it in: ICONIK_URL, ICONIK_APP_ID, FILE_STORAGE_PATH, LOCAL_S3_*
```

Set `PUID` and `PGID` in `.env` to the owner of `FILE_STORAGE_PATH` (`id -u`, `id -g`). The gateway
runs with these ids, so it can write the restored files.

```bash
docker compose build
docker compose run --rm setup
```

The setup asks for the token and the S3 keys, and for anything that `.env` leaves empty. Then:

1. It checks the S3 server, the way the gateway talks to it: the bucket, the listing, and unless
   you say no, an upload, a multipart upload, ranged downloads and deletes of two test objects.
2. It shows what it creates in iconik, and asks before it creates anything.
3. It creates the FILE storage, the Local S3 storage and the storage gateway that has both.
4. It writes the configuration of the gateway into `config/`: the `config.ini`, and the token and
   the keys in `config/secrets/` (files only your user can read).

Start the gateway, and wait until iconik sees it online:

```bash
docker compose up -d isg
docker compose run --rm setup status --wait 300
```

Running the setup again is safe: it reuses what it made before.

## Commands

| Command | What it does |
| --- | --- |
| `docker compose run --rm setup` | Sets everything up, see above |
| `docker compose run --rm setup preflight` | Only checks an S3 server, nothing is created |
| `docker compose run --rm setup status` | The gateway and its storages, as iconik sees them |
| `docker compose run --rm setup add-s3` | Adds another Local S3 storage (another bucket or prefix) to the gateway |
| `docker compose run --rm setup add-s3 --storage-id <id>` | Adds a Local S3 storage made in the iconik web UI to the gateway (the web UI can only add Local S3 storages to gateway clusters for now) |
| `docker compose run --rm setup set-s3-keys <storage id>` | Replaces the keys of a Local S3 storage. The gateway uses them at once. |
| `docker compose run --rm setup teardown` | Deletes the gateway and the storages the kit made from iconik, moves their mapped collections to the recycle bin, clears their files and moves the assets that have no other files to the recycle bin, then removes the local configuration. The objects in the bucket and the files of the FILE storage stay. Stop the gateway first. iconik marks the files of a deleted storage missing in the background: if that takes longer than `--wait` (600 seconds per storage), run the teardown again later to finish. |
| `docker compose logs -f isg` | The log of the gateway, also kept in `logs/` |

`docker compose run --rm setup --help` lists the environment variables, for a setup without
questions (`--non-interactive`).

## What to test

The test assets go into the FILE storage: copy files into `FILE_STORAGE_PATH`, the gateway finds
them and adds them to iconik. Then, in the iconik web UI:

- [ ] **Archive** assets to the Local S3 storage. Check the objects in the bucket.
- [ ] **Restore** archived assets to the FILE storage.
- [ ] **Scan** the bucket: put objects into it with your own tools, and scan the Local S3 storage
      from its page in iconik. The objects show up as archived assets, and every directory as a
      collection.
- [ ] **Delete** archived files in iconik: their objects are deleted from the bucket, unless the
      storage doesn't allow deletes.
- [ ] **Large files** (several GB, the gateway uploads in parts of 50 MiB), **many small files**,
      deep directories, and names with spaces and non-ASCII characters.
- [ ] **Cold storage classes**, if your server has them: restore of objects that need a restore
      request before they can be read.
- [ ] **TLS** with the certificate your customers would use.

Please tell us about anything that fails or looks wrong, with the time it happened, the asset, and
the log of the gateway (`logs/`).

## Troubleshooting

**The S3 checks fail with a TLS error.** If the certificate of your server is signed by a private
CA, put the CA certificate (PEM or DER: `.crt`, `.pem`, `.cer` or `.der`) into `certs/` and run
the setup again. The setup says `Trusting the CA certificates of /certs` when it found one. The
gateway trusts it too. A self-signed certificate (`self-signed certificate` in the error) is its
own CA: fetch it from the server, and compare its fingerprint with the one the server shows in its
admin UI before you trust it.

```bash
echo | openssl s_client -connect s3.example.com:8443 -servername s3.example.com 2>/dev/null | openssl x509 > certs/s3-server.crt
openssl x509 -in certs/s3-server.crt -noout -subject -ext subjectAltName -fingerprint -sha256
```

The name in the endpoint URL must be one of the names of the certificate (`subjectAltName`).

**The S3 server runs on the Docker host.** In the container, `localhost` is the container. Use
`host.docker.internal` or the address of the host as the endpoint.

**Restores fail with "permission denied".** The gateway runs as `PUID`:`PGID` and can't write to
`FILE_STORAGE_PATH`. Set them to the owner of the directory and `docker compose up -d isg` again.

**`RequestTimeTooSkewed`.** The clocks of the Docker host and of the S3 server are too far apart,
sync them (NTP).

**The gateway isn't online.** `docker compose ps` and `docker compose logs isg`. A Local S3 storage
without keys is reported in the log as `Local S3 credentials are missing`: set them with
`setup set-s3-keys`.

**The check objects.** The write check uploads `.iconik-isg-kit-check-*` objects into the storage
path and deletes them. On a versioned bucket their old versions stay.

## Known limits of this preview

- A Local S3 storage is an archive storage.
- Files move between the Local S3 storage and the FILE storage of the same gateway. Transfers
  between Local S3 and cloud storages aren't available yet.
- The web UI can't add a Local S3 storage to a standalone gateway yet: use `setup add-s3`.

## Files

| Path | What it is |
| --- | --- |
| `.env` | The settings of the kit |
| `config/config.ini` | The configuration of the gateway, written by the setup. Your changes are kept. |
| `config/secrets/` | The iconik token (`auth-token`) and the keys of each Local S3 storage (`s3-<storage id>`) |
| `config/kit-state.json` | What the setup made in iconik |
| `data/` | The local database of the gateway. Keep it, without it the gateway scans everything again. |
| `logs/` | The log of the gateway |
| `certs/` | CA certificates to trust |
