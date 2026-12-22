#!/bin/sh
set -eu

# Safe deployment script for opnsense_e3372
# Usage:
#   ./deploy.sh --diff  [user@host]   (default: read-only preview)
#   ./deploy.sh --apply [user@host]   (backup + atomic install + verify)
#
# Target host can be passed as an argument, via OPNSENSE_HOST env var,
# or in an ignored local .deploy.env file (OPNSENSE_HOST=user@192.168.1.1).

REPO_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
MANIFEST="$REPO_DIR/files.txt"
ACTION="diff"
HOST="${OPNSENSE_HOST:-}"

if [ -z "$HOST" ] && [ -f "$REPO_DIR/.deploy.env" ]; then
    # shellcheck disable=SC1091
    . "$REPO_DIR/.deploy.env"
    HOST="${OPNSENSE_HOST:-}"
fi

usage() {
    cat <<'EOF'
Usage: ./deploy.sh [--diff|--apply] [user@host]

Options:
  --diff     Read-only preview of file/permission diffs on OPNsense (default)
  --apply    Back up changed files, install atomically, and verify
  -h, --help Show this help

Host selection order:
  1. CLI argument [user@host]
  2. OPNSENSE_HOST environment variable
  3. Local ignored .deploy.env file (e.g. OPNSENSE_HOST=user@192.168.1.1)
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --diff)
            ACTION="diff"
            shift
            ;;
        --apply)
            ACTION="apply"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
        *)
            if [ -n "$HOST" ] && [ "$HOST" != "${OPNSENSE_HOST:-}" ]; then
                echo "ERROR: Unexpected extra argument: $1" >&2
                exit 2
            fi
            HOST="$1"
            shift
            ;;
    esac
done

if [ -z "$HOST" ]; then
    echo "ERROR: Target host not specified." >&2
    usage >&2
    exit 2
fi

if [ ! -f "$MANIFEST" ]; then
    echo "ERROR: Manifest not found: $MANIFEST" >&2
    exit 1
fi

echo "==> Local pre-flight checks ($ACTION -> $HOST)"
TMPDIR_LOCAL="$(mktemp -d "${TMPDIR:-/tmp}/e3372_deploy_local.XXXXXX")"
trap 'rm -rf "$TMPDIR_LOCAL"' EXIT INT TERM

STAGE="$TMPDIR_LOCAL/stage"
mkdir -p "$STAGE/files"
: > "$STAGE/manifest.txt"

COUNT=0
while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
        ""|\#*) continue ;;
    esac
    # shellcheck disable=SC2086
    set -- $line
    if [ $# -ne 4 ]; then
        echo "ERROR: Invalid manifest line (expected 4 fields): $line" >&2
        exit 1
    fi
    mode="$1"
    owner="$2"
    src="$3"
    dest="$4"

    case "$mode" in
        [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7]) ;;
        *)
            echo "ERROR: Invalid mode '$mode' in manifest for $src" >&2
            exit 1
            ;;
    esac
    case "$owner" in
        *:* ) ;;
        *)
            echo "ERROR: Invalid owner:group '$owner' in manifest for $src" >&2
            exit 1
            ;;
    esac
    case "$dest" in
        /usr/local/*) ;;
        *)
            echo "ERROR: Refusing destination outside /usr/local/: $dest" >&2
            exit 1
            ;;
    esac
    case "$dest" in
        *e3372_sms.json*|*/var/db/*|*config.xml*|*..* )
            echo "ERROR: Refusing protected/unsafe destination: $dest" >&2
            exit 1
            ;;
    esac

    src_abs="$REPO_DIR/$src"
    if [ ! -f "$src_abs" ]; then
        echo "ERROR: Source file missing: $src" >&2
        exit 1
    fi

    # Local syntax checks
    case "$src" in
        *.py)
            if command -v python3 >/dev/null 2>&1; then
                python3 -c 'import sys; src=sys.argv[1]; compile(open(src, "rb").read(), src, "exec")' "$src_abs"
            fi
            ;;
        *)
            first_line="$(head -n 1 "$src_abs" || true)"
            case "$first_line" in
                "#!/bin/sh"*)
                    sh -n "$src_abs"
                    ;;
            esac
            ;;
    esac

    mkdir -p "$STAGE/files/$(dirname "$src")"
    cp "$src_abs" "$STAGE/files/$src"
    printf '%s %s %s %s\n' "$mode" "$owner" "$src" "$dest" >> "$STAGE/manifest.txt"
    COUNT=$((COUNT + 1))
done < "$MANIFEST"

if [ "$COUNT" -eq 0 ]; then
    echo "ERROR: Manifest has no entries." >&2
    exit 1
fi
echo "    Validated $COUNT file(s) locally."

cat <<'REMOTE_EOF' > "$STAGE/_remote.sh"
#!/bin/sh
set -eu

ACTION="$1"
WORK="$2"
MANIFEST="$WORK/manifest.txt"
BACKUP_BASE="/var/backups/e3372"
BACKUP_DIR=""
TS="$(date '+%Y%m%d-%H%M%S')"
CHANGED=0
UNCHANGED=0
NEED_CONFIGD_RESTART=0

norm_mode() {
    m="$1"
    while [ "${#m}" -gt 3 ] && [ "${m#0}" != "$m" ]; do
        m="${m#0}"
    done
    printf '%s' "$m"
}

echo "==> Remote pre-flight check on $(hostname) (mode: $ACTION)"

# Compile-check all Python files with OPNsense's Python BEFORE touching live files
while IFS=' ' read -r mode owner src dest; do
    staged="$WORK/files/$src"
    case "$src" in
        *.py)
            /usr/local/bin/python3 -c 'import sys; src=sys.argv[1]; compile(open(src, "rb").read(), src, "exec")' "$staged"
            ;;
        *)
            first_line="$(head -n 1 "$staged" || true)"
            case "$first_line" in
                "#!/bin/sh"*)
                    /bin/sh -n "$staged"
                    ;;
            esac
            ;;
    esac
done < "$MANIFEST"
echo "    Remote syntax checks passed."

while IFS=' ' read -r mode owner src dest; do
    staged="$WORK/files/$src"
    want_mode="$(norm_mode "$mode")"
    src_hash="$(/sbin/sha256 -q "$staged")"

    need_content=0
    need_meta=0
    exists=0

    if [ -f "$dest" ]; then
        exists=1
        dst_hash="$(/sbin/sha256 -q "$dest")"
        cur_meta="$(stat -f '%Lp %Su:%Sg' "$dest")"
        if [ "$src_hash" != "$dst_hash" ]; then
            need_content=1
        fi
        if [ "$cur_meta" != "$want_mode $owner" ]; then
            need_meta=1
        fi
    else
        need_content=1
        need_meta=1
    fi

    if [ "$need_content" -eq 0 ] && [ "$need_meta" -eq 0 ]; then
        echo "  [OK]      $dest ($want_mode $owner)"
        UNCHANGED=$((UNCHANGED + 1))
        continue
    fi

    CHANGED=$((CHANGED + 1))

    if [ "$ACTION" = "diff" ]; then
        if [ "$exists" -eq 0 ]; then
            echo "  [NEW]     $dest ($want_mode $owner)"
        else
            if [ "$need_content" -eq 1 ]; then
                echo "  [CHANGED] $dest"
                diff -u "$dest" "$staged" || true
            fi
            if [ "$need_meta" -eq 1 ]; then
                echo "  [META]    $dest: $cur_meta -> $want_mode $owner"
            fi
        fi
        continue
    fi

    # --apply path
    if [ "$exists" -eq 1 ]; then
        if [ -z "$BACKUP_DIR" ]; then
            BACKUP_DIR="$BACKUP_BASE/$TS"
            mkdir -p "$BACKUP_DIR"
            chmod 0700 "$BACKUP_BASE" "$BACKUP_DIR"
        fi
        bdest="$BACKUP_DIR$dest"
        mkdir -p "$(dirname "$bdest")"
        cp -p "$dest" "$bdest"
    fi

    user="${owner%%:*}"
    group="${owner#*:}"
    mkdir -p "$(dirname "$dest")"
    tmpdest="${dest}.e3372new.$$"
    install -o "$user" -g "$group" -m "$mode" "$staged" "$tmpdest"
    mv -f "$tmpdest" "$dest"

    # Verify installed file
    new_hash="$(/sbin/sha256 -q "$dest")"
    new_meta="$(stat -f '%Lp %Su:%Sg' "$dest")"
    if [ "$new_hash" != "$src_hash" ] || [ "$new_meta" != "$want_mode $owner" ]; then
        echo "ERROR: Verification failed for $dest!" >&2
        exit 1
    fi

    if [ "$exists" -eq 0 ]; then
        echo "  [ADDED]   $dest ($want_mode $owner)"
    else
        echo "  [UPDATED] $dest ($want_mode $owner)"
    fi

    case "$dest" in
        /usr/local/opnsense/service/conf/actions.d/*)
            NEED_CONFIGD_RESTART=1
            ;;
    esac
done < "$MANIFEST"

if [ "$ACTION" = "apply" ]; then
    if [ -n "$BACKUP_DIR" ]; then
        echo "==> Backup saved to: $BACKUP_DIR"
    fi
    if [ "$NEED_CONFIGD_RESTART" -eq 1 ]; then
        echo "==> Restarting configd (actions.d changed)..."
        service configd restart
    fi
    echo "==> Deploy complete: $CHANGED updated, $UNCHANGED unchanged."
else
    echo "==> Dry-run complete: $CHANGED pending change(s), $UNCHANGED unchanged. No files modified."
fi
REMOTE_EOF
chmod 0700 "$STAGE/_remote.sh"

RUN_ID="$$.$(date '+%s')"
REMOTE_TAR="/tmp/e3372_deploy_${RUN_ID}.tgz"
REMOTE_BOOT="/tmp/e3372_deploy_${RUN_ID}.sh"

cat <<BOOT_EOF > "$TMPDIR_LOCAL/_boot.sh"
#!/bin/sh
set -eu
umask 077
WORK="\$(mktemp -d /tmp/e3372_deploy_work.XXXXXX)"
cleanup() {
    rm -rf "\$WORK" "$REMOTE_TAR" "$REMOTE_BOOT"
}
trap cleanup EXIT INT TERM
tar -xzf "$REMOTE_TAR" -C "\$WORK"
rm -f "$REMOTE_TAR"
sudo /bin/sh "\$WORK/_remote.sh" "$ACTION" "\$WORK"
BOOT_EOF

COPYFILE_DISABLE=1 tar -czf "$TMPDIR_LOCAL/bundle.tgz" -C "$STAGE" .
chmod 0600 "$TMPDIR_LOCAL/bundle.tgz" "$TMPDIR_LOCAL/_boot.sh"

echo "==> Uploading staging bundle to $HOST..."
scp -qp "$TMPDIR_LOCAL/bundle.tgz" "$HOST:$REMOTE_TAR"
scp -qp "$TMPDIR_LOCAL/_boot.sh" "$HOST:$REMOTE_BOOT"

echo "==> Running remote $ACTION (sudo may prompt for password)..."
ssh -t "$HOST" /bin/sh "$REMOTE_BOOT"
