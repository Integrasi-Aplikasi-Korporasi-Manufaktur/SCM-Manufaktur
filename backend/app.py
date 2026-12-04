import os

from dotenv import load_dotenv
from flask import Flask

load_dotenv()


def create_app():
    app = Flask(__name__, template_folder="../frontend/templates", static_folder="../frontend/static")
    app.secret_key = os.environ["SECRET_KEY"]  # untuk sesi login & pesan flash; isi di .env
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"  # form POST dari situs lain tidak membawa sesi login

    from backend import db
    from backend.routes import scm_api, web

    app.teardown_appcontext(db.close_db)
    app.register_blueprint(scm_api.bp)
    app.register_blueprint(scm_api.external)
    app.register_blueprint(scm_api.ops)
    app.register_blueprint(scm_api.public)
    app.register_blueprint(web.bp)
    return app
