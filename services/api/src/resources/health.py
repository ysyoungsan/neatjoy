from flask.views import MethodView
from flask_smorest import Blueprint

from src.schemas import HealthSchema

blp = Blueprint("health", __name__, url_prefix="")


@blp.route("/health")
class HealthResource(MethodView):
    @blp.response(200, HealthSchema)
    def get(self):
        return {"status": "ok", "service": "ai-service"}
