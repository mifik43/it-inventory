# Минимальное исправление прав PostgreSQL

Одноразово под `postgres` выдайте права и передайте владельца всех объектов приложения роли приложения:

```sql
GRANT USAGE, CREATE ON SCHEMA public TO inventory_local_app;

DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
        EXECUTE format('ALTER TABLE public.%I OWNER TO inventory_local_app', r.tablename);
    END LOOP;
    FOR r IN SELECT sequencename FROM pg_sequences WHERE schemaname = 'public' LOOP
        EXECUTE format('ALTER SEQUENCE public.%I OWNER TO inventory_local_app', r.sequencename);
    END LOOP;
END $$;

ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON TABLES TO inventory_local_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON SEQUENCES TO inventory_local_app;
```

После этого перезапустите приложение. Без передачи владельца существующие таблицы нельзя менять миграциями (`ALTER TABLE`, новые индексы), но все новые таблицы будут созданы приложением.
