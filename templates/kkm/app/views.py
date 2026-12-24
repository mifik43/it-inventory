from flask import Blueprint, render_template

views_bp = Blueprint("views", __name__)

@views_bp.route("/")
def index():
    return render_template("index.html")

# Отдельная техническая страница лога авторемонта
@views_bp.route("/auto-repair-log")
def auto_repair_log_page():
    return render_template("auto_repair_log.html")

@views_bp.route("/kkt-firmware")
def kkt_firmware_page():
    return render_template("kkt_firmware.html")    

@views_bp.route("/cards")
def cards_dashboard_page():
    return render_template("components/cards.html")