-- rambler up
-- Catalog pages keyed by a key that survives edits of their file, positions and sections read
-- from Postgres at search time, and a rebuild of the vectors of every catalog holding slides.
--
-- page_key: a slide's id where the file gives one (a native Google Slides object id; s<id> for a
-- .pptx slide once its id is recorded), else the page number. Keyed by number, a slide added near
-- the top of a deck shifted every later page to a new number, and each one was fetched,
-- thumbnailed and embedded again. The number stays, for display and order only: pages trade
-- numbers within a sync, so it is no longer unique.
ALTER TABLE catalog_pages ADD COLUMN page_key TEXT;
-- A hash of what the page's vector was embedded from (its embedded text without the document
-- summary, whether an image was embedded, and the format version). A vector is embedded again
-- only when this changes. NULL: written before the hash existed, trusted as it is.
ALTER TABLE catalog_pages ADD COLUMN embed_hash TEXT;
-- The section the page belongs to: its divider's page key (NULL before the first divider).
ALTER TABLE catalog_pages ADD COLUMN section_key TEXT;

UPDATE catalog_pages
SET page_key = COALESCE(
    CASE WHEN source_ref->>'type' = 'google_slides' THEN NULLIF(source_ref->>'page_object_id', '') END,
    page_number::text
);

-- A deck synced while pages were keyed by number can hold one slide id twice. Its catalog is
-- rebuilt below (vectors included), so the older row simply goes.
DELETE FROM catalog_pages cp
USING catalog_pages newer
WHERE cp.file_id = newer.file_id
  AND cp.page_key = newer.page_key
  AND (cp.updated_at, cp.id) < (newer.updated_at, newer.id);

ALTER TABLE catalog_pages ALTER COLUMN page_key SET NOT NULL;
ALTER TABLE catalog_pages DROP CONSTRAINT catalog_pages_file_id_page_number_key;
ALTER TABLE catalog_pages ADD CONSTRAINT catalog_pages_file_id_page_key_key UNIQUE (file_id, page_key);
CREATE INDEX idx_catalog_pages_section ON catalog_pages(file_id, section_key) WHERE section_key IS NOT NULL;

-- A deck's sections, once per deck: written by each sync of the file. A page names its section
-- by section_key; a section's slide list is read from its pages.
CREATE TABLE catalog_sections (
    file_id        UUID NOT NULL REFERENCES catalog_files(id) ON DELETE CASCADE,
    -- The divider slide's page key (its slide id)
    section_key    TEXT NOT NULL,
    title          TEXT NOT NULL,
    -- Order of the section in its deck
    position       INTEGER NOT NULL,
    -- A hidden divider still starts its section, but has no page of its own
    divider_hidden BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (file_id, section_key)
);
-- A page names an existing section of its own file. A section the file no longer has is deleted
-- after the file's pages are written, so only a page whose own write failed can still name it:
-- it then loses its section rather than pointing at nothing.
ALTER TABLE catalog_pages
    ADD CONSTRAINT catalog_pages_section_fk FOREIGN KEY (file_id, section_key)
    REFERENCES catalog_sections (file_id, section_key) ON DELETE SET NULL (section_key);

-- Catalogs whose vectors the catalog worker rebuilds once: their index is deleted, their pages
-- re-embedded from what is stored (rows and thumbnails, no source fetch), and their files
-- re-extracted by a full sync so slide keys, positions and sections are filled in. A migration
-- cannot reach S3 Vectors, hence the flag.
ALTER TABLE catalogs ADD COLUMN vectors_rebuild_pending BOOLEAN NOT NULL DEFAULT FALSE;
UPDATE catalogs c
SET vectors_rebuild_pending = TRUE
WHERE EXISTS (
    SELECT 1 FROM catalog_files cf
    WHERE cf.catalog_id = c.id
      AND cf.mime_type IN (
          'application/vnd.google-apps.presentation',
          'application/vnd.openxmlformats-officedocument.presentationml.presentation'
      )
);

-- rambler down
ALTER TABLE catalogs DROP COLUMN IF EXISTS vectors_rebuild_pending;
ALTER TABLE catalog_pages DROP CONSTRAINT IF EXISTS catalog_pages_section_fk;
DROP TABLE IF EXISTS catalog_sections;
DROP INDEX IF EXISTS idx_catalog_pages_section;
ALTER TABLE catalog_pages DROP CONSTRAINT IF EXISTS catalog_pages_file_id_page_key_key;
-- Pages that share a number after slide-keyed syncs: keep the newest. Their vectors stay in the
-- index under slide-keyed ids; a full resync of the catalog after the downgrade rewrites them.
DELETE FROM catalog_pages cp
USING catalog_pages newer
WHERE cp.file_id = newer.file_id
  AND cp.page_number = newer.page_number
  AND (cp.updated_at, cp.id) < (newer.updated_at, newer.id);
ALTER TABLE catalog_pages ADD CONSTRAINT catalog_pages_file_id_page_number_key UNIQUE (file_id, page_number);
ALTER TABLE catalog_pages DROP COLUMN IF EXISTS section_key;
ALTER TABLE catalog_pages DROP COLUMN IF EXISTS embed_hash;
ALTER TABLE catalog_pages DROP COLUMN IF EXISTS page_key;
