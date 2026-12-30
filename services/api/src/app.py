import os

from backend_core.database import Database
from backend_core.services.authentication_service import AuthenticationService
from flask import Flask

from src.clients.supabase_auth_client import SupabaseAuthClient
from src.config import Config, SupabaseAuthConfig
from src.resources.health import blp as HealthBlueprint


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)

    auth_config = SupabaseAuthConfig.from_env()
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        app.extensions["database_engine"] = Database.create_engine(database_url)

    if auth_config is not None:
        auth_client = SupabaseAuthClient(auth_config)
        app.extensions["supabase_auth_client"] = auth_client
        if database_url:
            database = Database(app.extensions["database_engine"])
            app.extensions["authentication_service"] = AuthenticationService(
                database.session, auth_client.verify_token,
            )

    app.register_blueprint(HealthBlueprint)

    return app


app = create_app()


if __name__ == "__main__":
    debug = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(
        host="127.0.0.1" if debug else "0.0.0.0",
        port=8000,
        debug=debug,
    )
