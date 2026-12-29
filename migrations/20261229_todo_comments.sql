BEGIN;
ALTER TABLE todos ADD COLUMN IF NOT EXISTS start_date DATE;
ALTER TABLE todos ADD COLUMN IF NOT EXISTS created_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS ix_todos_created_by_id ON todos(created_by_id);
CREATE TABLE IF NOT EXISTS todo_comments (
    id SERIAL PRIMARY KEY,
    todo_id INTEGER NOT NULL REFERENCES todos(id) ON DELETE CASCADE,
    author_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    body TEXT NOT NULL CONSTRAINT ck_todo_comments_body_length CHECK (char_length(body) BETWEEN 1 AND 5000),
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_todo_comments_todo_id ON todo_comments(todo_id);
CREATE INDEX IF NOT EXISTS ix_todo_comments_history ON todo_comments(todo_id, created_at DESC, id DESC);
COMMIT;
