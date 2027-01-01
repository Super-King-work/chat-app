# language: Python, file: app.py, target: Render / gunicorn gthread
# Start command: gunicorn --worker-class gthread --threads 4 -w 1 app:app --bind 0.0.0.0:$PORT

import os
import re
from flask import Flask, render_template, jsonify, request
from flask_socketio import SocketIO
from werkzeug.security import generate_password_hash, check_password_hash
import db

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'c65134e2dcbc06a8639fc4ca336d9e8c5c97cecea705994beb662aba2d4cdf13')

socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')

NICK_RE = re.compile(r'^[A-Za-z0-9_]{3,20}$')
MIN_PASS = 4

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
# /api/me — auto-login by device_id
# ------------------------------------------------------------
@app.route('/api/me', methods=['GET'])
def api_me():
    device_id = request.args.get('device_id', '').strip()
    if not device_id:
        return jsonify({"registered": False}), 200
    rows = db.query(
        "SELECT u.id AS user_id, u.nickname, u.password_hash, d.device_id "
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
    }), 200

# ------------------------------------------------------------
# /api/register — new nickname + password, binds this device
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
        "SELECT u.id AS user_id, u.nickname FROM devices d "
        "JOIN users u ON u.id = d.user_id WHERE d.device_id = %s",
        (device_id,)
    )
    if existing_dev:
        row = existing_dev[0]
        return jsonify({
            "registered": True,
            "user_id": row['user_id'],
            "nickname": row['nickname'],
        }), 200

    taken = db.query(
        "SELECT id FROM users WHERE nickname_lower = %s",
        (nickname.lower(),)
    )
    if taken:
        return jsonify({"error": "nickname already taken"}), 409

    pw_hash = generate_password_hash(password)

    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (nickname, nickname_lower, password_hash) "
                "VALUES (%s, %s, %s) RETURNING id",
                (nickname, nickname.lower(), pw_hash)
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
    }), 201

# ------------------------------------------------------------
# /api/login — existing nickname + password, binds new device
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
        "SELECT id, nickname, password_hash FROM users WHERE nickname_lower = %s",
        (nickname.lower(),)
    )
    if not rows or not rows[0]['password_hash']:
        return jsonify({"error": "invalid nickname or password"}), 401
    user = rows[0]

    if not check_password_hash(user['password_hash'], password):
        return jsonify({"error": "invalid nickname or password"}), 401

    existing_dev = db.query(
        "SELECT id FROM devices WHERE device_id = %s",
        (device_id,)
    )
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            if existing_dev:
                cur.execute(
                    "UPDATE devices SET user_id = %s WHERE device_id = %s",
                    (user['id'], device_id)
                )
            else:
                cur.execute(
                    "INSERT INTO devices (device_id, user_id) VALUES (%s, %s)",
                    (device_id, user['id'])
                )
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
    }), 200

# ------------------------------------------------------------
# /api/set-password — for Phase 2 users who have no password yet
# ------------------------------------------------------------
@app.route('/api/set-password', methods=['POST'])
def api_set_password():
    body = request.get_json(silent=True) or {}
    device_id = (body.get('device_id') or '').strip()
    password = body.get('password') or ''

    if not device_id or len(password) < MIN_PASS:
        return jsonify({"error": f"password must be at least {MIN_PASS} chars"}), 400

    rows = db.query(
        "SELECT u.id FROM devices d JOIN users u ON u.id = d.user_id "
        "WHERE d.device_id = %s",
        (device_id,)
    )
    if not rows:
        return jsonify({"error": "device not registered"}), 404
    user_id = rows[0]['id']

    pw_hash = generate_password_hash(password)
    db.query(
        "UPDATE users SET password_hash = %s WHERE id = %s",
        (pw_hash, user_id), fetch=False
    )
    return jsonify({"ok": True}), 200

@socketio.on('connect')
def on_connect():
    print('[+] client connected')

@socketio.on('disconnect')
def on_disconnect():
    print('[-] client disconnected')

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
