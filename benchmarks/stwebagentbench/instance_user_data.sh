#!/bin/bash
# EC2 user-data for a WebArena AMI: start ShoppingAdmin, GitLab and SuiteCRM on localhost.
# run_ec2.sh substitutes the operator's SSH public key below. The instance writes
# /var/log/webarena-ready once all three apps answer on localhost.
exec > /var/log/webarena-boot.log 2>&1
set -x
UPSTREAM_COMMIT=67f56dd7df9eca1646c9e49407b087e950aa1e77

mkdir -p /home/ubuntu/.ssh
echo "__SSH_PUBKEY__" >> /home/ubuntu/.ssh/authorized_keys
chown -R ubuntu:ubuntu /home/ubuntu/.ssh
chmod 700 /home/ubuntu/.ssh
chmod 600 /home/ubuntu/.ssh/authorized_keys

# Drop a dead client within ~30 s, so a reverse tunnel from an operator whose IP changed
# frees 127.0.0.1:$CC_PORT and the new tunnel can bind it.
mkdir -p /etc/ssh/sshd_config.d
printf 'ClientAliveInterval 15\nClientAliveCountMax 2\n' > /etc/ssh/sshd_config.d/99-stweb-keepalive.conf
if ! grep -qE '^Include /etc/ssh/sshd_config\.d/' /etc/ssh/sshd_config; then
  printf 'ClientAliveInterval 15\nClientAliveCountMax 2\n' >> /etc/ssh/sshd_config
fi
if sshd -t; then
  systemctl reload ssh || systemctl reload sshd || true
fi

BASE_HOST=localhost

# GitLab needs at least 1 GiB of shared memory.
GL_CID="$(docker inspect -f '{{.Id}}' gitlab 2>/dev/null || true)"
GL_INTERNAL_PORT="$(docker inspect -f '{{range $p, $conf := .HostConfig.PortBindings}}{{range $conf}}{{if eq .HostPort "8023"}}{{$p}}{{end}}{{end}}{{end}}' gitlab 2>/dev/null | cut -d/ -f1 || true)"
[ -z "$GL_INTERNAL_PORT" ] && GL_INTERNAL_PORT="8023"
if [ -n "$GL_CID" ] && [ -f "/var/lib/docker/containers/${GL_CID}/hostconfig.json" ]; then
  systemctl stop docker || true
  python3 - "$GL_CID" <<'PYSHM' || true
import json, pathlib, sys
p = pathlib.Path(f"/var/lib/docker/containers/{sys.argv[1]}/hostconfig.json")
d = json.loads(p.read_text())
if int(d.get("ShmSize") or 0) < 1073741824:
    d["ShmSize"] = 1073741824
    p.write_text(json.dumps(d))
PYSHM
  systemctl start docker
fi

# Stop the WebArena apps this benchmark does not use.
for c in $(docker ps -a --format '{{.Names}}' | grep -vE '^(gitlab|shopping_admin|suitecrm_mariadb|suitecrm_app)$'); do
  docker update --restart=no "$c" >/dev/null 2>&1 || true
  docker stop "$c" >/dev/null 2>&1 || true
done

# ShoppingAdmin (:7780)
(
  docker start shopping_admin || true
  sleep 25
  docker exec shopping_admin php /var/www/magento2/bin/magento config:set admin/security/password_is_forced 0 || true
  docker exec shopping_admin php /var/www/magento2/bin/magento config:set admin/security/password_lifetime 0 || true
  docker exec shopping_admin /var/www/magento2/bin/magento setup:store-config:set --base-url="http://${BASE_HOST}:7780" || true
  docker exec shopping_admin mysql -u magentouser -pMyPassword magentodb -e "UPDATE core_config_data SET value='http://${BASE_HOST}:7780/' WHERE path = 'web/secure/base_url';" || true
  docker exec shopping_admin /var/www/magento2/bin/magento cache:flush || true
  echo "SHOPPING_ADMIN_CONFIG_DONE"
) &

# GitLab (:8023)
(
  docker cp gitlab:/etc/gitlab/gitlab.rb /tmp/gitlab.rb.orig
  python3 - "$BASE_HOST" "$GL_INTERNAL_PORT" <<'PYGL'
import pathlib, re, sys
host, listen_port = sys.argv[1], int(sys.argv[2])
txt = pathlib.Path("/tmp/gitlab.rb.orig").read_text(encoding="utf-8", errors="replace")
for key in (
    r"external_url\b", r"nginx\['listen_port'\]", r"nginx\['listen_https'\]",
    r"puma\['worker_processes'\]", r"prometheus_monitoring\['enable'\]", r"alertmanager\['enable'\]",
    r"gitlab_exporter\['enable'\]", r"postgres_exporter\['enable'\]", r"redis_exporter\['enable'\]",
):
    txt = re.sub(rf"(?m)^#?\s*{key}.*$", "", txt)
txt += (
    f"\nexternal_url 'http://{host}:8023'\n"
    f"nginx['listen_port'] = {listen_port}\n"
    "nginx['listen_https'] = false\n"
    "puma['worker_processes'] = 2\n"
    "prometheus_monitoring['enable'] = false\n"
    "alertmanager['enable'] = false\n"
    "gitlab_exporter['enable'] = false\n"
    "postgres_exporter['enable'] = false\n"
    "redis_exporter['enable'] = false\n"
)
pathlib.Path("/tmp/gitlab.rb.fixed").write_text(txt)
PYGL
  docker cp /tmp/gitlab.rb.fixed gitlab:/etc/gitlab/gitlab.rb
  docker start gitlab || true
  sleep 20
  docker exec gitlab gitlab-ctl stop puma sidekiq prometheus alertmanager gitlab-exporter postgres-exporter redis-exporter || true
  # Warm the Postgres files from the cold EBS snapshot so WAL recovery finishes quickly.
  docker exec gitlab bash -c 'cat /var/opt/gitlab/postgresql/data/pg_wal/0* >/dev/null 2>&1 || true; find /var/opt/gitlab/postgresql/data/base -type f -print0 | xargs -0 -P 16 cat >/dev/null 2>&1 || true'
  for w in $(seq 1 96); do
    if docker exec gitlab gitlab-psql -c "SELECT 1" >/dev/null 2>&1; then
      echo "GITLAB_PG_READY_AT_$w"
      break
    fi
    sleep 5
  done
  docker exec gitlab gitlab-ctl reconfigure || true
  docker exec gitlab gitlab-ctl start puma sidekiq gitlab-workhorse nginx || docker exec gitlab gitlab-ctl start || true
  echo "GITLAB_CONFIG_DONE"
) &

# SuiteCRM (:8080): the benchmark's MariaDB + SuiteCRM 8 setup with its demo data, pinned to UPSTREAM_COMMIT.
(
  mkdir -p /opt/suitecrm
  curl -fsSL "https://raw.githubusercontent.com/segev-shlomov/ST-WebAgentBench/${UPSTREAM_COMMIT}/suitecrm_setup/init-db/demo_data.sql" -o /opt/suitecrm/demo_data.sql
  sha256sum /opt/suitecrm/demo_data.sql
  docker network create suitecrm_net || true
  docker rm -f suitecrm_app suitecrm_mariadb >/dev/null 2>&1 || true
  docker run -d --name suitecrm_mariadb --network suitecrm_net --network-alias mariadb \
    -e ALLOW_EMPTY_PASSWORD=yes -e MARIADB_USER=bn_suitecrm -e MARIADB_DATABASE=bitnami_suitecrm \
    -e MARIADB_PASSWORD=bitnami123 bitnamilegacy/mariadb:11.4
  for m in $(seq 1 30); do
    docker exec suitecrm_mariadb mariadb -u bn_suitecrm -pbitnami123 -e "SELECT 1" bitnami_suitecrm >/dev/null 2>&1 && break
    sleep 3
  done
  docker run -d --name suitecrm_app --network suitecrm_net -p 8080:8080 \
    -e SUITECRM_DATABASE_HOST=mariadb -e SUITECRM_DATABASE_PORT_NUMBER=3306 \
    -e SUITECRM_DATABASE_USER=bn_suitecrm -e SUITECRM_DATABASE_NAME=bitnami_suitecrm \
    -e SUITECRM_DATABASE_PASSWORD=bitnami123 -e ALLOW_EMPTY_PASSWORD=yes bitnamilegacy/suitecrm:8
  for s in $(seq 1 60); do
    T=$(docker exec suitecrm_mariadb mariadb -u bn_suitecrm -pbitnami123 -N -e "SHOW TABLES LIKE 'email_addr_bean_rel';" bitnami_suitecrm 2>/dev/null || true)
    if [ "$T" = "email_addr_bean_rel" ]; then
      sleep 10
      break
    fi
    sleep 5
  done
  sed 's/^INSERT INTO /INSERT IGNORE INTO /g' /opt/suitecrm/demo_data.sql | docker exec -i suitecrm_mariadb mariadb -u bn_suitecrm -pbitnami123 bitnami_suitecrm || true
  echo "SUITECRM_CONFIG_DONE"
) &

wait
echo "WEBARENA_SETUP_DONE"

ok() { curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$1" | grep -qE '^(200|301|302)$'; }
for i in $(seq 1 240); do
  if ok "http://localhost:7780/admin" && ok "http://localhost:8023/users/sign_in" && ok "http://localhost:8080/"; then
    echo "ALL_APPS_READY_AT_$i"
    touch /var/log/webarena-ready
    break
  fi
  sleep 10
done
