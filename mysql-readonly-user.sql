-- Read-only application user for the Propguru inventory mirror (Phase 1 —
-- see docs/propguru-inventory-evaluation-design.md §3.3 and §9 PII risk).
--
-- Runs via docker-entrypoint-initdb.d after crm.sql (alphabetically "crm.sql" <
-- "mysql-readonly-user.sql"). This user physically cannot write to this database —
-- it enforces "MySQL is read-only" at the database layer, not just by application
-- convention. The sync job (src/fde_agent/api/routes/propguru/inventory.py) connects
-- as this user, never as the admin `fde` user.
--
-- NOTE: docker-entrypoint-initdb.d scripts only run on first container init (empty
-- data volume). If the `mysql` container/volume already exists from a prior `make up`,
-- either recreate the volume (`docker compose down -v mysql` — destructive, re-imports
-- crm.sql from scratch) or run the two statements below manually:
--   docker compose exec mysql mysql -uroot -p"$MYSQL_ROOT_PASSWORD" -e "<paste below>"

CREATE USER IF NOT EXISTS 'fde_reader'@'%' IDENTIFIED BY 'fde_reader_pass';
GRANT SELECT ON fde_dev.* TO 'fde_reader'@'%';
FLUSH PRIVILEGES;
