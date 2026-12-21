# envwatch production deployment

envwatch is deployed from images, like the platform: the server needs Docker, `docker-compose.yml` and `.env`. No
source code and nothing built on the server. The platform itself is deployed as its own repository describes
(`docs/prod-deployment.md` there).

envwatch is not only a set of services: the monthly run is a job that `cron` starts with `docker compose run`. So
this runbook uses the `docker compose` command line on the server.

1. [Images](#1-images)
2. [Prepare](#2-prepare)
3. [Install](#3-install)
4. [First data](#4-first-data)
5. [Connect the platform](#5-connect-the-platform)
6. [Schedule the monthly run](#6-schedule-the-monthly-run)
7. [Long jobs](#7-long-jobs)
8. [Change the settings](#8-change-the-settings)
9. [Upgrade and roll back](#9-upgrade-and-roll-back)
10. [Back up and restore](#10-back-up-and-restore)
11. [Security](#11-security)

## 1. Images

CI (`.github/workflows/images.yml`) tests the code and pushes three images on every push to `nema-integration`
and every `v*` tag:

| Image | What |
|---|---|
| `ghcr.io/fox-craft/envwatch` | The pipeline, with `config/` built in |
| `ghcr.io/fox-craft/envwatch-nginx` | The one published port, and the month-swipe viewer |
| `ghcr.io/fox-craft/envwatch-rustfs-init` | Creates the bucket and the read-only key |

The other services use third-party images at the versions pinned in `docker-compose.yml`.

Tags: `latest` (head of `nema-integration`), `nema-integration`, `sha-<short>`, and `1.2.3` / `1.2` for `v1.2.3`.
In production set `ENVWATCH_TAG` to a `sha-` or version tag, so that an upgrade happens only when you choose it.

After the first push, check that the three packages exist under the organisation's **Packages** on GitHub. New
packages are private: make them public, or log the server in once with a token that has `read:packages`:

```bash
docker login ghcr.io -u <github-user>      # paste the token when asked for a password
```

## 2. Prepare

| Item | Recommendation |
|---|---|
| Server | The platform's server, or a second one on the same private network |
| Size | 4 CPU, 16 GB RAM, 200 GB SSD to start; watch the RustFS volume |
| Software | Docker Engine with Compose v2 |
| Outbound | HTTPS to `ghcr.io`, Docker Hub, `earth-search.aws.element84.com` and its S3 bucket |
| Inbound | Nothing from the internet. Only the platform host reaches envwatch's port |
| Processor | x86-64. STAC Browser has no arm64 image |

## 3. Install

From a checkout on your own machine, copy the two files to the server:

```bash
ssh user@server 'sudo mkdir -p /opt/envwatch && sudo chown $USER /opt/envwatch'
scp deploy/docker-compose.yml deploy/.env.example deploy/init-env.sh deploy/run_baseline.sh deploy/run_month.sh user@server:/opt/envwatch/
```

On the server:

```bash
cd /opt/envwatch
./init-env.sh                 # writes .env with random passwords; never overwrites
```

Edit `.env`:

```bash
ENVWATCH_TAG=sha-xxxxxxx
ENVWATCH_BIND=10.0.0.5        # the server's private address. Same server as the platform: the Docker bridge
                              # address, `ip -4 addr show docker0` (usually 172.17.0.1), NOT 127.0.0.1 (containers
                              # cannot reach it) and NOT 0.0.0.0 (Docker bypasses ufw, so it is open to the internet)
ENVWATCH_HTTP_PORT=8081       # the platform's nginx has port 80
ENVWATCH_MEM_LIMIT=8g
```

Start:

```bash
docker compose --profile job pull
docker compose up -d
docker compose ps -a                        # rustfs-init must show "Exited (0)", the rest "Up"
curl -s http://127.0.0.1:8081/healthz        # ok
```

Limit the port to the platform host. Docker bypasses `ufw`, so filter in the `DOCKER-USER` chain (and make the
rule persistent) or at the network firewall:

```bash
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 8081 ! -s <platform-ip>/32 -j DROP
```

If the two servers share no private network, put TLS in front of envwatch and use `https://` in the platform. The
S3 signature covers the host name, so that proxy must pass `Host` unchanged.

All commands below are run in `/opt/envwatch`.

## 4. First data

Either **publish the site register and process on the server**:

**1. Copy the demo sites to the server** (on your machine, from the platform repository root). The boundary files
go in a `boundaries` folder inside the install folder. A shapefile is several files, and all of them must arrive:

```bash
ssh user@server 'mkdir -p /opt/envwatch/boundaries'

rsync -av --include='demo_forests_with_tiles.*' --exclude='*' \
  volumes_v2/monitoring/config/data/ user@server:/opt/envwatch/boundaries/

ssh user@server 'ls -l /opt/envwatch/boundaries'      # .shp .shx .dbf .prj and .cpg must all be there
```

The trailing `/` after `data` matters: it copies the folder's contents. Repeat the command to resend after a
change; rsync sends only what differs. For another boundary file use its own name in `--include`, and add
`--dry-run` to see what would be sent first.

**2. Publish the register** (on the server, in `/opt/envwatch`). The demo file's fields are `NAME` (site name),
`FID` (numeric reference) and `grid_codes` (Sentinel-2 tiles):

```bash
docker compose run --rm -v "$PWD/boundaries:/in:ro" envwatch \
  sites-publish /in/demo_forests_with_tiles.shp --name-field NAME --ref-field FID --tiles-field grid_codes
docker compose run --rm envwatch sites                       # lists the 12 demo sites if it worked
```

Give `-v` the **path** of the folder: `-v "$PWD/boundaries:/in:ro"`. A name without a `/` in front, such as
`-v boundaries:/in`, is a Docker volume, which is empty, and the command fails with "No such file or directory".
To see what the container sees: `docker compose run --rm -v "$PWD/boundaries:/in:ro" --entrypoint ls envwatch /in`.

**3. Build baselines and run the first month:**

```bash
./run_baseline.sh                                            # in the background; wait for it (section 7)
docker compose run --rm envwatch run --period 2026-11        # after the baselines
```

Publishing replaces the register; the bucket is versioned, so earlier copies are kept. Keep the `boundaries` folder: the
register itself lives in RustFS, so its backup covers it, but the boundary files are the source to rebuild it
from. For your own boundary file use its own name and field names, and a different `--type` for wetlands or water
bodies.

Or **bring results processed elsewhere**, without processing those months again:

```bash
# on the machine that has them, in its envwatch/deploy folder (use an empty export folder each time)
docker compose run --rm -v "$PWD/export:/out" envwatch export /out          # --site ... --period ... to narrow
rsync -av export/ user@server:/opt/envwatch-import/

# on the server
docker compose run --rm -v /opt/envwatch-import:/in:ro envwatch import /in
docker compose run --rm envwatch status
```

The export holds the whole site register, and importing replaces the server's. Both sides must use the same
`S3_BUCKET`. Run history stays on the old machine.

### Add or change sites later

`sites-publish` **replaces the whole register** with the sites in the file it is given, and gives every site in that
file one type (`--type`, forest by default). So to add sites, publish a file that holds the existing sites **and**
the new ones. Keep one file with all sites of a type as the master.

A site's id comes from its name (`Kalinzu` becomes `kalinzu`; a repeated name gets its `FID` added). Results,
baselines and cases are tied to that id, so:

- **Do not rename** a site that has results. It would get a new id, and the old one stops being processed.
- Keep every `FID` unique; it becomes the case's zone ID.
- A site you leave out of the file is dropped from the register. Its stored results stay in RustFS, but it is no
  longer processed or shown.

**1. Copy the new boundaries to the server**, with the same fields as the first file (`NAME`, `FID`, `grid_codes`
or your own names; tile codes you leave out are worked out for you):

```bash
rsync -av --include='new_sites.*' --exclude='*' ~/boundaries/ user@server:/opt/envwatch/boundaries/
```

**2. Merge them into the master file** (on the server, in `/opt/envwatch`). This writes `all_sites.parquet` from the
existing file and the new one, and prints the counts. Check that the total is what you expect:

```bash
docker compose run --rm -v "$PWD/boundaries:/in" --entrypoint python envwatch -c "
import geopandas as gpd, pandas as pd
a = gpd.read_file('/in/demo_forests_with_tiles.shp')
b = gpd.read_file('/in/new_sites.shp').to_crs(a.crs)
out = pd.concat([a, b], ignore_index=True)
assert out['FID'].is_unique, 'FID must be unique'
out.to_parquet('/in/all_sites.parquet')
print(len(a), '+', len(b), '=', len(out))"
```

For later additions use `all_sites.parquet` as the first file (`gpd.read_parquet('/in/all_sites.parquet')`) and
write the result back to `all_sites.parquet`. Keep a copy before overwriting it.

**3. Publish it, and check:**

```bash
docker compose run --rm -v "$PWD/boundaries:/in:ro" envwatch \
  sites-publish /in/all_sites.parquet --name-field NAME --ref-field FID --tiles-field grid_codes
docker compose run --rm envwatch sites
```

The earlier register stays in the versioned bucket. The platform shows the new sites within about five minutes.

**4. Build baselines for the new sites only,** then the next monthly run includes them:

```bash
./run_baseline.sh --site new_forest_id another_new_id        # ids as listed by `sites`
docker compose run --rm envwatch run --period 2026-11 --site new_forest_id   # optional: process a month now
```

Sites of another type (wetland, water body) cannot yet be mixed into the same register, because the type is set for
the whole file and a publish replaces the rest. Ask for an append option before adding them.

**To change a boundary,** edit it in the master file and publish again, then rebuild that site's baseline with
`./run_baseline.sh --site <id> --force`.

## 5. Connect the platform

In the platform's stack variables (Portainer), then redeploy:

| Variable | Value |
|---|---|
| `ENVWATCH_URL` | `http://10.0.0.5:8081` (envwatch's address as the platform's containers reach it) |
| `ENVWATCH_S3_ACCESS_KEY`, `ENVWATCH_S3_SECRET_KEY` | `S3_READ_ACCESS_KEY` and `S3_READ_SECRET_KEY` from envwatch's `.env`. Never the administrator key |
| `ENVWATCH_S3_BUCKET` | envwatch's `S3_BUCKET` |
| `ENVWATCH_PROXY_URL` | Optional: same as `ENVWATCH_URL`, to publish the RustFS console (section 11) |

Then sign in to the platform and open **Alerts**. The first load starts with the backend; the page shows when it
finished.

## 6. Schedule the monthly run

The platform loads results at 05:00 Uganda time, so start just after midnight on the 5th. `crontab -e`, for a
server clock in UTC (check with `date`):

```cron
17 21 4 * * cd /opt/envwatch && flock -n /tmp/envwatch.lock docker compose run --rm -T envwatch run >> /var/log/envwatch.log 2>&1
```

For a server clock on Uganda time use `17 0 5 * *`. Create the log once:

```bash
sudo touch /var/log/envwatch.log && sudo chown "$USER" /var/log/envwatch.log
```

Set `ENVWATCH_HEALTHCHECK_URL` in `.env` to be told when a run does not happen, and `ENVWATCH_ALERT_WEBHOOK` for
a message when loss is found. A run still going at 05:00 does no harm: the rest is loaded the next morning or with
**Sync now**.

## 7. Long jobs

Baselines and monthly runs take hours. `run_baseline.sh` runs them in the background, so closing the SSH session does not stop them.
It takes the options of `envwatch baseline`:

```bash
./run_baseline.sh                                  # every site, both seasons
./run_baseline.sh --site budongo kalinzu           # only these sites
./run_baseline.sh --season dry --index EVI NBR
./run_baseline.sh --help
```

| To | Run |
|---|---|
| Follow the log (the newest) | `tail -f logs/baseline.log` |
| See how it ended | `tail -n 1 logs/baseline.log`: `FINISHED SUCCESSFULLY` or `FAILED (exit code …)` |
| List failures | `grep -i failed logs/baseline.log` |
| Stop it | `docker stop envwatch-baseline` |

`run_month.sh` does the same for the monthly change detection and takes the options of `envwatch run` (note `--site`,
not `--sites`). Its log is `logs/run.log`, and the container is `envwatch-run`:

```bash
./run_month.sh                                         # previous month, every site
./run_month.sh --period 2026-11 --site budongo zulia   # one month, these sites
./run_month.sh --period 2026-11 --force                # reprocess sites already done
```

If it says Docker is not reachable (permission denied), run it with `sudo`, or let your user run Docker:
`sudo usermod -aG docker $USER` and log in again. Start jobs always the same way, with `sudo` or without: a lock file made by another user stops the script
(`Cannot open /tmp/envwatch.lock`); with no job running, `sudo rm /tmp/envwatch.lock` clears it. It refuses to start while another baseline or the scheduled run is going. A job does not restart after a reboot:
start it again without `--force`, and finished work is skipped. For several months of monthly runs, hold the
scheduled run's lock so the two never overlap:

```bash
nohup flock /tmp/envwatch.lock sh -c 'for m in 2026-05 2026-06 2026-07; do
  docker compose run --rm -T envwatch run --period "$m" || echo "$m had failures"
done' > backfill.log 2>&1 &
```

## 8. Change the settings

Thresholds, alert types and run options are in `config/settings.yaml`, built into the image. The preferred way to
change them is a commit, a new image and an upgrade, so that every server runs what is in Git.

To override on one server, store a full copy of the file in the `custom-config` volume:

```bash
docker compose run --rm -T --entrypoint cat envwatch config/settings.yaml > settings.yaml   # the built-in one
# edit settings.yaml, then
docker compose run --rm -T --entrypoint sh envwatch -c 'cat > custom/settings.yaml' < settings.yaml
```

and set `ENVWATCH_CONFIG=/app/custom/settings.yaml` in `.env`. An override replaces the whole file: compare it
with the built-in one after each upgrade. To return to the built-in settings, empty `ENVWATCH_CONFIG`.

After changing `alert_types`, run `docker compose run --rm envwatch recalibrate`. Changing a site boundary or
`resolution` requires `baseline --force` for that site.

## 9. Upgrade and roll back

Back up first (section 10). If `docker-compose.yml` changed in the release, copy the new one over. Then set
`ENVWATCH_TAG` and:

```bash
docker compose --profile job pull
docker compose up -d
```

Do not upgrade while a job is running. To roll back, set the previous tag and run the same two commands. A pgSTAC
upgrade also needs `pypgstac migrate`, and is not rolled back by changing the tag: restore the backup.

## 10. Back up and restore

```bash
docker compose exec -T database pg_dump -U envwatch -Fc envwatch > envwatch-$(date +%F).dump
docker compose stop rustfs
docker run --rm -v envwatch_rustfs:/data:ro -v "$PWD":/backup alpine tar czf /backup/rustfs-$(date +%F).tar.gz -C /data .
docker compose start rustfs
```

Copy both files off the server, and store `.env` separately and securely. To restore on an empty installation:

```bash
docker compose up -d database && sleep 20
docker compose exec -T database pg_restore -U envwatch -d envwatch --clean --if-exists < envwatch-<date>.dump
docker compose create rustfs
docker run --rm -v envwatch_rustfs:/data -v "$PWD":/backup alpine tar xzf /backup/rustfs-<date>.tar.gz -C /data
docker compose up -d
```

`docker compose down -v` **deletes** all results, baselines and the catalogue.

## 11. Security

- The STAC API, STAC Browser, viewer and tiler have **no sign-in**. Keep the port private.
- With `ENVWATCH_PROXY_URL` set on the platform, `/rustfs/console/` is reachable from the internet and protected
  only by the RustFS keys. Use HTTPS. The STAC Browser and API are not published by the platform.
- The platform gets the read-only key only.
