# Sourced, never executed: how a POSIX shell gets the Hermes dev environment.
# `activate` (interactive, reversible) and `scripts/run-in-hermes-env` (a child
# process, one-way) both build on it; neither owns any of it.
#
#   hermes_sync REPO [FLAG]         bring the install up to date (setup-hermes.sh)
#   hermes_compose_env REPO DIALECT print the composed environment, `sh` or `fish`
#   hermes_apply_env SCRIPT         evaluate a composed `sh` script into this shell
#   hermes_activation_current REPO  is the inherited environment still REPO's?
#   hermes_ensure_env REPO          sync, compose and apply unless it is current
#
# pm records, beside the installed-state file named by __HERMES_ACTIVATED, one
# stamp per dependency input carrying the exact mtime that input had when the
# install was last verified against it (pm.environments.record_activation_inputs).
# Any input whose mtime DIFFERS from its stamp (newer or older, since a branch
# switch can move it either way) means the inherited environment may not match
# its inputs. `-nt`/`-ot` are bash builtins, so the check costs no process
# spawn, and every successful sync re-records, so one re-sync settles it.
# Missing stamps or inputs, a dangling sentinel or a literal "1" all read as
# stale, and so does an install that did not build the test environment:
# every environment this library composes includes it.

# hermes_store_dir: print a runtime dir that can actually be used, and export it.
#
# HERMES_RUNTIME_DIR is often inherited from the packaged desktop app and points
# into the read-only WindowsApps payload: every tool there is executable-looking
# but exec fails with "Permission denied" (126), so activation, lint hooks and
# commits all die. A runtime dir is only usable if something can be written next
# to the tools, so probe that and fall back to a per-user store.
#
# Under git-bash $HOME is an MSYS path (/c/Users/...), which native tools read as
# a drive-relative path and mirror into C:\c\Users\...; normalise to a mixed
# Windows path so both bash and native tools resolve the same tree.
hermes_store_dir() {
    local candidate fallback
    if [ -n "${HERMES_RUNTIME_DIR:-}" ]; then
        case "$HERMES_RUNTIME_DIR" in
            /[a-zA-Z]/*) command -v cygpath >/dev/null 2>&1 &&
                HERMES_RUNTIME_DIR="$(cygpath -m "$HERMES_RUNTIME_DIR")" ;;
        esac
        if mkdir -p "$HERMES_RUNTIME_DIR" 2>/dev/null &&
           ( : > "$HERMES_RUNTIME_DIR/.hermes-write-probe" ) 2>/dev/null; then
            rm -f "$HERMES_RUNTIME_DIR/.hermes-write-probe" 2>/dev/null
            printf '%s\n' "$HERMES_RUNTIME_DIR"
            return 0
        fi
    fi
    for fallback in "${HERMES_HOME:-$HOME/.hermes}/tools" "$HOME/.hermes/tools"; do
        case "$fallback" in
            /[a-zA-Z]/*) command -v cygpath >/dev/null 2>&1 &&
                fallback="$(cygpath -m "$fallback")" ;;
        esac
        if mkdir -p "$fallback" 2>/dev/null &&
           ( : > "$fallback/.hermes-write-probe" ) 2>/dev/null; then
            rm -f "$fallback/.hermes-write-probe" 2>/dev/null
            HERMES_RUNTIME_DIR="$fallback"
            export HERMES_RUNTIME_DIR
            printf '%s\n' "$fallback"
            return 0
        fi
    done
    return 1
}

# hermes_sync REPO [--test-environment[=EXTRAS]]: run setup in a child, so a
# failure cannot exit or half-change the caller's shell and setup never
# republishes launchers or shell config. Progress goes to stderr.
hermes_sync() {
    local repo="$1" test_environment="${2:---test-environment}"
    (
        unset PYTHONHOME PYTHONPATH VIRTUAL_ENV
        bash "$repo/setup-hermes.sh" --runtime-only "$test_environment"
    ) >&2
}

# hermes_bootstrap_python REPO: print the interpreter that can run pm before
# any dependency is importable. It only emits the environment; it installs nothing.
#
# The x bit is not evidence: a runtime dir exported by the packaged desktop app
# points into the read-only WindowsApps payload, where python.exe exists and is
# executable-looking but every exec dies with "Permission denied" (126). Each
# candidate is probed by running it, and a dead one is skipped.
hermes_bootstrap_python() {
    local repo="$1" store candidate
    for candidate in "$repo/.venv/bin/python" "$repo/.venv/Scripts/python.exe" \
                     "$repo/venv/bin/python" "$repo/venv/Scripts/python.exe"; do
        [ -x "$candidate" ] || continue
        "$candidate" -c '' >/dev/null 2>&1 && { printf '%s\n' "$candidate"; return 0; }
    done
    for store in "${HERMES_RUNTIME_DIR:-}" "$repo/../tools" "${HERMES_HOME:-$HOME/.hermes}/tools"; do
        [ -n "$store" ] || continue
        for candidate in "$store"/python-*/bin/python3 "$store"/python-*/python.exe \
                         "$store"/python-*/bin/python "$store"/python-*/bin/python.exe; do
            [ -x "$candidate" ] || continue
            "$candidate" -c '' >/dev/null 2>&1 && { printf '%s\n' "$candidate"; return 0; }
        done
    done
    return 1
}

# hermes_compose_env REPO DIALECT: print the environment of the installed state
# as a script for a shell of DIALECT (`sh` or `fish`).
hermes_compose_env() {
    local repo="$1" dialect="$2" python script
    python="$(hermes_bootstrap_python "$repo")" || {
        echo "no bootstrap Python found; run setup-hermes.sh" >&2
        return 1
    }
    script="$(PYTHONHOME= PYTHONPATH="$repo" "$python" -m pm.environments --format "$dialect")" &&
        [ -n "$script" ] || {
        echo "could not read pm env (run ./setup-hermes.sh first)" >&2
        return 1
    }
    printf '%s\n' "$script"
}

# hermes_apply_env SCRIPT: evaluate a script from `hermes_compose_env REPO sh`.
hermes_apply_env() {
    # Resolved before the eval replaces PATH.
    local cygpath name
    cygpath="$(command -v cygpath 2>/dev/null || :)"
    eval "$1"
    # The MSYS/Cygwin runtime hands a native Windows Python these variables in
    # Windows form (`C:\a;C:\b`) and converts them back only for its own
    # children. Exported verbatim, bash splits PATH on ':' and finds no commands.
    if [ -n "$cygpath" ]; then
        PATH="$("$cygpath" -u -p "$PATH")"
        for name in HOME TMPDIR TMP TEMP; do
            if [ -n "${!name-}" ]; then
                printf -v "$name" '%s' "$("$cygpath" -u "${!name}")"
            fi
        done
    fi
}

# hermes_activation_current REPO: status 0 when the inherited environment
# matches REPO's current inputs.
hermes_activation_current() {
    local repo="$1" sentinel stamps stamp input stamped=0
    [ -n "${__HERMES_ACTIVATED:-}" ] && [ -e "${__HERMES_ACTIVATED}" ] || return 1
    # activate.ps1 records a Windows path; Git Bash accepts it with slashes.
    sentinel="${__HERMES_ACTIVATED//\\//}"
    stamps="${sentinel%/*}/inputs"
    [ -f "$stamps/.project-root" ] && [ -f "$stamps/.test-environment" ] || return 1
    # Test environments are shared and reclaimed once no checkout selects them,
    # so one this shell composed may be gone (or was never composed); then the shell is stale too.
    [ -n "${__HERMES_TEST_PYTHON:-}" ] && [ -e "${__HERMES_TEST_PYTHON//\\//}" ] || return 1
    local owner="$repo" recorded
    recorded="$(< "$stamps/.project-root")"
    if command -v cygpath >/dev/null 2>&1; then
        owner="$(cygpath -am "$repo")" || return 1
        recorded="${recorded//\\//}"
        [ "${owner,,}" = "${recorded,,}" ] || return 1
    else
        [ "$(cd "$owner" && pwd -P)" = "$recorded" ] || return 1
    fi
    for stamp in "$stamps"/* "$stamps"/*/*; do
        [ -f "$stamp" ] || continue
        stamped=1
        input="$repo/${stamp#"$stamps"/}"
        if [ ! -e "$input" ] || [ "$input" -nt "$stamp" ] || [ "$input" -ot "$stamp" ]; then
            return 1
        fi
    done
    [ "$stamped" = 1 ]
}

# hermes_ensure_env REPO: leave this shell with REPO's environment, doing
# nothing when the inherited one is current.
hermes_ensure_env() {
    local repo="$1" script
    hermes_activation_current "$repo" && return 0
    # An ordinary git command must not bootstrap into the implicit user home.
    if [[ ${__HERMES_GIT_HOOK:-} == 1 ]] &&
       [[ ${HERMES_HOME:-} != *[![:space:]]* || ${HERMES_RUNTIME_DIR:-} != *[![:space:]]* ]]; then
        echo "git hook needs the Hermes dev environment: run 'source ./activate' at the checkout root, then retry" >&2
        return 1
    fi
    # A bare shell (a git hook, a script, a CI step) has no sentinel, so the check above
    # cannot see a perfectly good install and the sync below would rebuild it from scratch
    # — minutes of `pm` work on every single call. Compose the installed state first and
    # use it when it reports itself current; sync only when it is missing or stale. Probe
    # in a subshell: a stale compose must not shadow the sync's own environment.
    script=
    if script="$(hermes_compose_env "$repo" sh 2>/dev/null)" && [ -n "$script" ]; then
        # A record inherited from the packaged app names an interpreter under
        # Programs\WindowsApps, which cannot execute anything outside the app; that
        # environment must be replaced by a sync, never reused. Only the activation
        # record is inspected — PATH always holds Program Files directories.
        case $(printf '%s\n' "$script" | grep -m1 -E '^(export )?__HERMES_ACTIVATED=') in
            *WindowsApps*|*"Program Files"*) script= ;;
        esac
    fi
    if [ -n "${script:-}" ]; then
        if ( hermes_apply_env "$script" && hermes_activation_current "$repo" ); then
            hermes_apply_env "$script"
            return 0
        fi
    fi
    # A runtime dir inherited from the packaged app is read-only: sync would
    # "succeed" (everything is present) and then every exec from it would die
    # with 126. Pick a store that can be written before anything else.
    hermes_store_dir >/dev/null || echo "no writable runtime dir; run setup-hermes.sh" >&2
    hermes_sync "$repo" || {
        echo "setup failed" >&2
        return 1
    }
    script="$(hermes_compose_env "$repo" sh)" || return 1
    hermes_apply_env "$script"
}
