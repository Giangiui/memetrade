#!/usr/bin/env bash
set -euo pipefail

# Off-site Telegram backup uploader for consistent backup_*.zip archives.
# Strictly read-only on backups/; never prints or logs tokens, URLs, or chat IDs.

BOT_DIR="${BOT_DIR:-/home/azureuser/memecoin_bot}"
BACKUP_DIR="${BACKUP_DIR:-${BOT_DIR}/backups}"
LOG_FILE="${LOG_FILE:-${BOT_DIR}/tg_backup.log}"
PAPER_ENV="${PAPER_ENV:-${BOT_DIR}/paper.env}"
TG_BACKUP_ENV="${TG_BACKUP_ENV:-/home/azureuser/.config/tg_backup.env}"
STATE_CORE="${STATE_CORE:-${BACKUP_DIR}/.last_tg_core_sent}"
STATE_MEME="${STATE_MEME:-${BACKUP_DIR}/.last_tg_memecoins_sent}"
SPLIT_THRESHOLD="${SPLIT_THRESHOLD:-$((45 * 1024 * 1024))}"
SPLIT_CHUNK_ARG="${SPLIT_CHUNK_ARG:-45M}"
INTER_PART_SLEEP="${INTER_PART_SLEEP:-5}"

FORCE_CORE=0
FORCE_MEME=0
for arg in "$@"; do
    case "$arg" in
        --force-all)
            FORCE_CORE=1
            FORCE_MEME=1
            ;;
        --force-core)
            FORCE_CORE=1
            ;;
        --force-memecoins)
            FORCE_MEME=1
            ;;
        *)
            echo "Argomento sconosciuto: $arg" >&2
            exit 2
            ;;
    esac
done

log_msg() {
    local ts
    ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    printf '[%s] %s\n' "$ts" "$1" >> "$LOG_FILE"
}

# Verify required binaries (unzip optional: falls back to python3 zipfile)
for bin in curl split sha256sum python3; do
    if ! command -v "$bin" >/dev/null 2>&1; then
        log_msg "[ERROR] Comando richiesto mancante: $bin"
        exit 1
    fi
done

if [ ! -s "$TG_BACKUP_ENV" ]; then
    log_msg "[ERROR] File env canale backup mancante o vuoto"
    exit 1
fi
if [ ! -r "$PAPER_ENV" ]; then
    log_msg "[ERROR] File env bot Telegram non leggibile"
    exit 1
fi

# Safely parse ONLY the needed keys without exporting or printing them
read_env_key() {
    local file="$1"
    local key="$2"
    python3 - "$file" "$key" <<'PYEOF'
import sys
path, target = sys.argv[1], sys.argv[2]
val = ""
with open(path, "r", encoding="utf-8") as f:
    for raw in f:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == target:
            val = v.strip().strip('"').strip("'")
sys.stdout.write(val)
PYEOF
}

TG_BOT_TOKEN="$(read_env_key "$PAPER_ENV" "TG_BOT_TOKEN")"
TG_BACKUP_CHAT_ID="$(read_env_key "$TG_BACKUP_ENV" "TG_BACKUP_CHAT_ID")"

if [ -z "$TG_BOT_TOKEN" ] || [ -z "$TG_BACKUP_CHAT_ID" ]; then
    log_msg "[ERROR] Credenziali Telegram incomplete (token o chat_id assente)"
    exit 1
fi

TMPDIR="$(mktemp -d "${BACKUP_DIR}/.tmp_tg_XXXXXX")"
trap 'rm -rf "$TMPDIR"' EXIT

START_EPOCH="$(date +%s)"
IT_SHORT_DATE="$(TZ=Europe/Rome date -d "@${START_EPOCH}" '+%d/%m %H:%M IT')"
IT_FULL_DATE="$(TZ=Europe/Rome date -d "@${START_EPOCH}" '+%d/%m/%Y %H:%M IT')"
UTC_SHORT_TIME="$(date -u -d "@${START_EPOCH}" '+%H:%M UTC')"
ROME_DOW="${ROME_DOW:-$(TZ=Europe/Rome date -d "@${START_EPOCH}" '+%u')}"   # 1=Mon .. 3=Wed .. 7=Sun
ROME_DOM="${ROME_DOM:-$(TZ=Europe/Rome date -d "@${START_EPOCH}" '+%d')}"   # 01..31
IS_MONTHLY=0
if [ "$ROME_DOM" = "01" ]; then
    IS_MONTHLY=1
fi

# Zip integrity & security check (no extraction to disk)
check_zip_integrity() {
    local zfile="$1"
    if [ ! -s "$zfile" ]; then
        return 1
    fi
    if command -v unzip >/dev/null 2>&1; then
        unzip -tqq "$zfile" >/dev/null 2>&1
    else
        python3 - "$zfile" <<'PYEOF'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "r") as zf:
    bad = zf.testzip()
    if bad is not None:
        sys.exit(1)
PYEOF
    fi
}

check_core_security() {
    local zfile="$1"
    python3 - "$zfile" <<'PYEOF'
import re, sys, zipfile
pat = re.compile(r'(^|/)(.*\.env(\..*)?|rclone\.conf|tg_backup\.env|.*\.(pem|key))$', re.IGNORECASE)
bad = []
with zipfile.ZipFile(sys.argv[1], "r") as zf:
    for name in zf.namelist():
        if pat.search(name):
            bad.append(name)
if bad:
    print("FORBIDDEN:" + ",".join(bad))
    sys.exit(1)
PYEOF
}

fmt_mb() {
    python3 -c "import sys; print(f'{int(sys.argv[1])/1048576:.2f} MB')" "$1"
}

html_escape() {
    python3 -c 'import html, sys; sys.stdout.write(html.escape(sys.argv[1], quote=False))' "$1"
}

# Retry-safe Telegram Bot API call using curl --config - (token NEVER on CLI or in logs)
tg_api_call() {
    local method="$1"
    shift
    local attempt=1
    local max_attempts=4
    local backoffs=(5 15 30)
    local resp_file="${TMPDIR}/tg_resp.json"
    local err_file="${TMPDIR}/tg_err.txt"

    while [ "$attempt" -le "$max_attempts" ]; do
        local http_code="000"
        set +e
        http_code="$(
            printf 'url = "https://api.telegram.org/bot%s/%s"\n' "$TG_BOT_TOKEN" "$method" | \
            curl -sS --config - \
                --connect-timeout 20 \
                --max-time 300 \
                --limit-rate 3M \
                -o "$resp_file" \
                -w '%{http_code}' \
                "$@" 2>"$err_file"
        )"
        local rc=$?
        set -e

        local api_ok="0"
        local retry_after="0"
        if [ "$rc" -eq 0 ] && [ "$http_code" = "200" ]; then
            api_ok="$(python3 - "$resp_file" <<'PYEOF'
import json, sys
try:
    d = json.load(open(sys.argv[1], "r", encoding="utf-8"))
    print("1" if d.get("ok") else "0")
except Exception:
    print("0")
PYEOF
)"
            if [ "$api_ok" = "1" ]; then
                return 0
            fi
        fi

        if [ "$http_code" = "429" ] && [ -s "$resp_file" ]; then
            retry_after="$(python3 - "$resp_file" <<'PYEOF'
import json, sys
try:
    d = json.load(open(sys.argv[1], "r", encoding="utf-8"))
    print(int((d.get("parameters") or {}).get("retry_after") or 0))
except Exception:
    print(0)
PYEOF
)"
        fi

        local wait_s=0
        if [ "$attempt" -lt "$max_attempts" ]; then
            wait_s="${backoffs[$((attempt - 1))]}"
            if [ "$retry_after" -gt "$wait_s" ]; then
                wait_s="$retry_after"
            fi
            log_msg "[WARN] Telegram $method tentativo ${attempt}/${max_attempts} fallito (rc=${rc}, http=${http_code}) — retry tra ${wait_s}s"
            sleep "$wait_s"
        else
            log_msg "[ERROR] Telegram $method fallito definitivamente dopo ${max_attempts} tentativi (rc=${rc}, http=${http_code})"
            return 1
        fi
        attempt=$((attempt + 1))
    done
    return 1
}

find_latest_zip() {
    local prefix="$1"
    local latest=""
    latest="$(find "$BACKUP_DIR" -maxdepth 1 -type f -printf '%f\n' 2>/dev/null \
        | grep -E "^${prefix}_[0-9]{8}_[0-9]{4}\.zip$" \
        | sort -r \
        | head -n 1 || true)"
    if [ -n "$latest" ]; then
        printf '%s/%s\n' "$BACKUP_DIR" "$latest"
    fi
}

TOTAL_BYTES_SENT=0
TOTAL_PARTS_SENT=0
SENT_TAGS=()
SUMMARY_LINES=()
RECON_CMDS=()
HAD_ERROR=0

process_archive() {
    local kind="$1"       # CORE or MEMECOINS
    local prefix="$2"     # backup_core or backup_memecoins
    local state_file="$3"
    local force="$4"

    # Schedule check for MEMECOINS (Wed=3, Sun=7, day 01, or forced) BEFORE missing-file error
    if [ "$kind" = "MEMECOINS" ] && [ "$force" -eq 0 ]; then
        if [ "$ROME_DOW" != "3" ] && [ "$ROME_DOW" != "7" ] && [ "$IS_MONTHLY" -eq 0 ]; then
            log_msg "[SKIP] ${kind}: giorno non schedulato (dow=${ROME_DOW}, dom=${ROME_DOM})"
            return 0
        fi
    fi

    local fpath
    fpath="$(find_latest_zip "$prefix")"
    if [ -z "$fpath" ]; then
        log_msg "[ERROR] Nessun archivio trovato per ${kind}"
        HAD_ERROR=1
        return 1
    fi
    local fname
    fname="$(basename "$fpath")"

    # Deduplication check
    if [ "$force" -eq 0 ] && [ -f "$state_file" ]; then
        local last_sent
        last_sent="$(cat "$state_file" 2>/dev/null || true)"
        if [ "$last_sent" = "$fname" ]; then
            log_msg "[SKIP] ${kind} (${fname}): già inviato"
            return 0
        fi
    fi

    # Integrity check
    if ! check_zip_integrity "$fpath"; then
        log_msg "[ERROR] ${kind} (${fname}): archivio ZIP corrotto o vuoto — invio bloccato"
        HAD_ERROR=1
        return 1
    fi

    # Pre-upload secret filename scan for CORE
    if [ "$kind" = "CORE" ]; then
        local sec_out
        if ! sec_out="$(check_core_security "$fpath" 2>&1)"; then
            log_msg "[SECURITY BLOCK] ${kind} (${fname}): rilevati file sensibili (${sec_out}) — invio bloccato"
            HAD_ERROR=1
            return 1
        fi
    fi

    local fsize sha256 size_h kind_tag kind_hashtags
    local header_single header_part_base desc_html summary_label
    fsize="$(stat -c '%s' "$fpath")"
    size_h="$(fmt_mb "$fsize")"
    sha256="$(sha256sum "$fpath" | awk '{print $1}')"

    if [ "$kind" = "CORE" ]; then
        kind_tag="#SOL_CORE"
        header_single="🌊 SOLANA · MEMECOINS [CORE DB + CODICE]"
        header_part_base="🌊 SOLANA · MEMECOINS [CORE DB + CODICE]"
        desc_html="📦 Snapshot completo bot (wallet Wave2/Alpha + ticks + script)"
        summary_label="Core (codice + wallet DB)"
    else
        kind_tag="#SOL_MEMECOINS"
        header_single="🌊 SOLANA · MEMECOINS [DATASET COLLECTOR]"
        header_part_base="🌊 SOLANA · MEMECOINS [DATASET]"
        desc_html="🗄️ Storico token &amp; snapshot (memecoins.db: PumpPortal + Helius)"
        summary_label="Dataset Collector (memecoins.db)"
    fi

    kind_hashtags="#SOLANA ${kind_tag}"
    if [ "$IS_MONTHLY" -eq 1 ]; then
        kind_hashtags="${kind_hashtags} #MONTHLY"
    fi

    local parts_count=1
    if [ "$fsize" -le "$SPLIT_THRESHOLD" ]; then
        local cap
        cap="<b>${header_single}</b>"$'\n'"${desc_html}"$'\n'"🕒 ${IT_SHORT_DATE} · ${size_h}"$'\n'"${kind_hashtags}"
        if ! tg_api_call "sendDocument" \
            --form-string "chat_id=${TG_BACKUP_CHAT_ID}" \
            --form-string "parse_mode=HTML" \
            --form-string "caption=${cap}" \
            -F "document=@${fpath}"; then
            HAD_ERROR=1
            return 1
        fi
        TOTAL_BYTES_SENT=$((TOTAL_BYTES_SENT + fsize))
        TOTAL_PARTS_SENT=$((TOTAL_PARTS_SENT + 1))
    else
        split -b "$SPLIT_CHUNK_ARG" -d -a 2 "$fpath" "${TMPDIR}/${fname}.part"
        mapfile -t parts < <(ls -1 "${TMPDIR}/${fname}.part"* | sort)
        parts_count="${#parts[@]}"
        local idx=0
        for p in "${parts[@]}"; do
            idx=$((idx + 1))
            local psize psize_h pcap
            psize="$(stat -c '%s' "$p")"
            psize_h="$(fmt_mb "$psize")"
            pcap="<b>${header_part_base} · PARTE ${idx}/${parts_count}</b>"$'\n'"${desc_html}"$'\n'"🕒 ${IT_SHORT_DATE} · ${psize_h} / tot ${size_h}"$'\n'"${kind_hashtags}"
            if ! tg_api_call "sendDocument" \
                --form-string "chat_id=${TG_BACKUP_CHAT_ID}" \
                --form-string "parse_mode=HTML" \
                --form-string "caption=${pcap}" \
                -F "document=@${p}"; then
                HAD_ERROR=1
                return 1
            fi
            TOTAL_BYTES_SENT=$((TOTAL_BYTES_SENT + psize))
            TOTAL_PARTS_SENT=$((TOTAL_PARTS_SENT + 1))
            if [ "$idx" -lt "$parts_count" ]; then
                sleep "$INTER_PART_SLEEP"
            fi
        done
        RECON_CMDS+=("cat ${fname}.part* > ${fname} && echo '${sha256}  ${fname}' | sha256sum -c -")
    fi

    local part_word="parti"
    if [ "$parts_count" -eq 1 ]; then
        part_word="parte"
    fi

    printf '%s\n' "$fname" > "$state_file"
    SENT_TAGS+=("${kind_tag}")
    SUMMARY_LINES+=("• <b>${summary_label}:</b> <code>$(html_escape "$fname")</code> (${size_h}, ${parts_count} ${part_word})"$'\n'"  SHA256: <code>${sha256}</code>")
    log_msg "[OK] Inviato ${kind}: ${fname} (${size_h}, parts=${parts_count}, sha256=${sha256:0:12})"
    return 0
}

log_msg "[START] Backup off-site Telegram (force_core=${FORCE_CORE}, force_meme=${FORCE_MEME}, dow=${ROME_DOW}, dom=${ROME_DOM})"

process_archive "CORE" "backup_core" "$STATE_CORE" "$FORCE_CORE" || true
process_archive "MEMECOINS" "backup_memecoins" "$STATE_MEME" "$FORCE_MEME" || true

if [ "${#SUMMARY_LINES[@]}" -gt 0 ]; then
    local_tags="#SOLANA ${SENT_TAGS[*]}"
    if [ "$IS_MONTHLY" -eq 1 ]; then
        local_tags="${local_tags} #MONTHLY"
    fi
    MSG="🌊📦 <b>BACKUP SOLANA · MEMECOINS COMPLETATO</b>"$'\n'
    MSG+="🕒 ${IT_FULL_DATE} (${UTC_SHORT_TIME})"$'\n'
    for line in "${SUMMARY_LINES[@]}"; do
        MSG+="${line}"$'\n'
    done
    if [ "${#RECON_CMDS[@]}" -gt 0 ]; then
        MSG+=$'\n'"🔧 <b>Ricostruzione part:</b>"$'\n'
        for cmd in "${RECON_CMDS[@]}"; do
            MSG+="<code>$(html_escape "$cmd")</code>"$'\n'
        done
    fi
    MSG+=$'\n'"${local_tags}"
    tg_api_call "sendMessage" \
        --data-urlencode "chat_id=${TG_BACKUP_CHAT_ID}" \
        --data-urlencode "parse_mode=HTML" \
        --data-urlencode "disable_web_page_preview=true" \
        --data-urlencode "text=${MSG}" || HAD_ERROR=1
fi

DUR="$(( $(date +%s) - START_EPOCH ))"
log_msg "[DONE] Durata=${DUR}s | parts=${TOTAL_PARTS_SENT} | bytes=${TOTAL_BYTES_SENT} ($(fmt_mb "$TOTAL_BYTES_SENT")) | errors=${HAD_ERROR}"

exit "$HAD_ERROR"
