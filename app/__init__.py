"""
Flask Application Factory with PostgreSQL Connection
"""

import os
from flask import Flask
from dotenv import load_dotenv
from app.models import db

# Load environment variables from .env file if present
load_dotenv()


def create_app():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "simul-secret-key-2026")

    # PostgreSQL Database URL
    db_url = os.environ.get("DATABASE_URL")
    if db_url and db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)

    # Defaults to local PostgreSQL on port 5432 with database cbs_project
    app.config["SQLALCHEMY_DATABASE_URI"] = (
        db_url or "postgresql://postgres:Password@localhost:5432/cbs_project"
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    # Initialize extensions
    db.init_app(app)

    with app.app_context():
        try:
            from sqlalchemy import text
            from app.models import LLMTokenUsage, TeacherBatch
            LLMTokenUsage.__table__.create(bind=db.engine, checkfirst=True)
            TeacherBatch.__table__.create(bind=db.engine, checkfirst=True)
            db.session.execute(
                text("ALTER TABLE scenarios ADD COLUMN IF NOT EXISTS target_batch VARCHAR(80)")
            )
            db.session.execute(
                text("ALTER TABLE scenarios ADD COLUMN IF NOT EXISTS due_date TIMESTAMP")
            )
            db.session.commit()
        except Exception as exc:
            app.logger.warning("Schema sync warning: %s", exc)
            try:
                db.session.rollback()
            except Exception:
                pass

    @app.after_request
    def disable_dashboard_cache(response):
        # Prevent browsers from serving stale cached tables after DB updates
        if not response.headers.get("Cache-Control"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # Register blueprints
    from app.routes.auth import auth_bp
    from app.routes.admin import admin_bp
    from app.routes.teacher import teacher_bp
    from app.routes.student import student_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(teacher_bp)
    app.register_blueprint(student_bp)

    return app
