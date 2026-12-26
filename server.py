#!/usr/bin/env python3
import os
import json
from datetime import datetime
from flask import Flask, request, jsonify

app = Flask(__name__)

DATA_DIR = "inventory_data"
os.makedirs(DATA_DIR, exist_ok=True)

@app.route('/api/submit', methods=['POST'])
def submit():
    """Принимает JSON от агента и сохраняет в файл."""
    data = request.get_json()
    if not data:
        return jsonify({"status": "error", "message": "No JSON"}), 400

    # Добавляем метку времени приёма
    data["received_at"] = datetime.now().isoformat()

    # Идентификатор устройства – лучше использовать hostname + IP, но можно и любой уникальный
    device_id = data.get("hostname", "unknown")
    ip = request.remote_addr
    data["ip"] = ip

    # Имя файла: device_id (можно заменить на серийник или UUID)
    filename = os.path.join(DATA_DIR, f"{device_id}.json")
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)

    return jsonify({"status": "ok"}), 200


@app.route('/')
def index():
    # Простая страница со списком файлов (устройств)
    files = os.listdir(DATA_DIR)
    html = "<h1>Мониторинг устройств</h1><ul>"
    for f in files:
        html += f'<li><a href="/view/{f}">{f}</a></li>'
    html += "</ul>"
    return html

@app.route('/view/<filename>')
def view_file(filename):
    # Просмотр JSON-файла устройства
    filepath = os.path.join(DATA_DIR, filename)
    if os.path.exists(filepath):
        with open(filepath, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return jsonify(data)
    else:
        return "Файл не найден", 404

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)