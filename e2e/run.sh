#!/usr/bin/env bash
# Runs ferryman against a real registry, database and Docker daemon, then cleans up.
set -euo pipefail

FERRYMAN=${FERRYMAN:-ferryman:e2e}
DB_IMAGE=${DB_IMAGE:-mariadb:11.4}
ID=ferryman-e2e-$$
PORT=$((20000 + $$ % 10000))
DB_PORT=$((PORT + 10000))
IMAGE=localhost:$PORT/demo/web
ROOT=$(mktemp -d "/tmp/$ID.XXXX")
APP=$ROOT/services/web

cleanup() {
  docker compose -p "$ID" -f "$APP/compose.yml" down --timeout 1 --volumes >/dev/null 2>&1 || true
  docker rm -fv "$ID-zot" "$ID-db" "$ID-hook" >/dev/null 2>&1 || true
  docker images --format '{{.Repository}}:{{.Tag}}' | grep "^$IMAGE:" | xargs -r docker image rm -f >/dev/null 2>&1 || true
  docker run --rm -v "$ROOT:/work" --entrypoint sh "$FERRYMAN" -c 'rm -rf /work/*' || true
  rmdir "$ROOT" || true
}
trap cleanup EXIT

ferryman() {
  docker run --rm --network host -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$ROOT/etc:/etc/ferryman:ro" -v "$ROOT/state:/var/lib/ferryman" \
    -v "$ROOT/services:$ROOT/services" -v "$ROOT/backup:/backup" "$FERRYMAN" "$@"
}
sign() { # tag, version written in the signature
  docker run --rm --network host -v "$ROOT/keys:/keys" -v "$ROOT/etc/docker:/etc/ferryman/docker:ro" \
    -e COSIGN_PASSWORD= --entrypoint cosign "$FERRYMAN" sign --yes --key /keys/cosign.key \
    --use-signing-config=false --tlog-upload=false --annotations "version=$2" "$(digest "$1")" >"$ROOT/sign.log" 2>&1 ||
    { cat "$ROOT/sign.log"; return 1; }
}
digest() { docker image inspect "$IMAGE:$1" --format '{{index .RepoDigests 0}}'; }
publish() { # tag, exit code of the health check, schema
  docker build -q -t "$IMAGE:$1" - >/dev/null <<EOF
FROM alpine:3.23
RUN mkdir /schema && echo '$3' > /schema/1.sql && echo $1 > /version
HEALTHCHECK --interval=1s --retries=2 CMD exit $2
CMD ["sleep", "3600"]
EOF
  docker push -q "$IMAGE:$1" >/dev/null
}
running() { docker exec "$ID-app-1" cat /version; }
expect() { # description, wanted, actual
  if [ "$2" = "$3" ]; then echo "ok   $1"; else
    echo "FAIL $1: wanted '$2', got '$3'"
    tail -20 "$ROOT/once.log"
    exit 1
  fi
}
once() { ferryman once >"$ROOT/once.log" 2>&1; }
logged() { grep -c "$1" "$ROOT/once.log" || true; }
backups() { find "$ROOT/backup" -name '*.sql.gz' | wc -l; }

mkdir -p "$APP" "$ROOT"/{etc/apps.d,etc/docker,state,backup,keys,hook}
printf 'demo-password' >"$ROOT/etc/db-password"
docker run --rm httpd:2-alpine htpasswd -nbB demo demo | sed -n 1p >"$ROOT/htpasswd"
printf '{"auths":{"localhost:%s":{"auth":"%s"}}}' "$PORT" "$(printf demo:demo | base64)" >"$ROOT/etc/docker/config.json"
export DOCKER_CONFIG=$ROOT/etc/docker
if [ -d "$HOME/.docker/cli-plugins" ]; then ln -s "$HOME/.docker/cli-plugins" "$ROOT/etc/docker/cli-plugins"; fi
cat >"$ROOT/zot.json" <<EOF
{"storage": {"rootDirectory": "/var/lib/registry"},
 "http": {"address": "127.0.0.1", "port": "$PORT", "compat": ["docker2s2"], "auth": {"htpasswd": {"path": "/htpasswd"}}}}
EOF
docker run -d --name "$ID-zot" --network host -v "$ROOT/zot.json:/etc/zot/config.json:ro" \
  -v "$ROOT/htpasswd:/htpasswd:ro" ghcr.io/project-zot/zot:v2.1.24 >/dev/null
docker run -d --name "$ID-db" -p "127.0.0.1:$DB_PORT:3306" -e MYSQL_ROOT_PASSWORD=root -e MYSQL_DATABASE=web \
  -e MYSQL_USER=web -e MYSQL_PASSWORD=demo-password "$DB_IMAGE" >/dev/null
docker run -d --name "$ID-hook" --network host -v "$ROOT/hook:/hook" --entrypoint python3 "$FERRYMAN" -c "
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        open('/hook/log', 'ab').write(body + b'\n')
        self.send_response(200); self.end_headers()
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(open('/hook' + self.path, 'rb').read())
http.server.HTTPServer(('127.0.0.1', $((PORT + 1))), H).serve_forever()" >/dev/null
docker run --rm -v "$ROOT/keys:/keys" -w /keys -e COSIGN_PASSWORD= --entrypoint cosign "$FERRYMAN" generate-key-pair 2>/dev/null
docker run --rm -v "$ROOT:/work" --entrypoint cp "$FERRYMAN" /work/keys/cosign.pub /work/etc/cosign.pub

cat >"$APP/compose.yml" <<'EOF'
services:
  app:
    image: ${WEB_IMAGE:?}
    init: true
    environment: ["PORT=${PORT}"]
  neighbour:
    image: alpine:3.23
    init: true
    command: ["sleep", "3600"]
EOF
echo "PORT=80" >"$APP/.env"
echo "http://127.0.0.1:$((PORT + 1))/" >"$ROOT/etc/webhook"
printf 'alert_after_seconds = 0\nwebhook_url_file = "/etc/ferryman/webhook"\n' >"$ROOT/etc/ferryman.toml"
cat >"$ROOT/etc/apps.d/web.toml" <<EOF
image = "$IMAGE"
compose_file = "$APP/compose.yml"
project = "$ID"
service = "app"
image_variable = "WEB_IMAGE"
schema_path = "/schema"
health_timeout_seconds = 20
keep_images = 2
[signature]
key = "/etc/ferryman/cosign.pub"
ignore_tlog = true
annotations = { version = "{tag}" }
[backup]
image = "$DB_IMAGE"
host = "127.0.0.1"
port = $DB_PORT
database = "web"
user = "web"
password_file = "/etc/ferryman/db-password"
directory = "/backup"
tls = false
keep = 3
EOF
for _ in $(seq 60); do
  docker exec "$ID-db" sh -c 'exec $(command -v mariadb || command -v mysql) -h127.0.0.1 -uweb -pdemo-password web -e "create table if not exists t (id int); insert into t values (42)"' >/dev/null 2>&1 && break
  sleep 1
done
WEB_IMAGE=unused docker compose -p "$ID" -f "$APP/compose.yml" up -d neighbour >/dev/null 2>&1
neighbour=$(docker inspect "$ID-neighbour-1" --format '{{.Id}} {{.State.StartedAt}}')

publish 1.0.0 0 a; sign 1.0.0 1.0.0; once
expect "first version is deployed" 1.0.0 "$(running)"
publish 1.1.0 0 a; sign 1.1.0 1.1.0; once
expect "new version is deployed" 1.1.0 "$(running)"
expect "database is backed up before each swap" 2 "$(backups)"
expect "backup holds the data" 1 "$(find "$ROOT/backup" -name '*before-1.1.0*' -print0 | xargs -0 docker run --rm -v "$ROOT/backup:$ROOT/backup" --entrypoint zcat "$FERRYMAN" | grep -c '(42)')"
expect "other settings in .env are kept" 1 "$(grep -c '^PORT=80$' "$APP/.env")"

publish 1.2.0 0 a; once
expect "unsigned version is refused" "1.1.0 1" "$(running) $(logged "WARNING web: cosign verify failed")"
sign 1.2.0 1.1.0; once
expect "signature for another version is refused" "1.1.0 1" "$(running) $(logged "WARNING web: cosign verify failed")"

publish 1.3.0 1 a; sign 1.3.0 1.3.0; started=$(backups); once
expect "unhealthy version is rolled back" "1.1.0 healthy" "$(running) $(docker inspect "$ID-app-1" --format '{{.State.Health.Status}}')"
once
expect "failed version is not tried again" "$((started + 1)) 0" "$(backups) $(logged swap)"

publish 1.4.0 0 b; sign 1.4.0 1.4.0; once
expect "schema change is held" 1.1.0 "$(running)"
ferryman approve web 1.4.0; once
expect "approved schema change is deployed" 1.4.0 "$(running)"

publish 1.5.0 0 b; sign 1.5.0 1.5.0
printf 'wrong' >"$ROOT/etc/db-password"; once
expect "failed backup leaves the app untouched" "1.4.0 1" "$(running) $(logged "WARNING web: database backup failed")"
printf 'demo-password' >"$ROOT/etc/db-password"; once
expect "deploys once the backup works" 1.5.0 "$(running)"
expect "only the newest backups are kept" 3 "$(backups)"

ferryman rollback web >/dev/null; once
expect "manual rollback stays in place" 1.4.0 "$(running)"

ferryman retry web
docker run --rm -v "$ROOT:$ROOT" --entrypoint python3 "$FERRYMAN" -c "
import json, re
state = json.load(open('$ROOT/state/web.json')); env = open('$APP/.env').read()
old = re.search('WEB_IMAGE=(.*)', env)[1]
new = next(image for image in state['images'] if ':1.5.0@' in image)
state['pending'] = {'old': old, 'new': new}
json.dump(state, open('$ROOT/state/web.json', 'w')); open('$APP/.env', 'w').write(env.replace(old, new))"
once
expect "interrupted swap returns to the old version" "1.4.0 1" "$(running) $(grep -c ':1.4.0@' "$APP/.env")"

other() { echo "{\"status\":\"$1\",\"version\":\"$2\"}" >"$ROOT/hook/ready"; }
echo '{"status":"UP","version":"1.4.0"}' >"$ROOT/hook/own"
ferryman retry web
printf '[rollout]\nown = "http://127.0.0.1:%s/own"\nafter = ["http://127.0.0.1:%s/ready"]\nstable_seconds = 3\n' "$((PORT + 1))" "$((PORT + 1))" >>"$ROOT/etc/apps.d/web.toml"
publish 1.6.0 0 c; sign 1.6.0 1.6.0
other UP 1.4.0; once
expect "waits for the server before it" "1.4.0 1" "$(running) $(ferryman status | grep -c 'waiting: .*:1.6.0@')"
other DOWN 1.6.0; once
expect "waits while the server before it is unhealthy" 1.4.0 "$(running)"
other UP 1.6.0; once
expect "waits until the server before it is stable" 1.4.0 "$(running)"
sleep 4; once
expect "follows a stable server without a second approval" 1.6.0 "$(running)"
sed -i 's/^after/peers/' "$ROOT/etc/apps.d/web.toml"
publish 1.7.0 0 c; sign 1.7.0 1.7.0
other DOWN 1.6.0; once
expect "stays up while another server is down" 1.6.0 "$(running)"
ferryman proceed web 1.7.0; once
expect "a person can skip the wait" 1.7.0 "$(running)"

expect "neighbour in the same project is untouched" "$neighbour" "$(docker inspect "$ID-neighbour-1" --format '{{.Id}} {{.State.StartedAt}}')"
expect "alerts reach the webhook" 1 "$(grep -c '긴급\|1.3.0' <(python3 -c "
import json
for line in open('$ROOT/hook/log'): print(json.loads(line)['text'])"))"
expect "status names the running version" 1 "$(ferryman status | grep -c 'web: .*:1.7.0@')"
echo "all end-to-end checks passed"
