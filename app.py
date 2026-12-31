# language: Python, file: app.py, target: Render / gunicorn gthread
# Start command: gunicorn --worker-class gthread --threads 4 -w 1 app:app --bind 0.0.0.0:$PORT

import os
from flask import Flask, render_template, jsonify
from flask_socketio import SocketIO

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'c65134e2dcbc06a8639fc4ca336d9e8c5c97cecea705994beb662aba2d4cdf13')

socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/ping')
def ping():
    return jsonify({"status": "PONG"}), 200

@socketio.on('connect')
def on_connect():
    print('[+] client connected')

@socketio.on('disconnect')
def on_disconnect():
    print('[-] client disconnected')

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
