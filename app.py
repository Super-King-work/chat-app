# language: Python, file: app.py, target: Render / gunicorn gthread
# Start command: gunicorn --worker-class gthread --threads 4 -w 1 app:app --bind 0.0.0.0:$PORT

import os
import re
import uuid
import json
import time
import threading
from datetime import datetime
from io import BytesIO
from flask import Flask, render_template, jsonify, request, send_file
from flask_socketio import SocketIO, join_room, emit
from werkzeug.security import generate_password_hash, check_password_hash
import db
import b2

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get(
    'SECRET_KEY',
    'c65134e2dcbc06a8639fc4ca336d9e8c5c97cecea705994beb662aba2d4cdf13'
)

socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')

NICK_RE = re.compile(r'^[A-Za-z0-9_]{3,20}$')
MIN_PASS = 4
MAX_MSG = 2000
MAX_LOGO = 2 * 1024 * 1024
MAX_IMAGE = 5 * 1024 * 1024
MAX_VIDEO = 20 * 1024 * 1024
MAX_AUDIO = 10 * 1024 * 1024
MAX_DOC = 15 * 1024 * 1024
ROOM = 'lobby'
OWNER = 'dj_admin'
RETENTION_DAYS = int(os.environ.get('RETENTION_DAYS', '90'))
ALLOWED_EMOJI = {'👍', '❤️', '😂', '😮', '😢', '🔥'}

connected = {}
user_sids = {}
_typing = {}
TYPING_TTL = 3.0

_rate = {}
RATE_LIMIT = 20
RATE_WINDOW = 60

def rate_ok(sid):
    now = time.time()
    state = _rate.get(sid)
    if not state or now - state["window_start"] > RATE_WINDOW:
        _rate[sid] = {"count": 1, "window_start": now}
        return True
    if state["count"] >= RATE_LIMIT:
        return False
    state["count"] += 1
    return True

_cleanup_started = False

def cleanup_loop():
    global _cleanup_started
    if _cleanup_started:
        return
    _cleanup_started = True
    while True:
        try:
            rows = db.query(
                "DELETE FROM messages WHERE created_at < now() - (%s * interval '1 day') "
                "RETURNING media_key",
                (RETENTION_DAYS,)
            )
            for r in rows or []:
                if r.get('media_key'):
                    try:
                        b2.delete_key(r['media_key'])
                    except Exception:
                        pass
            db.query("DELETE FROM reactions WHERE message_id NOT IN (SELECT id FROM messages)",
                     fetch=False)
            print(f"[cleanup] purged {len(rows or [])} old messages")
        except Exception as e:
            print(f"[!] cleanup error: {e}")
        time.sleep(3600)

cleanup_thread = threading.Thread(target=cleanup_loop, daemon=True)
cleanup_thread.start()

@app.before_request
def ensure_schema():
    if not getattr(app, '_schema_ready', False):
        try:
            db.init_schema()
        except Exception as e:
            print(f"[!] schema init failed: {e}")
        app._schema_ready = True

def user_from_device(device_id):
    if not device_id:
        return None
    rows = db.query(
        "SELECT u.id AS user_id, u.nickname, u.is_admin, u.is_banned, u.last_read_message_id "
        "FROM devices d JOIN users u ON u.id = d.user_id WHERE d.device_id = %s",
        (device_id,)
    )
    return rows[0] if rows else None

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/ping')
def ping():
    return jsonify({"status": "PONG"}), 200

# ------------------------------------------------------------
# /api/me
# ------------------------------------------------------------
@app.route('/api/me', methods=['GET'])
def api_me():
    device_id = request.args.get('device_id', '').strip()
    u = user_from_device(device_id)
    if not u:
        return jsonify({"registered": False}), 200
    pw = db.query("SELECT password_hash FROM users WHERE id = %s", (u['user_id'],))
    return jsonify({
        "registered": True,
        "user_id": u['user_id'],
        "nickname": u['nickname'],
        "has_password": bool(pw and pw[0]['password_hash']),
        "is_admin": u['is_admin'],
        "is_banned": u['is_banned'],
        "last_read": u['last_read_message_id'],
    }), 200

# ------------------------------------------------------------
# /api/register
# ------------------------------------------------------------
@app.route('/api/register', methods=['POST'])
def api_register():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    nickname = (body.get('nickname') or '').strip()
    password = body.get('password') or ''

    if not device_id:
        return jsonify({"error": "device_id required"}), 400
    if not NICK_RE.match(nickname):
        return jsonify({"error": "nickname must be 3-20 chars, letters/numbers/underscore"}), 400
    if len(password) < MIN_PASS:
        return jsonify({"error": f"password must be at least {MIN_PASS} chars"}), 400

    existing = user_from_device(device_id)
    if existing:
        return jsonify({
            "registered": True,
            "user_id": existing['user_id'],
            "nickname": existing['nickname'],
            "is_admin": existing['is_admin'],
        }), 200

    if db.query("SELECT id FROM users WHERE nickname_lower = %s", (nickname.lower(),)):
        return jsonify({"error": "nickname already taken"}), 409

    is_admin = nickname.lower() == OWNER
    pw_hash = generate_password_hash(password)
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (nickname, nickname_lower, password_hash, is_admin, last_seen) "
                "VALUES (%s, %s, %s, %s, now()) RETURNING id",
                (nickname, nickname.lower(), pw_hash, is_admin)
            )
            user_id = cur.fetchone()[0]
            cur.execute("INSERT INTO devices (device_id, user_id) VALUES (%s, %s)",
                        (device_id, user_id))
        conn.commit()
    except Exception as e:
        conn.rollback()
        return jsonify({"error": f"register failed: {e}"}), 500
    finally:
        db.put_conn(conn)

    return jsonify({
        "registered": True,
        "user_id": user_id,
        "nickname": nickname,
        "is_admin": is_admin,
    }), 201

# ------------------------------------------------------------
# /api/login
# ------------------------------------------------------------
@app.route('/api/login', methods=['POST'])
def api_login():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    nickname = (body.get('nickname') or '').strip()
    password = body.get('password') or ''

    if not device_id or not nickname or not password:
        return jsonify({"error": "device_id, nickname and password required"}), 400

    rows = db.query(
        "SELECT id, nickname, password_hash, is_admin, is_banned FROM users WHERE nickname_lower = %s",
        (nickname.lower(),)
    )
    if not rows or not rows[0]['password_hash']:
        return jsonify({"error": "invalid nickname or password"}), 401
    user = rows[0]
    if not check_password_hash(user['password_hash'], password):
        return jsonify({"error": "invalid nickname or password"}), 401
    if user['is_banned']:
        return jsonify({"error": "this nickname is banned"}), 403

    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM devices WHERE device_id = %s", (device_id,))
            if cur.fetchone():
                cur.execute("UPDATE devices SET user_id = %s WHERE device_id = %s",
                            (user['id'], device_id))
            else:
                cur.execute("INSERT INTO devices (device_id, user_id) VALUES (%s, %s)",
                            (device_id, user['id']))
            cur.execute("UPDATE users SET last_seen = now() WHERE id = %s", (user['id'],))
        conn.commit()
    except Exception as e:
        conn.rollback()
        return jsonify({"error": f"login failed: {e}"}), 500
    finally:
        db.put_conn(conn)

    return jsonify({
        "logged_in": True,
        "user_id": user['id'],
        "nickname": user['nickname'],
        "is_admin": user['is_admin'],
    }), 200

# ------------------------------------------------------------
# /api/set-password
# ------------------------------------------------------------
@app.route('/api/set-password', methods=['POST'])
def api_set_password():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    password = body.get('password') or ''
    if not device_id or len(password) < MIN_PASS:
        return jsonify({"error": f"password must be at least {MIN_PASS} chars"}), 400
    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "device not registered"}), 404
    db.query("UPDATE users SET password_hash = %s WHERE id = %s",
             (generate_password_hash(password), u['user_id']), fetch=False)
    return jsonify({"ok": True}), 200

# ------------------------------------------------------------
# /api/change-password
# ------------------------------------------------------------
@app.route('/api/change-password', methods=['POST'])
def api_change_password():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    current = body.get('current_password') or ''
    new_pw = body.get('new_password') or ''

    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    if len(new_pw) < MIN_PASS:
        return jsonify({"error": f"new password must be at least {MIN_PASS} chars"}), 400

    rows = db.query("SELECT password_hash FROM users WHERE id = %s", (u['user_id'],))
    if not rows or not rows[0]['password_hash']:
        return jsonify({"error": "no password set"}), 400
    if not check_password_hash(rows[0]['password_hash'], current):
        return jsonify({"error": "current password is incorrect"}), 401

    db.query("UPDATE users SET password_hash = %s WHERE id = %s",
             (generate_password_hash(new_pw), u['user_id']), fetch=False)
    return jsonify({"ok": True}), 200

# ------------------------------------------------------------
# /api/change-username
# ------------------------------------------------------------
@app.route('/api/change-username', methods=['POST'])
def api_change_username():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    new_nick = (body.get('nickname') or '').strip()

    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    if not NICK_RE.match(new_nick):
        return jsonify({"error": "3-20 chars, letters/numbers/underscore"}), 400
    if new_nick.lower() == OWNER and u['nickname'].lower() != OWNER:
        return jsonify({"error": "reserved nickname"}), 403

    taken = db.query("SELECT id FROM users WHERE nickname_lower = %s AND id <> %s",
                     (new_nick.lower(), u['user_id']))
    if taken:
        return jsonify({"error": "nickname already taken"}), 409

    db.query("UPDATE users SET nickname = %s, nickname_lower = %s WHERE id = %s",
             (new_nick, new_nick.lower(), u['user_id']), fetch=False)

    for sid, info in connected.items():
        if info['user_id'] == u['user_id']:
            info['nickname'] = new_nick
    broadcast_presence()

    return jsonify({"ok": True, "nickname": new_nick}), 200

# ------------------------------------------------------------
# /api/delete-account
# ------------------------------------------------------------
@app.route('/api/delete-account', methods=['POST'])
def api_delete_account():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    confirm = body.get('confirm') or ''

    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    if u['nickname'].lower() == OWNER:
        return jsonify({"error": "cannot delete dj_admin account"}), 403
    if confirm != 'DELETE':
        return jsonify({"error": "confirmation required"}), 400

    uid = u['user_id']
    db.query("UPDATE messages SET deleted_by = NULL WHERE deleted_by = %s", (uid,), fetch=False)
    db.query("UPDATE messages SET deleted_author = TRUE, user_id = NULL WHERE user_id = %s",
             (uid,), fetch=False)
    db.query("DELETE FROM users WHERE id = %s", (uid,), fetch=False)

    for sid, info in list(connected.items()):
        if info['user_id'] == uid:
            socketio.emit('kicked', {'reason': 'account deleted'}, to=sid)
            connected.pop(sid, None)
    s = user_sids.pop(uid, None)
    if s:
        s.clear()
    broadcast_presence()

    return jsonify({"ok": True}), 200

# ------------------------------------------------------------
# /api/message/edit
# ------------------------------------------------------------
@app.route('/api/message/edit', methods=['POST'])
def api_message_edit():
    body = request.get_json(silent=True) or {}
    u = user_from_device((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    try:
        msg_id = int(body.get('message_id') or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "bad message_id"}), 400
    new_text = (body.get('text') or '').strip()
    if not new_text or len(new_text) > MAX_MSG:
        return jsonify({"error": "invalid text"}), 400

    rows = db.query(
        "SELECT user_id, media_key FROM messages WHERE id = %s AND deleted_at IS NULL",
        (msg_id,)
    )
    if not rows:
        return jsonify({"error": "not found"}), 404
    if rows[0]['user_id'] != u['user_id']:
        return jsonify({"error": "not your message"}), 403
    if rows[0]['media_key']:
        return jsonify({"error": "cannot edit media caption"}), 400

    db.query("UPDATE messages SET text = %s, edited_at = now() WHERE id = %s",
             (new_text, msg_id), fetch=False)
    socketio.emit('message_edited', {'id': msg_id, 'text': new_text}, to=ROOM)
    return jsonify({"ok": True}), 200

# ------------------------------------------------------------
# /api/message/delete
# ------------------------------------------------------------
@app.route('/api/message/delete', methods=['POST'])
def api_message_delete():
    body = request.get_json(silent=True) or {}
    u = user_from_device((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    try:
        msg_id = int(body.get('message_id') or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "bad message_id"}), 400

    rows = db.query(
        "SELECT user_id, media_key FROM messages WHERE id = %s AND deleted_at IS NULL",
        (msg_id,)
    )
    if not rows:
        return jsonify({"error": "not found"}), 404
    if rows[0]['user_id'] != u['user_id']:
        return jsonify({"error": "not your message"}), 403

    db.query("UPDATE messages SET deleted_at = now(), deleted_by = %s WHERE id = %s",
             (u['user_id'], msg_id), fetch=False)
    if rows[0]['media_key']:
        try:
            b2.delete_key(rows[0]['media_key'])
        except Exception:
            pass
    socketio.emit('message_deleted', {'id': msg_id}, to=ROOM)
    announce_deletion(u['nickname'])
    return jsonify({"ok": True}), 200

# ------------------------------------------------------------
# POLLS
# ------------------------------------------------------------
@app.route('/api/poll', methods=['POST'])
def api_poll():
    body = request.get_json(silent=True) or {}
    u = user_from_device((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    question = (body.get('question') or '').strip()
    options = body.get('options') or []
    if not question or len(question) > 200:
        return jsonify({"error": "question must be 1-200 chars"}), 400
    if not isinstance(options, list) or len(options) < 2 or len(options) > 10:
        return jsonify({"error": "2-10 options required"}), 400
    clean = []
    for o in options:
        t = (str(o) or '').strip()
        if not t or len(t) > 100:
            return jsonify({"error": "each option must be 1-100 chars"}), 400
        clean.append(t)

    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO messages (room, user_id, text, media_type) "
                "VALUES (%s, %s, %s, 'poll') RETURNING id, created_at",
                (ROOM, u['user_id'], question)
            )
            msg_id, created_at = cur.fetchone()
            for i, t in enumerate(clean):
                cur.execute(
                    "INSERT INTO poll_options (message_id, option_text, position) "
                    "VALUES (%s, %s, %s)",
                    (msg_id, t, i)
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        return jsonify({"error": f"insert failed: {e}"}), 500
    finally:
        db.put_conn(conn)

    payload = poll_payload(msg_id, u['user_id'], u['nickname'], created_at)
    socketio.emit('message', payload, to=ROOM)
    return jsonify({"ok": True, "message": payload}), 201

@app.route('/api/poll/vote', methods=['POST'])
def api_poll_vote():
    body = request.get_json(silent=True) or {}
    u = user_from_device((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    try:
        msg_id = int(body.get('message_id') or 0)
        option_id = int(body.get('option_id') or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "bad ids"}), 400

    opt = db.query("SELECT id FROM poll_options WHERE id = %s AND message_id = %s",
                   (option_id, msg_id))
    if not opt:
        return jsonify({"error": "option not found"}), 404

    existing = db.query(
        "SELECT id FROM poll_votes WHERE option_id = %s AND user_id = %s",
        (option_id, u['user_id'])
    )
    if existing:
        db.query("DELETE FROM poll_votes WHERE id = %s", (existing[0]['id'],), fetch=False)
    else:
        db.query(
            "INSERT INTO poll_votes (option_id, user_id) VALUES (%s, %s) "
            "ON CONFLICT (option_id, user_id) DO NOTHING",
            (option_id, u['user_id']), fetch=False
        )

    payload = poll_payload(msg_id, u['user_id'], u['nickname'], None)
    socketio.emit('poll_update', {
        'message_id': msg_id,
        'options': payload['poll']['options'],
        'total': payload['poll']['total'],
        'voters': payload['poll']['voters'],
    }, to=ROOM)
    return jsonify({"ok": True, "poll": payload['poll']}), 200

def poll_payload(msg_id, author_id, author_nick, created_at):
    opts = db.query(
        "SELECT o.id, o.option_text, o.position, "
        "COALESCE(array_agg(v.user_id) FILTER (WHERE v.user_id IS NOT NULL), '{}') AS voter_ids, "
        "COALESCE(array_agg(u.nickname) FILTER (WHERE u.id IS NOT NULL), '{}') AS voter_names "
        "FROM poll_options o "
        "LEFT JOIN poll_votes v ON v.option_id = o.id "
        "LEFT JOIN users u ON u.id = v.user_id "
        "WHERE o.message_id = %s "
        "GROUP BY o.id, o.option_text, o.position "
        "ORDER BY o.position",
        (msg_id,)
    )
    total = 0
    options = []
    voters = {}
    for r in opts:
        vids = r['voter_ids'] or []
        vnames = r['voter_names'] or []
        count = len(vids)
        total += count
        options.append({
            'id': r['id'],
            'text': r['option_text'],
            'votes': count,
            'voter_ids': list(vids),
            'voter_names': list(vnames),
        })
        for uid, nn in zip(vids, vnames):
            voters.setdefault(str(uid), nn)
    return {
        'id': msg_id,
        'text': '',
        'media_type': 'poll',
        'media_url': None,
        'media_name': None,
        'lat': None, 'lon': None,
        'user_id': author_id,
        'nickname': author_nick,
        'poll': {
            'question': question_for(msg_id),
            'options': options,
            'total': total,
            'voters': voters,
        },
        'reactions': [], 'read_by': [],
        'edited_at': None,
        'ts': created_at.isoformat() if created_at else None,
    }

def question_for(msg_id):
    rows = db.query("SELECT text FROM messages WHERE id = %s", (msg_id,))
    return rows[0]['text'] if rows else ''

# ------------------------------------------------------------
# /api/unread
# ------------------------------------------------------------
@app.route('/api/unread', methods=['GET'])
def api_unread():
    device_id = request.args.get('device_id', '').strip()
    u = user_from_device(device_id)
    if not u:
        return jsonify({"unread": 0}), 200
    cursor = u['last_read_message_id'] or 0
    rows = db.query(
        "SELECT COUNT(*) AS c FROM messages WHERE room = %s AND id > %s AND deleted_at IS NULL",
        (ROOM, cursor)
    )
    return jsonify({"unread": rows[0]['c']}), 200

# ------------------------------------------------------------
# /api/signout
# ------------------------------------------------------------
@app.route('/api/signout', methods=['POST'])
def api_signout():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    if device_id:
        u = user_from_device(device_id)
        db.query("DELETE FROM devices WHERE device_id = %s", (device_id,), fetch=False)
        if u:
            db.query("UPDATE users SET last_seen = now() WHERE id = %s",
                     (u['user_id'],), fetch=False)
    return jsonify({"ok": True}), 200

# ------------------------------------------------------------
# /api/backup
# ------------------------------------------------------------
@app.route('/api/backup', methods=['GET'])
def api_backup():
    device_id = request.args.get('device_id', '').strip()
    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "not authenticated"}), 401

    rows = db.query(
        "SELECT m.id, m.text, m.media_key, m.media_type, m.media_name, m.lat, m.lon, "
        "m.created_at, m.deleted_author, COALESCE(u.nickname, 'deleted user') AS nickname "
        "FROM messages m LEFT JOIN users u ON u.id = m.user_id "
        "WHERE m.room = %s AND m.deleted_at IS NULL ORDER BY m.id",
        (ROOM,)
    )
    react_rows = db.query(
        "SELECT message_id, emoji, COUNT(*) AS c FROM reactions GROUP BY message_id, emoji"
    )
    reactions = {}
    for r in react_rows:
        reactions.setdefault(r['message_id'], []).append({"emoji": r['emoji'], "count": r['c']})

    payload = {
        "exported_at": datetime.utcnow().isoformat(),
        "scope": "full_room",
        "room": ROOM,
        "requested_by": u['nickname'],
        "retention_days": RETENTION_DAYS,
        "messages": [
            {"id": r['id'], "nickname": r['nickname'], "text": r['text'],
             "media_type": r['media_type'], "media_name": r['media_name'],
             "lat": r['lat'], "lon": r['lon'],
             "reactions": reactions.get(r['id'], []),
             "ts": r['created_at'].isoformat() if r['created_at'] else None}
            for r in rows
        ],
    }
    buf = BytesIO(json.dumps(payload, indent=2).encode('utf-8'))
    buf.seek(0)
    fname = f"backup_{u['nickname']}_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json"
    return send_file(buf, mimetype='application/json', as_attachment=True, download_name=fname)

# ============================================================
# MEDIA
# ============================================================
@app.route('/api/media', methods=['POST'])
def api_media():
    device_id = request.form.get('device_id', '').strip()
    caption = (request.form.get('caption') or '').strip()
    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "not authenticated"}), 401

    f = request.files.get('file')
    if not f:
        return jsonify({"error": "file required"}), 400

    ctype = f.mimetype or ''
    if ctype.startswith('image/'):
        if ctype not in ('image/png', 'image/jpeg', 'image/webp', 'image/gif'):
            return jsonify({"error": "unsupported image type"}), 400
        cap = MAX_IMAGE
        media_type = 'image'
    elif ctype.startswith('video/'):
        if ctype not in ('video/mp4', 'video/webm', 'video/quicktime'):
            return jsonify({"error": "unsupported video type"}), 400
        cap = MAX_VIDEO
        media_type = 'video'
    elif ctype.startswith('audio/'):
        if ctype not in ('audio/webm', 'audio/ogg', 'audio/mpeg', 'audio/mp4', 'audio/wav'):
            return jsonify({"error": "unsupported audio type"}), 400
        cap = MAX_AUDIO
        media_type = 'audio'
    else:
        cap = MAX_DOC
        media_type = 'document'

    data = f.read()
    if len(data) > cap:
        return jsonify({"error": f"file too large (max {cap // (1024*1024)} MB)"}), 400

    ext = (ctype.split('/')[-1] if '/' in ctype else 'bin').replace('jpeg', 'jpg')
    key = f"media/{uuid.uuid4().hex}.{ext}"
    b2.upload_bytes(key, data, ctype or 'application/octet-stream')

    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO messages (room, user_id, text, media_key, media_type, media_name) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, created_at",
                (ROOM, u['user_id'], caption, key, media_type, f.filename or 'file')
            )
            msg_id, created_at = cur.fetchone()
        conn.commit()
    except Exception as e:
        conn.rollback()
        b2.delete_key(key)
        return jsonify({"error": f"insert failed: {e}"}), 500
    finally:
        db.put_conn(conn)

    url = b2.signed_url(key, expires=3600)
    payload = {
        'id': msg_id, 'text': caption,
        'media_type': media_type, 'media_url': url,
        'media_name': f.filename or 'file',
        'lat': None, 'lon': None,
        'user_id': u['user_id'], 'nickname': u['nickname'],
        'reactions': [], 'read_by': [],
        'edited_at': None,
        'ts': created_at.isoformat() if created_at else None,
    }
    socketio.emit('message', payload, to=ROOM)
    return jsonify({"ok": True, "message": payload}), 201

@app.route('/api/location', methods=['POST'])
def api_location():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    try:
        lat = float(body.get('lat'))
        lon = float(body.get('lon'))
    except (TypeError, ValueError):
        return jsonify({"error": "lat/lon required"}), 400

    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO messages (room, user_id, text, media_type, lat, lon) "
                "VALUES (%s, %s, %s, 'location', %s, %s) RETURNING id, created_at",
                (ROOM, u['user_id'], (body.get('label') or ''), lat, lon)
            )
            msg_id, created_at = cur.fetchone()
        conn.commit()
    except Exception as e:
        conn.rollback()
        return jsonify({"error": f"insert failed: {e}"}), 500
    finally:
        db.put_conn(conn)

    payload = {
        'id': msg_id, 'text': body.get('label') or '',
        'media_type': 'location', 'media_url': None, 'media_name': None,
        'lat': lat, 'lon': lon,
        'user_id': u['user_id'], 'nickname': u['nickname'],
        'reactions': [], 'read_by': [],
        'edited_at': None,
        'ts': created_at.isoformat() if created_at else None,
    }
    socketio.emit('message', payload, to=ROOM)
    return jsonify({"ok": True, "message": payload}), 201

# ============================================================
# REACTIONS
# ============================================================
@app.route('/api/react', methods=['POST'])
def api_react():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    emoji = (body.get('emoji') or '').strip()
    try:
        msg_id = int(body.get('message_id') or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "bad message_id"}), 400

    u = user_from_device(device_id)
    if not u:
        return jsonify({"error": "not authenticated"}), 401
    if emoji not in ALLOWED_EMOJI:
        return jsonify({"error": "unsupported emoji"}), 400
    if msg_id <= 0:
        return jsonify({"error": "message_id required"}), 400

    existing = db.query(
        "SELECT id FROM reactions WHERE message_id = %s AND user_id = %s AND emoji = %s",
        (msg_id, u['user_id'], emoji)
    )
    if existing:
        db.query("DELETE FROM reactions WHERE id = %s", (existing[0]['id'],), fetch=False)
    else:
        db.query(
            "INSERT INTO reactions (message_id, user_id, emoji) VALUES (%s, %s, %s) "
            "ON CONFLICT (message_id, user_id, emoji) DO NOTHING",
            (msg_id, u['user_id'], emoji), fetch=False
        )

    agg = db.query(
        "SELECT emoji, COUNT(*) AS c FROM reactions WHERE message_id = %s GROUP BY emoji",
        (msg_id,)
    )
    reactions = [{"emoji": r['emoji'], "count": r['c']} for r in agg]
    socketio.emit('reactions', {'message_id': msg_id, 'reactions': reactions}, to=ROOM)
    return jsonify({"ok": True, "reactions": reactions}), 200

# ============================================================
# GROUP SETTINGS
# ============================================================
@app.route('/api/group', methods=['GET'])
def api_group_get():
    rows = db.query("SELECT name, logo_key FROM group_settings WHERE id = 1")
    g = rows[0] if rows else {"name": "Friends", "logo_key": None}
    return jsonify({
        "name": g['name'],
        "logo_url": b2.signed_url(g['logo_key']) if g['logo_key'] else None,
        "retention_days": RETENTION_DAYS
    }), 200

@app.route('/api/group', methods=['POST'])
def api_group_set():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    u = user_from_device(device_id)
    if not u or not u['is_admin']:
        return jsonify({"error": "admin only"}), 403
    name = (body.get('name') or '').strip()
    if not name or len(name) > 40:
        return jsonify({"error": "name must be 1-40 chars"}), 400
    db.query("UPDATE group_settings SET name = %s, updated_at = now() WHERE id = 1",
             (name,), fetch=False)
    emit('group', {'name': name}, broadcast=True)
    return jsonify({"ok": True, "name": name}), 200

@app.route('/api/group/logo', methods=['POST'])
def api_group_logo():
    device_id = request.form.get('device_id', '').strip()
    u = user_from_device(device_id)
    if not u or not u['is_admin']:
        return jsonify({"error": "admin only"}), 403
    f = request.files.get('file')
    if not f:
        return jsonify({"error": "file required"}), 400
    data = f.read()
    if len(data) > MAX_LOGO:
        return jsonify({"error": "logo too large (max 2MB)"}), 400
    ctype = f.mimetype or 'image/png'
    if not ctype.startswith('image/'):
        return jsonify({"error": "image only"}), 400

    key = f"group/logo_{uuid.uuid4().hex}.{ctype.split('/')[-1]}"
    b2.upload_bytes(key, data, ctype)

    old = db.query("SELECT logo_key FROM group_settings WHERE id = 1")
    db.query("UPDATE group_settings SET logo_key = %s, updated_at = now() WHERE id = 1",
             (key,), fetch=False)
    if old and old[0]['logo_key']:
        b2.delete_key(old[0]['logo_key'])

    url = b2.signed_url(key, expires=3600)
    emit('group', {'logo_url': url}, broadcast=True)
    return jsonify({"ok": True, "logo_url": url}), 200

# ============================================================
# ADMIN
# ============================================================
def require_admin(device_id):
    u = user_from_device(device_id)
    if not u or not u['is_admin']:
        return None
    return u

def announce_deletion(deleter_nickname, target_nickname=None):
    text = f"{deleter_nickname} deleted a message"
    if target_nickname and target_nickname != deleter_nickname:
        text = f"{deleter_nickname} deleted a message from {target_nickname}"
    socketio.emit('system', {'text': text}, to=ROOM)

@app.route('/api/admin/delete-message', methods=['POST'])
def admin_delete_message():
    body = request.get_json(silent=True) or {}
    u = require_admin((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "admin only"}), 403
    msg_id = body.get('message_id')
    if not msg_id:
        return jsonify({"error": "message_id required"}), 400
    rows = db.query(
        "SELECT m.media_key, COALESCE(usr.nickname, 'deleted user') AS nick "
        "FROM messages m LEFT JOIN users usr ON usr.id = m.user_id WHERE m.id = %s",
        (msg_id,)
    )
    db.query("UPDATE messages SET deleted_at = now(), deleted_by = %s WHERE id = %s",
             (u['user_id'], msg_id), fetch=False)
    if rows and rows[0]['media_key']:
        b2.delete_key(rows[0]['media_key'])
    socketio.emit('message_deleted', {'id': msg_id}, to=ROOM)
    target_nick = rows[0]['nick'] if rows else None
    announce_deletion(u['nickname'], target_nick)
    return jsonify({"ok": True}), 200

@app.route('/api/admin/ban', methods=['POST'])
def admin_ban():
    body = request.get_json(silent=True) or {}
    u = require_admin((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "admin only"}), 403
    target = (body.get('nickname') or '').strip().lower()
    if not target or target == OWNER:
        return jsonify({"error": "cannot ban this nickname"}), 403
    rows = db.query("SELECT id, is_admin FROM users WHERE nickname_lower = %s", (target,))
    if not rows:
        return jsonify({"error": "not found"}), 404
    if rows[0]['is_admin'] and u['nickname'].lower() != OWNER:
        return jsonify({"error": "only dj_admin can ban admins"}), 403
    db.query("UPDATE users SET is_banned = TRUE WHERE id = %s", (rows[0]['id'],), fetch=False)
    db.query("DELETE FROM devices WHERE user_id = %s", (rows[0]['id'],), fetch=False)
    for sid, info in list(connected.items()):
        if info['user_id'] == rows[0]['id']:
            socketio.emit('kicked', {'reason': 'banned'}, to=sid)
            connected.pop(sid, None)
    broadcast_presence()
    return jsonify({"ok": True}), 200

@app.route('/api/admin/unban', methods=['POST'])
def admin_unban():
    body = request.get_json(silent=True) or {}
    u = require_admin((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "admin only"}), 403
    target = (body.get('nickname') or '').strip().lower()
    rows = db.query("SELECT id FROM users WHERE nickname_lower = %s", (target,))
    if not rows:
        return jsonify({"error": "not found"}), 404
    db.query("UPDATE users SET is_banned = FALSE WHERE id = %s", (rows[0]['id'],), fetch=False)
    broadcast_presence()
    return jsonify({"ok": True}), 200

@app.route('/api/admin/kick', methods=['POST'])
def admin_kick():
    body = request.get_json(silent=True) or {}
    u = require_admin((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "admin only"}), 403
    target = (body.get('nickname') or '').strip().lower()
    rows = db.query("SELECT id FROM users WHERE nickname_lower = %s", (target,))
    if not rows:
        return jsonify({"error": "not found"}), 404
    uid = rows[0]['id']
    db.query("UPDATE users SET last_seen = now() WHERE id = %s", (uid,), fetch=False)
    db.query("DELETE FROM devices WHERE user_id = %s", (uid,), fetch=False)
    for sid, info in list(connected.items()):
        if info['user_id'] == uid:
            socketio.emit('kicked', {'reason': 'kicked'}, to=sid)
            connected.pop(sid, None)
    broadcast_presence()
    return jsonify({"ok": True}), 200

@app.route('/api/admin/promote', methods=['POST'])
def admin_promote():
    body = request.get_json(silent=True) or {}
    u = require_admin((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "admin only"}), 403
    if u['nickname'].lower() != OWNER:
        return jsonify({"error": "only dj_admin can promote"}), 403
    target = (body.get('nickname') or '').strip().lower()
    rows = db.query("SELECT id FROM users WHERE nickname_lower = %s", (target,))
    if not rows:
        return jsonify({"error": "not found"}), 404
    db.query("UPDATE users SET is_admin = TRUE WHERE id = %s", (rows[0]['id'],), fetch=False)
    return jsonify({"ok": True}), 200

@app.route('/api/admin/demote', methods=['POST'])
def admin_demote():
    body = request.get_json(silent=True) or {}
    u = require_admin((body.get('device_id') or '').strip())
    if not u:
        return jsonify({"error": "admin only"}), 403
    if u['nickname'].lower() != OWNER:
        return jsonify({"error": "only dj_admin can demote"}), 403
    target = (body.get('nickname') or '').strip().lower()
    if target == OWNER:
        return jsonify({"error": "cannot demote dj_admin"}), 403
    rows = db.query("SELECT id FROM users WHERE nickname_lower = %s", (target,))
    if not rows:
        return jsonify({"error": "not found"}), 404
    db.query("UPDATE users SET is_admin = FALSE WHERE id = %s", (rows[0]['id'],), fetch=False)
    return jsonify({"ok": True}), 200

@app.route('/api/admin/list', methods=['GET'])
def admin_list():
    device_id = request.args.get('device_id', '').strip()
    u = require_admin(device_id)
    if not u:
        return jsonify({"error": "admin only"}), 403
    rows = db.query("SELECT id, nickname, is_admin, is_banned FROM users ORDER BY id")
    return jsonify({"users": [
        {"user_id": r['id'], "nickname": r['nickname'],
         "is_admin": r['is_admin'], "is_banned": r['is_banned']} for r in rows
    ]}), 200

# ============================================================
# PRESENCE / TYPING
# ============================================================
def typing_names():
    now = time.time()
    expired = [uid for uid, exp in _typing.items() if exp < now]
    for uid in expired:
        _typing.pop(uid, None)
    names = []
    for uid in _typing:
        for sid, info in connected.items():
            if info['user_id'] == uid:
                names.append(info['nickname'])
                break
    return names

def all_users_presence():
    rows = db.query(
        "SELECT id, nickname, last_seen FROM users WHERE is_banned = FALSE ORDER BY nickname_lower"
    )
    out = []
    for r in rows:
        online = r['id'] in user_sids and len(user_sids[r['id']]) > 0
        out.append({
            "user_id": r['id'],
            "nickname": r['nickname'],
            "online": online,
            "last_seen": None if online else (
                r['last_seen'].isoformat() if r['last_seen'] else None
            ),
        })
    return out

def broadcast_presence():
    users = all_users_presence()
    online_count = sum(1 for u in users if u['online'])
    socketio.emit('presence', {
        'online': online_count,
        'users': users,
    }, to=ROOM)

def reactions_for(message_ids):
    if not message_ids:
        return {}
    rows = db.query(
        "SELECT message_id, emoji, COUNT(*) AS c FROM reactions "
        "WHERE message_id = ANY(%s) GROUP BY message_id, emoji",
        (list(message_ids),)
    )
    out = {}
    for r in rows:
        out.setdefault(r['message_id'], []).append({"emoji": r['emoji'], "count": r['c']})
    return out

def read_state_for(message_ids):
    if not message_ids:
        return {}
    rows = db.query(
        "SELECT id, last_read_message_id FROM users WHERE last_read_message_id >= %s",
        (min(message_ids),)
    )
    out = {}
    for mid in message_ids:
        out[mid] = [r['id'] for r in rows if (r['last_read_message_id'] or 0) >= mid]
    return out

def poll_for(message_ids):
    if not message_ids:
        return {}
    opts = db.query(
        "SELECT o.message_id, o.id, o.option_text, o.position, "
        "COALESCE(array_agg(v.user_id) FILTER (WHERE v.user_id IS NOT NULL), '{}') AS voter_ids, "
        "COALESCE(array_agg(u.nickname) FILTER (WHERE u.id IS NOT NULL), '{}') AS voter_names "
        "FROM poll_options o "
        "LEFT JOIN poll_votes v ON v.option_id = o.id "
        "LEFT JOIN users u ON u.id = v.user_id "
        "WHERE o.message_id = ANY(%s) "
        "GROUP BY o.message_id, o.id, o.option_text, o.position "
        "ORDER BY o.message_id, o.position",
        (list(message_ids),)
    )
    out = {}
    for r in opts:
        entry = out.setdefault(r['message_id'], {'options': [], 'voters': {}})
        vids = list(r['voter_ids'] or [])
        vnames = list(r['voter_names'] or [])
        entry['options'].append({
            'id': r['id'], 'text': r['option_text'],
            'votes': len(vids), 'voter_ids': vids, 'voter_names': vnames,
        })
        for uid, nn in zip(vids, vnames):
            entry['voters'][str(uid)] = nn
    for mid in out:
        out[mid]['total'] = sum(o['votes'] for o in out[mid]['options'])
    return out

def serialize_message(r, reactions_map=None, read_map=None, poll_map=None):
    url = None
    if r.get('media_key'):
        url = b2.signed_url(r['media_key'], expires=3600)
    out = {
        'id': r['id'],
        'text': r['text'] or '',
        'media_type': r.get('media_type'),
        'media_url': url,
        'media_name': r.get('media_name'),
        'lat': r.get('lat'),
        'lon': r.get('lon'),
        'user_id': r.get('user_id'),
        'nickname': r['nickname'],
        'reactions': (reactions_map or {}).get(r['id'], []),
        'read_by': (read_map or {}).get(r['id'], []),
        'edited_at': r['edited_at'].isoformat() if r.get('edited_at') else None,
        'ts': r['created_at'].isoformat() if r.get('created_at') else None,
    }
    if r.get('media_type') == 'poll' and poll_map and r['id'] in poll_map:
        out['poll'] = {
            'question': r['text'] or '',
            'options': poll_map[r['id']]['options'],
            'total': poll_map[r['id']]['total'],
            'voters': poll_map[r['id']]['voters'],
        }
    return out

# ============================================================
# SOCKET.IO
# ============================================================
@socketio.on('connect')
def on_connect(auth=None):
    sid = request.sid
    device_id = request.args.get('device_id', '').strip()
    u = user_from_device(device_id)
    if not u:
        emit('auth_error', {'error': 'device not registered'})
        return False
    if u['is_banned']:
        emit('auth_error', {'error': 'banned'})
        return False

    connected[sid] = {'user_id': u['user_id'], 'nickname': u['nickname'], 'is_admin': u['is_admin']}
    user_sids.setdefault(u['user_id'], set()).add(sid)
    join_room(ROOM)

    db.query("UPDATE users SET last_seen = now() WHERE id = %s", (u['user_id'],), fetch=False)

    print(f"[+] {u['nickname']} connected ({sid})")
    broadcast_presence()
    emit('me', {'user_id': u['user_id'], 'nickname': u['nickname'], 'is_admin': u['is_admin']})

    g = db.query("SELECT name, logo_key FROM group_settings WHERE id = 1")
    if g:
        emit('group', {
            'name': g[0]['name'],
            'logo_url': b2.signed_url(g[0]['logo_key']) if g[0]['logo_key'] else None
        })

    rows = db.query(
        "SELECT m.id, m.text, m.media_key, m.media_type, m.media_name, m.lat, m.lon, "
        "m.edited_at, m.created_at, m.user_id, m.deleted_author, "
        "COALESCE(u.nickname, 'deleted user') AS nickname "
        "FROM messages m LEFT JOIN users u ON u.id = m.user_id "
        "WHERE m.room = %s AND m.deleted_at IS NULL ORDER BY m.id DESC LIMIT 50",
        (ROOM,)
    )
    history = list(reversed(rows))
    mids = [r['id'] for r in history]
    rmap = reactions_for(mids)
    readmap = read_state_for(mids)
    pmap = poll_for(mids)
    emit('history', {'messages': [serialize_message(r, rmap, readmap, pmap) for r in history]})

@socketio.on('disconnect')
def on_disconnect(reason=None):
    sid = request.sid
    _rate.pop(sid, None)
    info = connected.pop(sid, None)
    if info:
        uid = info['user_id']
        _typing.pop(uid, None)
        s = user_sids.get(uid)
        if s:
            s.discard(sid)
            if not s:
                user_sids.pop(uid, None)
                db.query("UPDATE users SET last_seen = now() WHERE id = %s", (uid,), fetch=False)
        print(f"[-] {info['nickname']} disconnected ({sid})")
        broadcast_presence()

@socketio.on('message')
def on_message(payload):
    sid = request.sid
    info = connected.get(sid)
    if not info:
        return
    if not rate_ok(sid):
        emit('rate_limited', {'error': 'slow down'})
        return
    text = (payload.get('text') or '').strip()
    if not text:
        return
    if len(text) > MAX_MSG:
        text = text[:MAX_MSG]

    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO messages (room, user_id, text) VALUES (%s, %s, %s) RETURNING id, created_at",
                (ROOM, info['user_id'], text)
            )
            msg_id, created_at = cur.fetchone()
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"[!] message insert failed: {e}")
        return
    finally:
        db.put_conn(conn)

    emit('message', {
        'id': msg_id, 'text': text,
        'media_type': None, 'media_url': None, 'media_name': None,
        'lat': None, 'lon': None,
        'reactions': [], 'read_by': [],
        'edited_at': None,
        'user_id': info['user_id'], 'nickname': info['nickname'],
        'ts': created_at.isoformat() if created_at else None,
    }, to=ROOM)

@socketio.on('typing')
def on_typing(payload):
    sid = request.sid
    info = connected.get(sid)
    if not info:
        return
    if payload.get('typing'):
        _typing[info['user_id']] = time.time() + TYPING_TTL
    else:
        _typing.pop(info['user_id'], None)
    socketio.emit('typing', {'names': typing_names()}, to=ROOM)

@socketio.on('read')
def on_read(payload):
    sid = request.sid
    info = connected.get(sid)
    if not info:
        return
    if not rate_ok(sid):
        return
    try:
        msg_id = int(payload.get('message_id') or 0)
    except (TypeError, ValueError):
        return
    if msg_id <= 0:
        return
    db.query(
        "UPDATE users SET last_read_message_id = GREATEST(last_read_message_id, %s) WHERE id = %s",
        (msg_id, info['user_id']), fetch=False
    )
    rows = db.query(
        "SELECT id FROM messages WHERE room = %s AND id <= %s AND deleted_at IS NULL ORDER BY id DESC LIMIT 50",
        (ROOM, msg_id)
    )
    mids = [r['id'] for r in rows]
    readmap = read_state_for(mids)
    socketio.emit('read_state', {
        'user_id': info['user_id'],
        'message_id': msg_id,
        'read_by': {str(k): v for k, v in readmap.items()},
    }, to=ROOM)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
