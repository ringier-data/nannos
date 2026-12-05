-- rambler up
-- The OAuth redirect URI of a Nannos-held server is keyed on an immutable, opaque id instead
-- of the server's name (ADR-0018, Contract 3):
--
--   <console>/api/v1/connections/callback/<callback_id>
--
-- One redirect URI per authorization server is the RFC 9700 mix-up defense: the callback
-- refuses a login whose server is not the path's. Keying it on the name would invalidate
-- every URL registered at a provider (GitHub, Google, Salesforce) if a server were ever
-- renamed; the id never changes. It exists from the row's creation, before any provider
-- registration sends the redirect URI (dynamic registration happens on the first connect;
-- an admin who registers an OAuth app by hand gets the id reserved by the console first and
-- sent with the server, see POST /api/v1/admin/mcp-servers/redirect-uri).
--
-- "cs_" + 32 hex digits (122 random bits of a v4 UUID): not guessable, not derived from the
-- name. Rows that exist get one now; nothing outside dev ever registered the old name-based
-- URL, which is removed rather than kept as an alias.
ALTER TABLE connection_servers ADD COLUMN callback_id TEXT;
UPDATE connection_servers
   SET callback_id = 'cs_' || replace(gen_random_uuid()::text, '-', '')
 WHERE callback_id IS NULL;
ALTER TABLE connection_servers
    ALTER COLUMN callback_id SET DEFAULT 'cs_' || replace(gen_random_uuid()::text, '-', ''),
    ALTER COLUMN callback_id SET NOT NULL,
    ADD CONSTRAINT connection_servers_callback_id_key UNIQUE (callback_id),
    ADD CONSTRAINT connection_servers_callback_id_shape CHECK (callback_id ~ '^cs_[0-9a-f]{32}$');

-- Immutable: a changed id would break every redirect URI registered with it.
CREATE FUNCTION connection_servers_keep_callback_id() RETURNS trigger AS $$
BEGIN
    IF NEW.callback_id IS DISTINCT FROM OLD.callback_id THEN
        RAISE EXCEPTION 'connection_servers.callback_id is immutable';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER connection_servers_keep_callback_id
    BEFORE UPDATE OF callback_id ON connection_servers
    FOR EACH ROW EXECUTE FUNCTION connection_servers_keep_callback_id();

-- rambler down
DROP TRIGGER IF EXISTS connection_servers_keep_callback_id ON connection_servers;
DROP FUNCTION IF EXISTS connection_servers_keep_callback_id();
ALTER TABLE connection_servers
    DROP CONSTRAINT IF EXISTS connection_servers_callback_id_shape,
    DROP CONSTRAINT IF EXISTS connection_servers_callback_id_key,
    DROP COLUMN IF EXISTS callback_id;
