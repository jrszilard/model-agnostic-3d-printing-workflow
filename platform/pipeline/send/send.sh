#!/usr/bin/env bash
# send.sh [--host HOST] [--storage usb|local] [--name FILE] [--start] [--retry|--reconcile]
#         [--foreground] <handoff-selected .gcode|.bgcode>. Default: supervised, stage only.
set -euo pipefail
umask 077
SELF=$(readlink -f "$0"); HERE=$(dirname "$SELF"); STATE="$HERE/send_state.py"
die(){ echo "REFUSING: $2" >&2; exit "$1"; }
sha(){ sha256sum < "$1" | cut -d' ' -f1; }
HOST=''; STORAGE=''; NAME=''; START=0; RETRY=0; READONLY=0; FG=0; WIRE=''
while (($#)); do case "$1" in
  --host) HOST=${2:?missing host}; shift;; --name) NAME=${2:?missing name}; shift;;
  --storage) STORAGE=${2:?missing storage}; shift;; --start) START=1;;
  --foreground) FG=1;; --retry) RETRY=1;; --reconcile) READONLY=1;;
  --no-idle-check) : ;; # compatibility only; never bypass readback
  -*) die 2 "unknown option $1";; *) [ -z "$WIRE" ] || die 2 'expected one file'; WIRE=$1;;
esac; shift; done
[ -f "$WIRE" ] || die 2 'expected the G-code path printed by handoff.sh'
PLATE=$(realpath "$(dirname "$WIRE")"); WIRE="$PLATE/$(basename "$WIRE")"
GCODE="$PLATE/plate_1.gcode"; HD="$PLATE/handoff.txt"; ATTEMPT="$PLATE/send-attempt.json"
python3 "$HERE/../plate_scope.py" check "$PLATE" || exit 18
[ -f "$HD" ] || die 8 'no handoff.txt; present an exact handoff first'
HSHA=$(sha "$HD"); [[ ${SEND_HANDOFF_SHA:-$HSHA} == "$HSHA" ]] || die 11 'handoff changed since launch'
ASCII_SHA=$(sha "$GCODE") || die 11 'missing verified ASCII'
grep -Fqx "gcode_sha=$ASCII_SHA" "$HD" || die 11 'ASCII G-code changed after handoff'
SHA=$(python3 "$STATE" checked "$WIRE") || exit 12
if ((!READONLY)); then [[ ${APPROVED:-0} == 1 ]] || die 9 'fresh human APPROVED=1 required for upload (including staging)'; fi
[ -f "$PLATE/verify_slice.txt" ] || die 7 'no verify_slice.txt; run verify-slice first'
[[ $(<"$PLATE/verify_slice.txt") == PASS ]] || die 7 'verify-slice must be PASS; FORCE is not a bypass'
python3 "$HERE/../plate_inventory.py" bound "$PLATE" --gcode "$GCODE" || exit 19
CONF=$(realpath -m "${PRUSALINK_ENV:-$HOME/.config/3d-printing-workflow/prusalink.env}")
# shellcheck disable=SC1090
if [ -f "$CONF" ]; then source "$CONF"; fi
HOST=${HOST:-${PRUSALINK:-coreone.lan}}; STORAGE=${STORAGE:-${PRUSALINK_STORAGE:-usb}}
EXT=${WIRE##*.}
if ((READONLY)) && [[ -e $ATTEMPT || -e $PLATE/sent.json ]]; then
  previous=$(python3 "$STATE" destination "$PLATE" "$HOST" "$STORAGE") || exit 4
  [[ -z $NAME || $NAME == "$previous" ]] || die 4 'name differs from recorded destination'
  NAME=$previous
fi
NAME=${NAME:-plate-${SHA:0:12}.$EXT}
[[ $HOST =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*(:[0-9]+)?$ && $STORAGE =~ ^(usb|local)$ ]] || die 2 'invalid host/storage'
[[ $NAME =~ ^[[:alnum:]][[:alnum:]_.-]*$ && $NAME == *."$EXT" ]] || die 2 "use a simple filename ending in .$EXT"
if ((!READONLY)); then
  [[ ! -e $PLATE/sent.json && ! -L $PLATE/sent.json ]] || die 4 'receipt exists; do not resend'
  if [[ -e $ATTEMPT || -L $ATTEMPT ]]; then ((RETRY)) || die 4 'prior attempt; use --reconcile, not another send'; fi
fi
# Preserve the plate/profile notice on both ASCII and binary handoffs; inspect only verified ASCII.
HF=$(grep -m1 -aoE 'M862\.1 [^;]*F[01]' "$GCODE" | grep -oE 'F[01]$' || :)
if [[ -n $HF ]]; then
  case ${PRUSALINK_NOZZLE:-} in HF*) FIT=F1;; '') FIT=unknown;; *) FIT=F0;; esac
  [[ $HF == "$FIT" ]] || echo "NOTE: plate declares $HF; recorded fitted nozzle is ${PRUSALINK_NOZZLE:-unknown}. Check the profile before printing." >&2
fi
mkdir -p "$PLATE/transfers"
if ((!FG && !READONLY)); then
  [[ -r $CONF ]] || die 2 'detached service requires credentials in PRUSALINK_ENV; use --foreground for shell-only credentials'
  RUN=$(mktemp -d "$PLATE/transfers/run.XXXXXXXX")
  UNIT="prusalink-send-$(printf '%s' "$PLATE" | sha256sum | cut -c1-24)"
  args=(--foreground --host "$HOST" --storage "$STORAGE" --name "$NAME"); ((!START)) || args+=(--start); ((!RETRY)) || args+=(--retry)
  # Fixed unit per plate; no --wait/--pipe, inherited caller deadline or service restart.
  systemd-run --user --collect --service-type=exec --unit="$UNIT" --working-directory="$PWD" \
    --property=RuntimeMaxSec=infinity --property=Restart=no --property="StandardOutput=append:$RUN/worker.log" \
    --property="StandardError=append:$RUN/worker.log" --setenv=APPROVED --setenv="PRUSALINK_ENV=$CONF" \
    --setenv="SEND_HANDOFF_SHA=$HSHA" --setenv="SEND_RUN=$RUN" -- "$SELF" "${args[@]}" "$WIRE" || die 4 'service not launched; no foreground fallback'
  echo "Queued (not a receipt): $UNIT.service; logs: $RUN; success requires $PLATE/sent.json"; exit 0
fi
RUN=${SEND_RUN:-$(mktemp -d "$PLATE/transfers/run.XXXXXXXX")}
# Serialize the actual mutation, including its GETs and receipt. Do not wait to replay a stale send.
exec 9>"$PLATE/transfers/send.lock"; if ((!READONLY)); then flock -n 9 || die 4 'another sender holds the plate lock'; fi
AUTH=(); if [[ -n ${PRUSALINK_PASSWORD:-} ]]; then AUTH=(--digest -u "${PRUSALINK_USER:-maker}:$PRUSALINK_PASSWORD")
elif [[ -n ${PRUSALINK_KEY:-} ]]; then AUTH=(-H "X-Api-Key: $PRUSALINK_KEY"); else die 2 'missing PrusaLink credentials'; fi
API="http://$HOST/api/v1"; DEST="files/$STORAGE/$NAME"; SIZE=$(stat -c %s "$WIRE")
record(){ python3 "$STATE" "$1" "$WIRE" "$HOST" "$STORAGE" "$NAME" "$START" "$SHA" "$HSHA" "$RUN"; }
get(){ local code
  code=$(curl -q -gsS --noproxy '*' --max-time 15 "${AUTH[@]}" -o "$OBS/$1.json" -w '%{http_code}' "$API/$2") || code=000
  printf '%s\n' "$code" > "$OBS/$1.http"
}
observe(){
  local OBS; OBS=$(mktemp -d "$RUN/readback.$(date -u +%s).XXXXXX") || return 1
  get status status; get job job; get transfer transfer; get file "$DEST"
  python3 "$STATE" observe "$OBS" "$NAME" "$STORAGE" "$SIZE" "$RETRY" | tee "$OBS/disposition"
}
if ((READONLY)); then RETRY=1; decision=$(observe); echo "GET only: $decision ($RUN); not approval to retry"; exit 0; fi
[[ ! -e $PLATE/sent.json && ! -L $PLATE/sent.json ]] || die 4 'receipt exists; do not resend'
if ((RETRY)); then record same || die 4 'retry must reconcile the exact original intent';
elif [[ -e $ATTEMPT || -L $ATTEMPT ]]; then die 4 'prior attempt needs reconciliation and fresh approval'; fi
# Stable private copy: late path replacement must never change what curl reads.
SNAP=$(mktemp "$RUN/payload.XXXXXXXX"); MON=''
cleanup(){ [[ -z $MON ]] || kill "$MON" 2>/dev/null || :; rm -f "$SNAP"; }; trap cleanup EXIT
cp -- "$WIRE" "$SNAP"; [[ $(sha "$SNAP") == "$SHA" ]] || die 11 'payload changed before upload'
decision=$(observe); echo "Before PUT: $decision"; [[ $decision == clear ]] || die 4 "no upload: $decision"
[[ $(sha "$HD") == "$HSHA" ]] || die 11 'handoff changed before upload'
python3 "$HERE/../plate_scope.py" check "$PLATE" || exit 18
printf '%s\n' "$ASCII_SHA" > "$RUN/ascii.sha"
record mark  # survives process death or a lost final response; never an approval or a receipt
HDR=(-H 'Content-Type: application/octet-stream' -H 'Overwrite: ?0'); ((!START)) || HDR+=(-H 'Print-After-Upload: ?1')
IP=$(getent ahostsv4 "${HOST%%:*}" | awk 'NR==1 {print $1}' || :); PORT=80; [[ $HOST != *:* ]] || PORT=${HOST##*:}
if [[ -n $IP ]] && command -v ss >/dev/null; then
  (exec 9>&-; while :; do date -u +%FT%TZ; ss -tin dst "$IP:$PORT"; sleep 2; done) > "$RUN/socket.log" 2>&1 & MON=$!
fi
# No blind retry and no total transfer deadline. A full minute without useful progress is ambiguous.
rc=0; curl -q -gS --noproxy '*' --connect-timeout 15 --speed-time 60 --speed-limit 1 "${AUTH[@]}" "${HDR[@]}" \
  -o "$RUN/response.body" -w '%{http_code} %{size_upload} %{time_total} %{speed_upload}\n' \
  --upload-file "$SNAP" "$API/$DEST" > "$RUN/http-bytes-seconds-Bps.txt" 2> "$RUN/progress.log" || rc=$?
printf '%s\n' "$rc" > "$RUN/curl.exit"; read -r code bytes _ < "$RUN/http-bytes-seconds-Bps.txt" || code=000
# Retain readback even for 409, 408, transport failure or lost response. Never turn these into success.
after=$(observe)
# A successful start can be visible as a file briefly before Buddy exposes its job ID.
if ((START)) && [[ $rc == 0 && $code =~ ^20[014]$ ]]; then
  for _ in 1 2 3; do [[ $after == matching-active-job ]] && break; sleep 1; after=$(observe); done
fi
echo "After PUT: curl=$rc HTTP=$code readback=$after; logs: $RUN"
[[ $rc == 0 && $code =~ ^20[014]$ && $bytes == "$SIZE" ]] || die 4 'uncertain/failed transfer; inspect readback; no automatic retry'
if ((START)); then [[ $after == matching-active-job ]] || die 4 'start not confirmed; do not resend';
else [[ $after == present-same-name-size ]] || die 4 'staged file not confirmed; do not resend'; fi
record receipt  # approved_env_was_set is not human attestation
rm -f "$ATTEMPT"; echo "uploaded: $NAME -> $STORAGE; receipt: $PLATE/sent.json"
