#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
# Remove a Library from production: its database, its files and its entry in the
# Library registry (or the server's own registry of invited people, account_libraries.py).
#
# Without --apply it only reports what would go: the Library's devices, logins,
# Projects, sources, review cards, shared-Project links and the size of its files.
# With --apply it first keeps a copy (a database dump and an archive of the files)
# in /root/thoughts-library-<name>-removed-<UTC time>/ (root only), takes the
# Library out of the registry, restarts the services, then drops the database (or
# the person's schema in the accounts database) and removes the files. The copy is
# all that is left afterwards; delete it yourself when it is no longer needed.
#
# A Library with a live shared-Project link is refused: stop sharing first.
# The default Library cannot be removed.
set -euo pipefail

usage() {
  echo "usage: $0 NAME [--apply]" >&2
  echo "  NAME: the Library's ID (deploy/fedora/LIBRARIES.md, thoughts-admin list-libraries), not 'default'" >&2
  exit 2
}

NAME=${1:-}
APPLY=false
[[ $# -gt 0 ]] && shift
while [[ $# -gt 0 ]]; do
  case $1 in
    --apply) APPLY=true ;;
    *) usage ;;
  esac
  shift
done
[[ ${NAME} =~ ^[a-z][a-z0-9-]{1,31}$ && ${NAME} != default ]] || usage
if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root (sudo)." >&2
  exit 2
fi

PROD_ROOT=/srv/thoughts
ENV_FILE=/etc/thoughts/server.env
REGISTRY=/etc/thoughts/libraries.json
ACCOUNTS=$(sed -n 's/^THOUGHTS_ACCOUNT_LIBRARIES_FILE=//p' "${ENV_FILE}" | tail -1)
SERVICES=(thoughts-api thoughts-worker thoughts-export-worker thoughts-anchor-worker thoughts-review-worker)
SYSTEM_PYTHON=/usr/bin/python3
STAMP=$(date --utc +%Y%m%dT%H%M%SZ)
KEEP=/root/thoughts-library-${NAME}-removed-${STAMP}

# Which registry lists it, and its root and database: "<registry> <root> <database> <schema or ->".
entry=$("${SYSTEM_PYTHON}" -I - "${NAME}" "${REGISTRY}" "${ACCOUNTS}" <<'PY'
import json, os, sys
from urllib.parse import urlsplit, parse_qs
name, *registries = sys.argv[1:]
for path in registries:
    if not path or not os.path.exists(path):
        continue
    for item in json.load(open(path))["libraries"]:
        if item.get("id") != name:
            continue
        url = urlsplit(item["database_url"].replace("postgresql+psycopg", "postgresql", 1))
        database = url.path.lstrip("/")
        schema = "-"
        for option in parse_qs(url.query).get("options", []):
            if option.startswith("-csearch_path="):
                schema = option.split("=", 1)[1]
        print(path, item["root"], database, schema)
        sys.exit(0)
sys.exit(1)
PY
) || { echo "No Library ${NAME} in ${REGISTRY}${ACCOUNTS:+ or ${ACCOUNTS}}." >&2; exit 1; }
read -r LISTED_IN ROOT DATABASE SCHEMA <<<"${entry}"
[[ ${ROOT} == "${PROD_ROOT}/libraries/"* ]] || { echo "Unexpected root ${ROOT}; not removing it." >&2; exit 1; }
[[ ${DATABASE} =~ ^[a-z0-9_]+$ && ( ${SCHEMA} == - || ${SCHEMA} =~ ^lib_acct_[0-9a-f]{12}$ ) ]] ||
  { echo "Unexpected database ${DATABASE} / schema ${SCHEMA}; not removing it." >&2; exit 1; }

psql_in() { # database, SQL -> rows; the schema, when the Library has one, comes first in the search path
  local options=()
  [[ ${SCHEMA} != - ]] && options=(-c "SET search_path TO ${SCHEMA}")
  runuser -u postgres -- psql -X -qAt -d "$1" "${options[@]}" -c "$2"
}
count() { # table, condition
  local exists
  exists=$(psql_in "${DATABASE}" "SELECT to_regclass('$1') IS NOT NULL")
  [[ ${exists} == t ]] && psql_in "${DATABASE}" "SELECT count(*) FROM $1 WHERE $2" || echo 0
}

echo "Library:      ${NAME} (listed in ${LISTED_IN})"
if [[ ${SCHEMA} == - ]]; then echo "Database:     ${DATABASE}"; else echo "Database:     schema ${SCHEMA} of ${DATABASE}"; fi
echo "Files:        ${ROOT} ($(du -sh "${ROOT}" 2>/dev/null | cut -f1 || echo missing))"
echo "Devices:      $(count devices "enabled")"
logins=none
if [[ $(psql_in "${DATABASE}" "SELECT to_regclass('web_logins') IS NOT NULL") == t ]]; then
  logins=$(psql_in "${DATABASE}" "SELECT coalesce(string_agg(username, ', '), 'none') FROM web_logins")
fi
echo "Logins:       ${logins}"
echo "Projects:     $(count entities "entity_type = 'library_project' AND NOT deleted")"
echo "Sources:      $(count source_files "NOT deleted")"
echo "Review cards: $(count entities "entity_type = 'review_card' AND NOT deleted")"
echo "Comments:     $(count entities "entity_type IN ('logical_comment', 'document_feedback') AND NOT deleted")"
live_links=$(count project_links "status IN ('seeding', 'active')")
echo "Shared-Project links (live): ${live_links}"
if [[ ${live_links} != 0 ]]; then
  echo "This Library shares a Project or has one shared with it; stop sharing first (unshare-project)." >&2
  exit 1
fi
if [[ ${APPLY} != true ]]; then
  echo
  echo "Report only. Run again with --apply to remove it; a copy is kept in ${KEEP}/ first."
  exit 0
fi

echo "== Copy (root only)"
install -d -m 0700 "${KEEP}"
if [[ ${SCHEMA} == - ]]; then
  runuser -u postgres -- pg_dump --format=custom "${DATABASE}" >"${KEEP}/database.dump"
else
  runuser -u postgres -- pg_dump --format=custom --schema="${SCHEMA}" "${DATABASE}" >"${KEEP}/database.dump"
fi
[[ -d ${ROOT} ]] && tar -C "$(dirname "${ROOT}")" -czf "${KEEP}/files.tar.gz" "$(basename "${ROOT}")"
chmod 0600 "${KEEP}"/*
ls -l "${KEEP}"

echo "== Registry"
"${SYSTEM_PYTHON}" -I - "${LISTED_IN}" "${NAME}" <<'PY'
import json, os, sys
path, name = sys.argv[1:3]
document = json.load(open(path))
document["libraries"] = [item for item in document["libraries"] if item.get("id") != name]
temporary = path + ".tmp"
with open(temporary, "w", encoding="utf-8") as output:
    json.dump(document, output, indent=2)
    output.write("\n")
os.replace(temporary, path)
print("removed", name, "from", path)
PY
[[ ${LISTED_IN} == "${REGISTRY}" ]] && chown root:thoughts "${REGISTRY}" && chmod 0640 "${REGISTRY}"
[[ ${LISTED_IN} != "${REGISTRY}" ]] && chown thoughts:thoughts "${LISTED_IN}"

echo "== Restart (the services stop using it)"
systemctl restart "${SERVICES[@]/%/.service}"
for _ in $(seq 1 60); do
  curl -fsS --max-time 5 http://127.0.0.1:8080/v1/health >/dev/null && break
  sleep 2
done
curl -fsS --max-time 5 http://127.0.0.1:8080/v1/health >/dev/null || { echo "The API did not come back" >&2; exit 1; }

echo "== Database"
if [[ ${SCHEMA} == - ]]; then
  runuser -u postgres -- dropdb "${DATABASE}"
  echo "dropped ${DATABASE}"
else
  runuser -u postgres -- psql -X -q -d "${DATABASE}" -c "DROP SCHEMA ${SCHEMA} CASCADE"
  echo "dropped schema ${SCHEMA} of ${DATABASE}"
fi

echo "== Files"
rm -rf -- "${ROOT}"
rm -f -- "/root/thoughts-library-${NAME}-devices.json" "/root/thoughts-library-${NAME}-invite.txt"
echo "removed ${ROOT}"
echo
echo "Library ${NAME} removed. Its copy: ${KEEP}/ (database.dump, files.tar.gz)."
