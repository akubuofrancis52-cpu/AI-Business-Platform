import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
"""Add restaurant name and chosen avatar to user signup profiles."""
from sqlalchemy import inspect, text

def upgrade():
    from app import app
    from database.db import db
    with app.app_context():
        inspector = inspect(db.engine)
        columns = {column["name"] for column in inspector.get_columns("user")}
        with db.engine.begin() as connection:
            if "restaurant_name" not in columns:
                connection.execute(text("ALTER TABLE \"user\" ADD COLUMN restaurant_name VARCHAR(150)"))
            if "avatar_id" not in columns:
                if db.engine.dialect.name == "postgresql":
                    connection.execute(text("ALTER TABLE \"user\" ADD COLUMN avatar_id VARCHAR(40) NOT NULL DEFAULT 'avatar_01'"))
                else:
                    connection.execute(text("ALTER TABLE \"user\" ADD COLUMN avatar_id VARCHAR(40) NOT NULL DEFAULT 'avatar_01'"))

if __name__ == "__main__":
    upgrade()
