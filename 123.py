from app import app, db
from sqlalchemy import inspect

with app.app_context():
    insp = inspect(db.engine)
    from templates.chat import chat_models
    for mapper in chat_models.db.Model.registry.mappers:
        # перебор моделей чата — упрощённо:
        pass

    # Проще — сверить колонки вручную по ключевым таблицам:
    for table, model_cols in {
        "group_sender_key": {"id", "room_id", "sender_id", "version",
                             "created_at", "updated_at"},
        "group_sender_key_envelope": {"id", "sender_key_id", "recipient_id",
                                      "wrapped_payload", "created_at"},
        "chat_message": {"id", "room_id", "sender_id", "ciphertext",
                         "message_type", "counter", "key_version", "created_at"},
        "chat_room": {"id", "name", "organization_id", "is_group",
                      "is_private", "creator_id", "created_at"},
    }.items():
        if table in insp.get_table_names():
            actual = {c["name"] for c in insp.get_columns(table)}
            extra = actual - model_cols      # legacy-колонки — как chain_key
            missing = model_cols - actual    # недостающие — как created_at тогда
            if extra or missing:
                print(f"{table}: лишние {sorted(extra)}, недостающие {sorted(missing)}")
