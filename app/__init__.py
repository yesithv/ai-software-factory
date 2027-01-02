"""AI Software Factory — Flask application factory."""

from __future__ import annotations

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from .config import PROJECT_ROOT, Settings, load_settings
from .container import build_services, services
from .logging_setup import configure_logging, get_logger, register_secret
from .ports.github import GitHubReader
from .ports.llm import LLMProvider
from .security import init_security, load_or_create_secret_key
from .services.project_status_service import ProjectReader
from .templating import register_template_helpers

__version__ = "0.4.0"

log = get_logger("app")

NAV_ITEMS = [
    ("dashboard", "dashboard.index", "Dashboard", "dashboard"),
    ("projects", "projects.index", "Projects", "projects"),
    ("issues", "issues.index", "Issues", "issues"),
    ("runs", "runs.index", "Executions", "executions"),
    ("settings", "settings.index", "Settings", "settings"),
]


def create_app(
    settings: Settings | None = None,
    *,
    github_reader: GitHubReader | None = None,
    llm_provider: LLMProvider | None = None,
    project_reader: ProjectReader | None = None,
    **development_overrides,
) -> Flask:
    """`development_overrides` (process_runner, image_transport, clone_url, is_alive, process_name,
    github_writer) are for tests."""
    if settings is None:
        load_dotenv(PROJECT_ROOT / ".env", override=False)
        settings = load_settings()

    settings.instance_path.mkdir(parents=True, exist_ok=True)
    configure_logging(settings.log_level, settings.instance_path / "logs", console=not settings.testing)
    register_secret(settings.github_token)

    app = Flask(__name__, instance_path=str(settings.instance_path.resolve()))
    app.config.update(
        SECRET_KEY=load_or_create_secret_key(settings.instance_path, settings.secret_key),
        SESSION_COOKIE_NAME="ai_factory_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        MAX_CONTENT_LENGTH=1_000_000,
        TESTING=settings.testing,
    )

    app.extensions["factory"] = build_services(settings, github_reader=github_reader, llm_provider=llm_provider,
                                               project_reader=project_reader, **development_overrides)

    init_security(app)
    register_template_helpers(app)
    _register_blueprints(app)
    _register_error_handlers(app)
    _register_context(app)

    log.info(
        "AI Software Factory %s initialized (GitHub access: %s, analysis model: %s)",
        __version__,
        app.extensions["factory"].github.auth_mode,
        app.extensions["factory"].stage_models.llm().model,
    )
    return app


def _register_blueprints(app: Flask) -> None:
    from .routes import api, dashboard, issues, projects, runs, settings as settings_routes

    app.register_blueprint(dashboard.bp)
    app.register_blueprint(projects.bp)
    app.register_blueprint(issues.bp)
    app.register_blueprint(runs.bp)
    app.register_blueprint(settings_routes.bp)
    app.register_blueprint(api.bp)


def _register_context(app: Flask) -> None:
    from .routes._helpers import active_project

    @app.context_processor
    def _inject():
        svc = services()
        return {
            "app_version": __version__,
            "nav_items": NAV_ITEMS,
            "all_projects": svc.projects.list(),
            "active_project": active_project(),
            "github_auth_mode": svc.github.auth_mode,
        }


def _register_error_handlers(app: Flask) -> None:
    titles = {
        400: "Bad request",
        403: "Forbidden",
        404: "Page not found",
        405: "Method not allowed",
        413: "Request too large",
        500: "Unexpected error",
    }

    def _render(status: int, description: str):
        if request.path.startswith("/api/"):
            return jsonify({"error": titles.get(status, "Error"), "message": description}), status
        return render_template("errors/error.html", status=status, title=titles.get(status, "Error"),
                               description=description), status

    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException):
        status = exc.code or 500
        default = "The page you are looking for does not exist." if status == 404 else "The request could not be completed."
        keep_description = status not in (404, 405) or (status == 404 and request.path.startswith("/api/"))
        description = exc.description if exc.description and keep_description else default
        if status == 405:
            description = "This action is not available with the requested method."
        return _render(status, description)

    @app.errorhandler(Exception)
    def _unexpected(exc: Exception):
        log.exception("Unhandled error on %s", request.path, extra={"error_class": exc.__class__.__name__})
        return _render(500, "Something went wrong inside the Factory. Details were written to instance/logs/factory.log.")
