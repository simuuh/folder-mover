#!/usr/bin/env python3
"""Folder Mover - Web UI for organizing downloads to NAS."""

import argparse
import getpass
import hmac
import json
import logging
import os
import secrets
import shutil
import threading
import time
from functools import wraps

from flask import Flask, Response, jsonify, redirect, render_template, request, session, stream_with_context, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import history as hist
import i18n
import mediaserver
from config import DEFAULT_PASSWORD, check_config, dir_overlaps, library_warnings, load_config, missing_mount_markers
from mover import execute_moves, get_progress, mark_failed, mark_pending, request_cancel
from nas import StallWatch, disk_space, nas_timeout, unresponsive_dirs
from scanner import MovieIndex, is_movie_release_dir, scan_downloads

__version__ = "1.7.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


def _load_secret_key(cfg: dict) -> str:
    """
    Configured secret_key, else one persisted next to the history file (so
    sessions survive restarts), else a random one for this process only.
    """
    if cfg.get("secret_key"):
        return cfg["secret_key"]
    path = hist.HISTORY_FILE.parent / ".secret_key"
    try:
        if path.exists():
            key = path.read_text(encoding="utf-8").strip()
            if len(key) >= 32:
                return key
            # Empty/truncated (e.g. disk was full on first start) → would break every login
            log.warning("Secret key file %s is empty or too short — creating a new one", path)
        key = secrets.token_hex(32)
        tmp = path.with_name(path.name + ".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return key
    except OSError as e:
        log.warning("Could not persist secret key (%s) — sessions end on restart", e)
        return secrets.token_hex(32)


app = Flask(__name__)
config = load_config()
app.secret_key = _load_secret_key(config)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)
if config.get("proxy_count"):
    # Behind a reverse proxy: take the client IP (login lockout, logs) from
    # X-Forwarded-For — otherwise everybody shares the proxy's IP and one
    # attacker can lock out the real user.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=config["proxy_count"], x_proto=config["proxy_count"])

def password_configured() -> bool:
    """A hash, or a plaintext password that is neither empty nor the shipped default."""
    auth = config["auth"]
    return bool(auth.get("password_hash")) or str(auth.get("password") or "") not in ("", DEFAULT_PASSWORD)


if not password_configured():
    log.error("No password set (or still the default %r) — login is disabled until auth.password_hash "
              "(python app.py --hash-password) or FOLDER_MOVER_PASSWORD_HASH is set.", DEFAULT_PASSWORD)
for _problem in check_config(config):
    log.warning("Config: %s", _problem)
if mediaserver.configured(config):
    log.info("Library refresh after moves: %s", ", ".join(mediaserver.configured(config)))
if not os.access(hist.HISTORY_FILE.parent, os.W_OK):
    log.error("Data directory %s is not writable (uid %s) — history and session secret cannot be saved. "
              "Fix the folder owner (Docker: set PUID/PGID).", hist.HISTORY_FILE.parent,
              os.getuid() if hasattr(os, "getuid") else "?")

# Global move state (single-user tool: only one move at a time)
_move_results: list = []
_move_lock = threading.Lock()
_move_running = False


# ── i18n ──────────────────────────────────────────────────────────────────────

def current_language() -> str:
    return i18n.pick_language(request.cookies.get(i18n.COOKIE), config.get("language"),
                              request.accept_languages)


def _(key: str, **args) -> str:
    """Translate for the current request."""
    return i18n.translate(current_language(), key, **args)


@app.context_processor
def inject_i18n():
    lang = current_language()
    return {
        "lang": lang,
        "languages": i18n.LANGUAGES,
        "t": lambda key, **args: i18n.translate(lang, key, **args),
        "i18n_catalog": i18n.catalog(lang),
    }


def api_error(key: str, status: int, **args):
    """JSON error in the user's language; `error_key` stays stable for API clients."""
    return jsonify({"ok": False, "error": _(key, **args), "error_key": key}), status


# ── Security headers ──────────────────────────────────────────────────────────

@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
    )
    return resp


# ── Auth ──────────────────────────────────────────────────────────────────────

LOGIN_MAX_FAILURES = 5
LOGIN_LOCKOUT_SECONDS = 300
_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()


_revoked_sessions: dict[str, float] = {}   # session id → time it expires anyway


def _auth_fingerprint() -> str:
    """Changes when username or password change → existing sessions become invalid."""
    auth = config["auth"]
    secret = str(auth.get("username", "")) + "\0" + str(auth.get("password_hash") or auth.get("password") or "")
    return hmac.new(str(app.secret_key).encode(), secret.encode(), "sha256").hexdigest()[:32]


def _session_max_age() -> float:
    return float(config.get("session_days") or 30) * 86400


def start_session(sess) -> None:
    """Fill a fresh session after a successful login."""
    sess.clear()
    sess.permanent = False   # cookie ends with the browser; the server limit is session_days
    sess.update(logged_in=True, sid=secrets.token_hex(16), login_at=time.time(), auth=_auth_fingerprint())


def _session_valid() -> bool:
    """
    Flask sessions are signed cookies — without these checks a copied cookie
    stayed valid forever, even after logout or a password change.
    """
    if not session.get("logged_in"):
        return False
    login_at = session.get("login_at")
    if not isinstance(login_at, int | float) or time.time() - login_at > _session_max_age():
        return False
    if not hmac.compare_digest(str(session.get("auth", "")), _auth_fingerprint()):
        return False
    with _login_lock:
        return session.get("sid") not in _revoked_sessions


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _session_valid():
            session.clear()
            # API calls → 401 JSON, page calls → redirect
            if request.path.startswith("/api/"):
                return api_error("api.not_authenticated", 401)
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def _check_credentials(username: str, password: str) -> bool:
    auth = config["auth"]
    user_ok = hmac.compare_digest(username.encode(), str(auth.get("username", "")).encode())
    if auth.get("password_hash"):
        pw_ok = check_password_hash(auth["password_hash"], password)
    else:
        pw_ok = hmac.compare_digest(password.encode(), str(auth.get("password", "")).encode())
    return user_ok and pw_ok


def _login_blocked(ip: str) -> bool:
    now = time.monotonic()
    with _login_lock:
        # Drop expired entries of all IPs so the dict cannot grow without bound
        for key in list(_login_failures):
            _login_failures[key] = [t for t in _login_failures[key] if now - t < LOGIN_LOCKOUT_SECONDS]
            if not _login_failures[key]:
                del _login_failures[key]
        return len(_login_failures.get(ip, [])) >= LOGIN_MAX_FAILURES


def _record_login_failure(ip: str):
    with _login_lock:
        _login_failures.setdefault(ip, []).append(time.monotonic())


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if not password_configured():
        # Never accept "changeme" or an empty password — explain how to set one
        return render_template("login.html", error=_("login.setup_required", default=DEFAULT_PASSWORD)), 403
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if _login_blocked(ip):
            log.warning("Login blocked (too many failures) for %s", ip)
            error = _("login.locked")
            return render_template("login.html", error=error), 429
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if _check_credentials(username, password):
            start_session(session)
            with _login_lock:
                _login_failures.pop(ip, None)
            return redirect(url_for("index"))
        _record_login_failure(ip)
        log.warning("Failed login for user %r from %s", username, ip)
        error = _("login.wrong")
    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    # POST only: a GET logout could be triggered by any foreign page/image
    sid, login_at = session.get("sid"), session.get("login_at")
    if sid and isinstance(login_at, int | float):
        now = time.time()
        with _login_lock:
            # Remember the logged-out id until the session would have expired anyway
            for old in [s for s, exp in _revoked_sessions.items() if exp < now]:
                del _revoked_sessions[old]
            _revoked_sessions[sid] = login_at + _session_max_age()
    session.clear()
    return redirect(url_for("login"))


def require_sane_dirs(f):
    """Refuse file operations while download/media directories overlap."""
    @wraps(f)
    def decorated(*args, **kwargs):
        overlaps = dir_overlaps(config)
        if overlaps:
            a, b = overlaps[0]
            log.error("Refused %s: %s and %s overlap", request.path, a, b)
            return api_error("api.dirs_overlap", 409, a=config[a], b=config[b])
        return f(*args, **kwargs)
    return decorated


# ── Path validation ───────────────────────────────────────────────────────────

def _is_within(path: str, root: str, allow_equal: bool = False) -> bool:
    """True if `path` (after resolving symlinks and ..) lies inside `root`."""
    target = os.path.realpath(path)
    base = os.path.realpath(root)
    if target == base:
        return allow_equal
    try:
        return os.path.commonpath([target, base]) == base
    except ValueError:  # different drives on Windows
        return False


def _validate_move(move: dict) -> str | None:
    """Return an i18n error key if a client-supplied move is not allowed."""
    if not isinstance(move, dict):
        return "api.invalid_move"
    src_rel = move.get("source_release")
    src_top = move.get("source_top")
    dest = move.get("dest_dir")
    if not all(isinstance(v, str) and v for v in (src_rel, src_top, dest)):
        return "api.missing_paths"
    if move.get("type") not in ("movie", "series", "unknown"):
        return "api.invalid_type"
    if not _is_within(src_top, config["download_dir"]):
        return "api.source_outside"
    if not _is_within(src_rel, src_top, allow_equal=True):
        return "api.release_outside"
    target_root = config["series_dir"] if move["type"] == "series" else config["movies_dir"]
    if not _is_within(dest, target_root):
        return "api.dest_outside"
    base = src_rel if os.path.isdir(src_rel) else os.path.dirname(src_rel)
    for vf in move.get("video_files") or []:
        if not isinstance(vf, str) or not _is_within(os.path.join(base, vf), base):
            return "api.invalid_video_path"
    replaced = move.get("replaced_path")
    if replaced is not None:
        # Deleted by the mover after a successful move → same rules as /api/delete-nas,
        # and it must not contain the new destination (or vice versa)
        # Only one movie folder — never a letter folder or a series: the user
        # can pick it by hand, and it is deleted with everything in it
        if (move["type"] == "series" or not isinstance(replaced, str) or not replaced
                or not is_movie_release_dir(replaced, config["movies_dir"])
                or _is_within(dest, replaced, allow_equal=True) or _is_within(replaced, dest)):
            return "api.invalid_replace"
    return None


# ── Pages & API ───────────────────────────────────────────────────────────────

@app.route("/")
@require_auth
def index():
    # Only hand over what the page needs — never the auth section
    return render_template("index.html", movies_dir=config["movies_dir"],
                           series_dir=config["series_dir"], version=__version__)


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "version": __version__})


@app.route("/api/status")
@require_auth
def api_status():
    with _scan_lock:
        scanning = _scan_running
    with _move_lock:
        moving = _move_running
    return jsonify({"ok": True, "scanning": scanning, "moving": moving, "version": __version__})


# Global scan state
_scan_progress: dict = {}
_scan_results:  list = []
_scan_lock = threading.Lock()
_scan_running = False


@app.route("/api/scan", methods=["POST"])
@require_auth
@require_sane_dirs
def api_scan():
    global _scan_running
    with _scan_lock:
        if _scan_running:
            # A scan is already running — the client simply attaches to its stream
            return jsonify({"ok": True, "message": "Scan already running"})
        _scan_running = True
        _scan_progress.clear()
        _scan_progress.update({"phase": "init", "current": "", "found": 0, "done": False,
                               "error": None, "error_i18n": None, "stalled_seconds": 0})
        _scan_results.clear()

    def on_stall(seconds: int):
        with _scan_lock:
            _scan_progress["stalled_seconds"] = seconds

    def run():
        global _scan_running
        try:
            stuck = unresponsive_dirs(config)
            if stuck:
                with _scan_lock:
                    _scan_progress.update({"phase": "error", "error": f"NAS not responding: {stuck[0]}", "done": True,
                                           "error_i18n": [{"key": "scan.nas_unresponsive", "args": {
                                               "path": stuck[0], "seconds": int(nas_timeout(config))}}]})
                return

            with StallWatch("Scan", nas_timeout(config), on_stall) as watch:
                def on_progress(state):
                    watch.touch()
                    with _scan_lock:
                        _scan_progress.update(state)

                results = scan_downloads(config, on_progress=on_progress)
            with _scan_lock:
                _scan_results.extend(results)
                _scan_progress.update({"phase": "done", "found": len(results), "done": True,
                                       "warnings_i18n": library_warnings(config)})
        except FileNotFoundError as e:
            log.error("Scan failed: %s", e)
            with _scan_lock:
                _scan_progress.update({"phase": "error", "error": str(e), "done": True, "error_i18n": [
                    {"key": "scan.download_dir_missing", "args": {"path": config["download_dir"]}}]})
        except Exception as e:
            log.exception("Scan failed")
            with _scan_lock:
                _scan_progress.update({"phase": "error", "error": str(e), "done": True})
        finally:
            with _scan_lock:
                _scan_running = False

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"ok": True, "message": "Scan started"})


@app.route("/api/scan-progress")
@require_auth
def api_scan_progress():
    def generate():
        while True:
            with _scan_lock:
                state = dict(_scan_progress)
            if not state:
                # No scan has run since the start — end the stream instead of
                # polling an empty state forever (and holding a worker thread)
                yield f"data: {json.dumps({'done': True, 'items': [], 'error': None})}\n\n"
                return
            known_series = state.pop("known_series", [])
            yield f"data: {json.dumps(state)}\n\n"
            if state.get("done"):
                with _scan_lock:
                    results = list(_scan_results)
                final = {"done": True, "items": results, "error": state.get("error"),
                         "error_i18n": state.get("error_i18n"), "known_series": known_series,
                         "warnings_i18n": state.get("warnings_i18n")}
                yield f"data: {json.dumps(final)}\n\n"
                return
            time.sleep(0.15)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/move", methods=["POST"])
@require_auth
@require_sane_dirs
def api_move():
    global _move_running
    data = request.get_json(silent=True) or {}
    moves = data.get("moves") or []
    if not isinstance(moves, list) or not moves:
        return api_error("api.no_moves", 400)

    for move in moves:
        err = _validate_move(move)
        if err:
            log.warning("Refused move %r: %s", move, err)
            return api_error(err, 403)

    # Before the marker check: on a hanging mount that one would block forever
    stuck = unresponsive_dirs(config)
    if stuck:
        return api_error("api.nas_unresponsive", 503, path=stuck[0], seconds=int(nas_timeout(config)))
    unmounted = missing_mount_markers(config)
    if unmounted:
        log.error("Refused move: mount marker %r missing in %s", config["mount_marker"], unmounted)
        return api_error("api.marker_missing", 409, path=unmounted[0], marker=config["mount_marker"])

    with _move_lock:
        if _move_running:
            return api_error("api.move_running", 409)
        _move_running = True
        _move_results.clear()
    mark_pending(len(moves))

    def on_done(results):
        # Runs before the progress state reports "finished" (see execute_moves)
        with _move_lock:
            _move_results.extend(results)
        hist.append(moves, results, max_entries=config.get("history_max", hist.MAX_ENTRIES))
        _invalidate_movie_index()   # new and replaced folders
        if any(r.get("ok") for r in results):
            mediaserver.refresh_in_background(config)   # Jellyfin/Plex; best effort, never blocks

    def run():
        global _move_running
        try:
            execute_moves(moves, config, on_done=on_done)
        except Exception as e:
            log.exception("Move worker crashed")
            mark_failed(str(e))
        finally:
            with _move_lock:
                _move_running = False

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"ok": True, "message": "Move started"})


@app.route("/api/move/cancel", methods=["POST"])
@require_auth
def api_move_cancel():
    # Only a request: the mover stops after its current chunk and rolls back
    # what is unfinished — the progress stream reports the end as usual
    with _move_lock:
        moving = _move_running
    if not moving or not request_cancel():
        return api_error("api.no_move_running", 409)
    log.info("Cancel of the running move requested")
    return jsonify({"ok": True})


@app.route("/api/progress")
@require_auth
def api_progress():
    def generate():
        while True:
            p = get_progress()
            if not p or not (p.get("active") or p.get("finished")):
                yield f"data: {json.dumps({'active': False, 'finished': False})}\n\n"
                return
            yield f"data: {json.dumps(p)}\n\n"
            if p.get("finished"):
                with _move_lock:
                    results = list(_move_results)
                yield f"data: {json.dumps({'finished': True, 'results': results})}\n\n"
                return
            time.sleep(0.25)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def require_no_move(f):
    """Deleting while a move runs could remove its source or its destination."""
    @wraps(f)
    def decorated(*args, **kwargs):
        with _move_lock:
            moving = _move_running
        if moving:
            return api_error("api.move_running", 409)
        return f(*args, **kwargs)
    return decorated


def _delete_path(target: str):
    if os.path.isdir(target) and not os.path.islink(target):
        shutil.rmtree(target)
    else:
        os.unlink(target)


@app.route("/api/delete-nas", methods=["POST"])
@require_auth
@require_sane_dirs
@require_no_move
def api_delete_nas():
    data = request.get_json(silent=True) or {}
    path = data.get("path", "")
    if not path or not isinstance(path, str):
        return api_error("api.no_path", 400)

    # Safety: only allow deletion strictly inside movies_dir or series_dir
    if not (_is_within(path, config["movies_dir"]) or _is_within(path, config["series_dir"])):
        log.warning("Refused NAS delete outside media dirs: %s", path)
        return api_error("api.path_outside_media", 403)

    target = os.path.realpath(path)
    if not os.path.lexists(target):
        return api_error("api.path_not_found", 404)
    try:
        _delete_path(target)
        log.info("Deleted NAS path: %s", target)
        return jsonify({"ok": True})
    except Exception as e:
        log.exception("NAS delete failed: %s", target)
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/delete", methods=["POST"])
@require_auth
@require_sane_dirs
@require_no_move
def api_delete():
    data = request.get_json(silent=True) or {}
    path = data.get("path") or data.get("source_top", "")
    if not path or not isinstance(path, str):
        return api_error("api.no_path", 400)

    # Strictly inside download_dir — never the download_dir itself
    if not _is_within(path, config["download_dir"]):
        log.warning("Refused delete outside download_dir: %s", path)
        return api_error("api.path_outside_downloads", 403)

    target = os.path.realpath(path)
    if not os.path.lexists(target):
        return api_error("api.path_not_found", 404)
    try:
        _delete_path(target)
        log.info("Deleted: %s", target)
        return jsonify({"ok": True})
    except Exception as e:
        log.exception("Delete failed: %s", target)
        return jsonify({"ok": False, "error": str(e)}), 500


# Movie folders for the manual "replace" pick; listing the NAS once a minute is enough
_movie_index: MovieIndex | None = None
_movie_index_at = 0.0
_movie_index_lock = threading.Lock()
MOVIE_INDEX_TTL = 60


def _invalidate_movie_index():
    global _movie_index
    with _movie_index_lock:
        _movie_index = None


@app.route("/api/movies/search")
@require_auth
def api_movies_search():
    global _movie_index, _movie_index_at
    query = request.args.get("q", "")[:200]
    stuck = unresponsive_dirs(config, ("movies_dir",))
    if stuck:
        return api_error("api.search_unavailable", 503, path=stuck[0])
    with _movie_index_lock:
        if _movie_index is None or time.monotonic() - _movie_index_at > MOVIE_INDEX_TTL:
            _movie_index, _movie_index_at = MovieIndex(config["movies_dir"]), time.monotonic()
        hits = _movie_index.search(query)
    return jsonify({"ok": True, "results": hits})


@app.route("/api/history")
@require_auth
def api_history():
    # Search/filter/paging run here over the whole file, not in the browser —
    # otherwise only the page that was loaded would be searchable
    limit = max(1, min(request.args.get("limit", 100, type=int), 500))
    offset = max(0, request.args.get("offset", 0, type=int))
    type_filter = request.args.get("filter", "all")
    if type_filter not in hist.FILTERS:
        type_filter = "all"
    search = request.args.get("q", "")[:200]
    entries, matched = hist.query(search, type_filter, offset, limit)
    return jsonify({"ok": True, "entries": entries, "matched": matched, "offset": offset,
                    "total": hist.count()})


@app.route("/api/space")
@require_auth
def api_space():
    return jsonify({"ok": True, "targets": disk_space(config), "warning_gb": config.get("space_warning_gb", 0)})


@app.route("/api/history/stats")
@require_auth
def api_history_stats():
    return jsonify({"ok": True, **hist.stats()})


def main():
    parser = argparse.ArgumentParser(description="Folder Mover web UI")
    parser.add_argument("--hash-password", action="store_true",
                        help="print a password hash for auth.password_hash and exit")
    parser.add_argument("--refresh-library", action="store_true",
                        help="trigger the Jellyfin/Plex library refresh once (tests the setup) and exit")
    args = parser.parse_args()

    if args.refresh_library:
        outcome = mediaserver.refresh(config)
        if not outcome:
            raise SystemExit("No media server configured (jellyfin.url + api_key / plex.url + token).")
        for name, error in outcome.items():
            print(f"{name}: {'OK' if error is None else 'FAILED – ' + error}")
        raise SystemExit(1 if any(outcome.values()) else 0)

    if args.hash_password:
        pw = getpass.getpass("Passwort: ")
        if pw != getpass.getpass("Wiederholen: "):
            raise SystemExit("Passwörter stimmen nicht überein.")
        print(generate_password_hash(pw))
        return

    app.run(host=config.get("host", "0.0.0.0"), port=config.get("port", 8080),
            debug=False, threaded=True)


if __name__ == "__main__":
    main()
