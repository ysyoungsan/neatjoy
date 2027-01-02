import os
import signal
from contextlib import nullcontext
from functools import partial

from backend_core.config import BookingConfig, MessagingConfig
from backend_core.database import Database
from backend_core.services.approval_service import ApprovalService
from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.booking_history_service import BookingHistoryService
from backend_core.services.conversation_service import ConversationService
from backend_core.services.guest_session_service import GuestSessionService
from flask import Flask

from src.clients.supabase_auth_client import SupabaseAuthClient
from src.config import Config, GuestSessionConfig, JoyConfig, SupabaseAuthConfig, TicketEventConfig
from src.resources.approval import blp as ApprovalBlueprint
from src.resources.authentication import blp as AuthenticationBlueprint
from src.resources.booking_history import blp as BookingHistoryBlueprint
from src.resources.conversation import blp as ConversationBlueprint
from src.resources.guest_session import blp as GuestSessionBlueprint
from src.resources.health import blp as HealthBlueprint
from src.resources.ticket_events import blp as TicketEventBlueprint
from src.responses import ApiResponse
from src.services.ticket_event_service import TicketEventService
from src.services.ticket_events import TicketEventConsumer, ticket_updated


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)
    app.config["BOOKING_TICKET_TYPE_KEY"] = BookingConfig.ticket_type_key()
    app.config["MESSAGING"] = MessagingConfig.from_env()
    event_config = TicketEventConfig.from_env()
    ApiResponse.register(app)

    auth_config = SupabaseAuthConfig.from_env()
    guest_config = GuestSessionConfig.from_env()
    joy_config = JoyConfig.from_env()
    app.config["GUEST_SESSION_COOKIE_SECURE"] = guest_config.cookie_secure
    database_url = os.getenv("DATABASE_URL", "").strip()
    database = Database(Database.create_engine(database_url)) if database_url else None
    if database is not None:
        app.extensions["database_engine"] = database.engine
        messaging = app.config["MESSAGING"]
        updates = TicketEventService(event_config, database.session)
        app.extensions["ticket_event_service"] = updates
        ticket_updated.connect(updates.on_ticket_updated, sender=app)
        app.extensions["ticket_events"] = TicketEventConsumer(
            database, messaging, event_config, notify=partial(ticket_updated.send, app),
        )
        app.extensions["approval_service"] = ApprovalService(database.session, messaging=messaging)
        app.extensions["booking_history_service"] = BookingHistoryService(database.session)
        app.extensions["conversation_service"] = ConversationService(database.session, messaging=messaging)
        app.extensions["guest_session_service"] = GuestSessionService(
            database.session, idle_timeout_seconds=guest_config.idle_timeout_seconds,
        )

    if joy_config is not None:
        from src.agents.joy import JoyAgent
        from src.agents.tools.booking import BookingHistoryTools
        from src.clients.joy_client import JoyClient
        from src.services.joy_service import JoyService

        joy_client = JoyClient(joy_config)
        joy_agent = JoyAgent(joy_client)
        app.extensions["joy_client"] = joy_client
        app.extensions["joy_agent"] = joy_agent
        if database is not None:
            app.extensions["joy_service"] = JoyService(
                app.extensions["conversation_service"], joy_agent,
                history_tools=partial(
                    BookingHistoryTools, service=app.extensions["booking_history_service"],
                    ticket_type_key=app.config["BOOKING_TICKET_TYPE_KEY"], page_size=joy_config.booking_history_page_size,
                ),
            )

    if auth_config is not None:
        auth_client = SupabaseAuthClient(auth_config)
        app.extensions["supabase_auth_client"] = auth_client
        if database is not None:
            app.extensions["authentication_service"] = AuthenticationService(
                database.session, auth_client.verify_token,
            )

    app.register_blueprint(ApprovalBlueprint)
    app.register_blueprint(AuthenticationBlueprint)
    app.register_blueprint(BookingHistoryBlueprint)
    app.register_blueprint(ConversationBlueprint)
    app.register_blueprint(GuestSessionBlueprint)
    app.register_blueprint(HealthBlueprint)
    app.register_blueprint(TicketEventBlueprint)

    return app


app = create_app()


def run_api(app: Flask) -> None:
    debug = os.getenv("FLASK_DEBUG", "0") == "1"
    events = app.extensions.get("ticket_events")
    with events.running() if events else nullcontext():
        app.run(
            host="127.0.0.1" if debug else "0.0.0.0",
            port=8000,
            debug=debug,
            use_reloader=False,
        )


if __name__ == "__main__":
    # Let Docker shutdown follow the same cleanup path as Ctrl+C.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    run_api(app)
