import os

from flask import Flask
from flask_smorest import Api

from src.config import Config
from src.resources.ai import blp as AiBlueprint
from src.resources.health import blp as HealthBlueprint


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)

    api = Api(app)
    api.register_blueprint(HealthBlueprint)
    api.register_blueprint(AiBlueprint)

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=8000,
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
    )
