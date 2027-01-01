# language: Python, file: app.py, target: Render / gunicorn gthread
# Start command: gunicorn --worker-class gthread --threads 4 -w 1 app:app --bind 0.0.0.0:$PORT

import os
import re
from flask import Flask, render_template, jsonify, request
from flask_socketio import SocketIO, join_room, emit
from werkzeug.security import generate_password_hash, check_password_hash
import db

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get(
    'SECRET_KEY',
    'c65134e2dcbc06a8639fc4ca336d9e8c5c97cecea705994beb662aba2d4cdf13'
)

socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')

NICK_RE = re.compile(r'^[A-Za-z0-9_]{3,20}$')
MIN_PASS = 4
MAX_MSG = 2000
ROOM = 'lobby'

connected = {}
user_sids = {}

@app.before_request
def ensure_schema():
    if not getattr(app, '_schema_ready', False):
        db.init_schema()
        app._schema_ready = True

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
    if not device_id:
        return jsonify({"registered": False}), 200
    rows = db.query(
        "SELECT u.id AS user_id, u.nickname, u.password_hash, u.is_admin, "
        "u.last_read_message_id, d.device_id "
        "FROM devices d JOIN users u ON u.id = d.user_id "
        "WHERE d.device_id = %s",
        (device_id,)
    )
    if not rows:
        return jsonify({"registered": False}), 200
    row = rows[0]
    return jsonify({
        "registered": True,
        "user_id": row['user_id'],
        "nickname": row['nickname'],
        "has_password": row['password_hash'] is not None,
        "is_admin": row['is_admin'],
        "last_read": row['last_read_message_id'],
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

    existing_dev = db.query(
        "SELECT u.id AS user_id, u.nickname, u.is_admin FROM devices d "
        "JOIN users u ON u.id = d.user_id WHERE d.device_id = %s",
        (device_id,)
    )
    if existing_dev:
        row = existing_dev[0]
        return jsonify({
            "registered": True,
            "user_id": row['user_id'],
            "nickname": row['nickname'],
            "is_admin": row['is_admin'],
        }), 200

    taken = db.query("SELECT id FROM users WHERE nickname_lower = %s", (nickname.lower(),))
    if taken:
        return jsonify({"error": "nickname already taken"}), 409

    is_admin = nickname.lower() == 'dj_admin'
    pw_hash = generate_password_hash(password)
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (nickname, nickname_lower, password_hash, is_admin) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (nickname, nickname.lower(), pw_hash, is_admin)
            )
            user_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO devices (device_id, user_id) VALUES (%s, %s)",
                (device_id, user_id)
            )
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
        "SELECT id, nickname, password_hash, is_admin FROM users WHERE nickname_lower = %s",
        (nickname.lower(),)
    )
    if not rows or not rows[0]['password_hash']:
        return jsonify({"error": "invalid nickname or password"}), 401
    user = rows[0]
    if not check_password_hash(user['password_hash'], password):
        return jsonify({"error": "invalid nickname or password"}), 401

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
# /api/set-password — for old accounts with no password
# ------------------------------------------------------------
@app.route('/api/set-password', methods=['POST'])
def api_set_password():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    password = body.get('password') or ''
    if not device_id or len(password) < MIN_PASS:
        return jsonify({"error": f"password must be at least {MIN_PASS} chars"}), 400
    rows = db.query(
        "SELECT u.id FROM devices d JOIN users u ON u.id = d.user_id WHERE d.device_id = %s",
        (device_id,)
    )
    if not rows:
        return jsonify({"error": "device not registered"}), 404
    pw_hash = generate_password_hash(password)
    db.query("UPDATE users SET password_hash = %s WHERE id = %s",
             (pw_hash, rows[0]['id']), fetch=False)
    return jsonify({"ok": True}), 200

# ------------------------------------------------------------
# /api/unread
# ------------------------------------------------------------
@app.route('/api/unread', methods=['GET'])
def api_unread():
    device_id = request.args.get('device_id', '').strip()
    if not device_id:
        return jsonify({"unread": 0}), 200
    rows = db.query(
        "SELECT u.id, u.last_read_message_id FROM devices d "
        "JOIN users u ON u.id = d.user_id WHERE d.device_id = %s",
        (device_id,)
    )
    if not rows:
        return jsonify({"unread": 0}), 200
    user_id = rows[0]['id']
    cursor = rows[0]['last_read_message_id'] or 0
    count_rows = db.query(
        "SELECT COUNT(*) AS c FROM messages WHERE room = %s AND id > %s AND deleted_at IS NULL",
        (ROOM, cursor)
    )
    return jsonify({"unread": count_rows[0]['c']}), 200

# ------------------------------------------------------------
# /api/signout
# ------------------------------------------------------------
@app.route('/api/signout', methods=['POST'])
def api_signout():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    if device_id:
        db.query("DELETE FROM devices WHERE device_id = %s", (device_id,), fetch=False)
    return jsonify({"ok": True}), 200

# ============================================================
# SOCKET.IO
# ============================================================
def online_list():
    seen = {}
    for info in connected.values():
        seen[info['user_id']] = info['nickname']
    return [{"user_id": uid, "nickname": nick} for uid, nick in seen.items()]

@socketio.on('connect')
def on_connect(auth=None):
    sid = request.sid
    device_id = request.args.get('device_id', '').strip()
    if not device_id:
        emit('auth_error', {'error': 'device_id required'})
        return False

    rows = db.query(
        "SELECT u.id AS user_id, u.nickname, u.is_admin, u.last_read_message_id "
        "FROM devices d JOIN users u ON u.id = d.user_id WHERE d.device_id = %s",
        (device_id,)
    )
    if not rows:
        emit('auth_error', {'error': 'device not registered'})
        return False

    row = rows[0]
    user_id = row['user_id']
    nickname = row['nickname']
    is_admin = row['is_admin']

    connected[sid] = {'user_id': user_id, 'nickname': nickname, 'is_admin': is_admin}
    user_sids.setdefault(user_id, set()).add(sid)
    join_room(ROOM)

    print(f"[+] {nickname} connected ({sid})")
    emit('presence', {'online': len(user_sids), 'users': online_list()}, broadcast=True)
    emit('me', {'user_id': user_id, 'nickname': nickname, 'is_admin': is_admin})

    rows = db.query(
        "SELECT m.id, m.text, m.created_at, u.id AS user_id, u.nickname "
        "FROM messages m JOIN users u ON u.id = m.user_id "
        "WHERE m.room = %s AND m.deleted_at IS NULL ORDER BY m.id DESC LIMIT 50",
        (ROOM,)
    )
    history = list(reversed(rows))
    emit('history', {'messages': [
        {
            'id': r['id'],
            'text': r['text'],
            'user_id': r['user_id'],
            'nickname': r['nickname'],
            'ts': r['created_at'].isoformat() if r['created_at'] else None,
        } for r in history
    ]})

@socketio.on('disconnect')
def on_disconnect(reason=None):
    sid = request.sid
    info = connected.pop(sid, None)
    if info:
        uid = info['user_id']
        s = user_sids.get(uid)
        if s:
            s.discard(sid)
            if not s:
                user_sids.pop(uid, None)
        print(f"[-] {info['nickname']} disconnected ({sid})")
        emit('presence', {'online': len(user_sids), 'users': online_list()}, broadcast=True)

@socketio.on('message')
def on_message(payload):
    sid = request.sid
    info = connected.get(sid)
    if not info:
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
        'id': msg_id,
        'text': text,
        'user_id': info['user_id'],
        'nickname': info['nickname'],
        'ts': created_at.isoformat() if created_at else None,
    }, to=ROOM)

@socketio.on('read')
def on_read(payload):
    sid = request.sid
    info = connected.get(sid)
    if not info:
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

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
