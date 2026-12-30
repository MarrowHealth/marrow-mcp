#!/usr/bin/env bash
# Updates one running copy of the open source server, by hand, on the
# machine it runs on. It never runs without --yes-deploy. Look first with
# --dry-run. The default base is 0.4.6. The older 084068c host needs explicit selection.
#
# This is not how a version reaches other people. They get it from a
# release (PyPI, Docker, the MCP registry).
#
#   bash deploy/deploy.sh --dry-run
#   bash deploy/deploy.sh --yes-deploy
#
# Nothing in the data folder is opened or changed by this script.
set -euo pipefail

TAG=191
SERVICE="${MARROW_SERVICE:-marrow-selfhost}"
LIVE="${MARROW_FOLDER:-/root/marrow-server}"
HEALTH="${MARROW_HEALTH:-http://127.0.0.1:8800/health}"
# name in the live folder | file, from here | its hash | the hash live now (4baf0e2, the released 0.4.6 file)
FILES="
marrow_server.py ../marrow_server.py fbab6cc67bd2bec598a215c397c6d513936086ddd7dd63e168127e09f80c62c3 4f2577558bbb64a7fb04b79d4425604007255aa40ac7970468b2235357025d85
"
SAME=""
# Only this verified historical checkout is eligible for the legacy migration.
case "${MARROW_STANDALONE_BASE:-0.4.6}" in
  0.4.6) ;;
  084068c)
    FILES="${FILES% *} afa1d3be6f9dd4844eee18db28e1874faa0f21ae59bec6e248bffef4b55ea7bf"
    ;;
  *) echo "Unknown standalone revision" >&2; exit 2 ;;
esac
BACK=""
BACK_FILES=""
loads() { "$PY" -B ../marrow_server.py --help; }
after() { :; }

# ---- from here on the same in all three deploy scripts ----

usage() {
  echo "usage: $0 --dry-run      check everything, print what would happen, change nothing"
  echo "       $0 --yes-deploy   do it"
  exit 2
}
[ $# -eq 1 ] || usage
case "$1" in
  --dry-run) DRY=1 ;;
  --yes-deploy) DRY=0 ;;
  *) usage ;;
esac

# The test puts made-up folders under a root of its own.
ROOT="${MARROW_DEPLOY_TEST_ROOT:-}"
LIVE="$ROOT$LIVE"
[ -z "$BACK" ] || BACK="$ROOT$BACK"
BACKUP="$LIVE/backups/$(date -u +%Y%m%d-%H%M%S)-$TAG"
PY="${PY:-/usr/bin/python3}"
HERE="$(cd "$(dirname "$0")" && pwd)"

stop() { echo "STOP: $*" >&2; echo "Nothing was changed." >&2; exit 1; }
sha() {
  if [ ! -f "$1" ]; then echo missing; return; fi
  if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1
}
rows() { echo "$1" | grep -v '^ *$' || true; }

echo "== 1. The new files are whole, and this machine's python loads them"
while read -r name from new old; do
  [ "$(sha "$HERE/$from")" = "$new" ] || stop "$from is not the version this script was written for"
done <<< "$(rows "$FILES")"
(cd "$HERE" && loads) >/dev/null || stop "the new version does not load with $PY"
echo "   ok"

echo "== 2. What is live is what we think it is"
all_new=1; bad=0
while read -r name from new old; do
  is="$(sha "$LIVE/$name")"
  [ "$is" = "$new" ] || all_new=0
  if [ "$is" != "$old" ] && [ "$is" != "$new" ]; then
    echo "   $name: live is $is, expected $old"; bad=1
  elif [ "$is" = "$new" ] && [ "$old" != "$new" ]; then
    echo "   $name: already the new one"
  fi
done <<< "$(rows "$FILES")"
while read -r name want; do
  [ -n "$name" ] || continue
  is="$(sha "$LIVE/$name")"
  [ "$is" = "$want" ] || { echo "   $name: live is $is, expected $want"; bad=1; }
done <<< "$(rows "$SAME")"
[ $bad = 0 ] || stop "the live files are not the ones the way back was made for. Find out why first."
if [ $all_new = 1 ]; then echo "   The new version is already in place. Nothing to do."; exit 0; fi
echo "   ok"

if [ -n "$BACK" ]; then
  echo "== 3. The way back is ready in $BACK"
  while read -r name want; do
    [ "$(sha "$BACK/$name")" = "$want" ] || stop "$BACK/$name is missing or not the right version. Put the way back there first (server/connect/README.md)."
  done <<< "$(rows "$BACK_FILES")"
  echo "   ok"
fi

way_back() {
  echo
  echo "---- to go back, run exactly this ----"
  if [ -n "$BACK" ]; then
    while read -r name want; do echo "cp $BACK/$name $LIVE/$name"; done <<< "$(rows "$BACK_FILES")"
  else
    while read -r name from new old; do
      [ "$old" = missing ] || echo "cp -p $BACKUP/$name $LIVE/$name"
    done <<< "$(rows "$FILES")"
  fi
  echo "systemctl restart $SERVICE"
  echo "sleep 5"
  echo "systemctl is-active $SERVICE"
  echo "curl -fsS $HEALTH"
  echo "--------------------------------------"
}

if [ $DRY = 1 ]; then
  echo "== Dry run. This is what --yes-deploy would do:"
  echo "mkdir -p $BACKUP"
  while read -r name from new old; do
    [ "$old" = missing ] || echo "cp -p $LIVE/$name $BACKUP/$name"
  done <<< "$(rows "$FILES")"
  while read -r name from new old; do echo "cp $HERE/$from $LIVE/$name"; done <<< "$(rows "$FILES")"
  echo "systemctl restart $SERVICE"
  echo "curl -fsS $HEALTH"
  way_back
  echo "Nothing was changed."
  exit 0
fi

echo "== Backup in $BACKUP"
(umask 077; mkdir -p "$BACKUP")
while read -r name from new old; do
  [ -f "$LIVE/$name" ] || continue
  cp -p "$LIVE/$name" "$BACKUP/$name"
  [ "$(sha "$BACKUP/$name")" = "$(sha "$LIVE/$name")" ] || stop "the backup of $name is not whole"
done <<< "$(rows "$FILES")"

# From here on something is changed, so whatever happens the way back is printed.
trap 'code=$?; [ $code = 0 ] || { echo; echo "IT DID NOT FINISH. Go back now, or find out why."; way_back; }; exit $code' EXIT

echo "== Copy"
while read -r name from new old; do
  cp "$HERE/$from" "$LIVE/$name"
  [ "$(sha "$LIVE/$name")" = "$new" ] || { echo "$name did not arrive whole"; exit 1; }
  echo "   $name"
done <<< "$(rows "$FILES")"

echo "== Restart $SERVICE"
systemctl restart "$SERVICE"
healthy=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  sleep "${MARROW_DEPLOY_TEST_PAUSE:-2}"
  if systemctl is-active --quiet "$SERVICE" && curl -fsS -m 5 "$HEALTH"; then healthy=1; break; fi
done
echo
[ $healthy = 1 ] || { echo "$SERVICE does not answer at $HEALTH"; exit 1; }
echo "== Live and answering."
after
way_back
