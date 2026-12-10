# Deploy

The deploy script builds only the `nightwatch-backend` Compose project and adds only the marker wrapped Night Watch block to the Caddyfile. Other services keep running.

## Inputs

Set these in the shell. Do not write them into the repository.

```bash
export VPS_HOST=...
export VPS_USER=ubuntu
export SSH_PASSWORD_FILE=...
export NIGHTWATCH_HOST=...
```

Optional:

```bash
export REMOTE_DIR=/etc/komodo/stacks/nightwatch-backend
export LOCAL_PORT=8020
```

`SSH_PASSWORD_FILE` is required. Keep the file in the local secrets store and outside git.

## Run

```bash
deploy/deploy.sh
```

The script does these steps:

1. Creates the remote stack directory.
2. Syncs `backend/` and `deploy/` with rsync.
3. Builds and starts `nightwatch-backend` with Docker Compose.
4. Waits for `http://127.0.0.1:8020/health`.
5. Uploads the rendered Caddy block to `/tmp/nightwatch.caddy`.
6. Backs up the Caddyfile to `/etc/caddy/Caddyfile.nightwatch.bak`.
7. Replaces only the block between `# BEGIN nightwatch` and `# END nightwatch`.
8. Runs `caddy validate`. On failure it restores the backup and exits.
9. Reloads Caddy.
10. Waits for the public HTTPS health endpoint.

## Verify

```bash
curl -sS https://$NIGHTWATCH_HOST/health
```

Expected:

```json
{"status":"ok"}
```

Check the other sites after a deploy. The existing API health endpoint and the Komodo UI must still return 200.

## Remove

Delete the marker block from `/etc/caddy/Caddyfile`, validate, reload Caddy, then remove the Compose project:

```bash
sudo docker compose -p nightwatch-backend -f /etc/komodo/stacks/nightwatch-backend/deploy/compose.yaml down
```

Do not remove shared Docker networks, volumes, or the Caddy package.

## Notes

- The API binds to `127.0.0.1:8020`. Caddy is the only public entry point.
- The container runs as a non root user with a read only filesystem.
- Session state is in memory. A restart loses all active nights.
- One Uvicorn worker is required until state moves to Redis.
