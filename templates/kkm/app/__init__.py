from flask import Flask

def create_app():
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    
    from app.views import views_bp
    from app.api import api_bp
    from app.kkm_service import start_background_poller
    
    app.register_blueprint(views_bp)
    app.register_blueprint(api_bp)
    
    # Запускаем фоновый опрос только ПОСЛЕ успешной регистрации всех маршрутов
    start_background_poller()

    return app
