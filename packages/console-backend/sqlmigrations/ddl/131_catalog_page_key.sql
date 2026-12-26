-- rambler up
-- A catalog page is identified by a key that survives edits of its file: a slide's id (a native
-- Google Slides object id; for .pptx, s<id> once its slide id is recorded), else the page number.
-- Backfilled here for Slides; a .pptx page keeps its number until its file is next synced. Keyed by number, a slide added near
-- the top of a large deck shifted every later page to a new number, and each of them was fetched,
-- thumbnailed and embedded again. The number stays, for display and order only: pages trade
-- numbers within a sync, so it is no longer unique.
ALTER TABLE catalog_pages ADD COLUMN page_key TEXT;
-- The id the page's vector was written under. Deletes use it rather than rebuilding it, so a vector
-- written under an older id format is still found. Backfilled for every row, indexed or not: a page
-- whose re-index was interrupted (indexed_at NULL) can still have a vector under its number, and
-- deleting an id the store does not hold is harmless.
ALTER TABLE catalog_pages ADD COLUMN vector_id TEXT;

UPDATE catalog_pages
SET page_key = COALESCE(
    CASE WHEN source_ref->>'type' = 'google_slides' THEN NULLIF(source_ref->>'page_object_id', '') END,
    page_number::text
);

UPDATE catalog_pages cp
SET vector_id = cf.source_file_id || '#page_' || cp.page_number
FROM catalog_files cf
WHERE cf.id = cp.file_id;

-- A deck synced while pages were keyed by number can hold one slide id twice (an unchanged row kept
-- an id that a neighbour was then written with). The older row gets a key no slide has, so the next
-- sync of the deck removes it the usual way: its vector (by vector_id) and its thumbnail with it.
UPDATE catalog_pages cp
SET page_key = 'legacy-' || cp.page_number
FROM catalog_pages newer
WHERE cp.file_id = newer.file_id
  AND cp.page_key = newer.page_key
  AND (cp.updated_at, cp.id) < (newer.updated_at, newer.id);

ALTER TABLE catalog_pages ALTER COLUMN page_key SET NOT NULL;
ALTER TABLE catalog_pages DROP CONSTRAINT catalog_pages_file_id_page_number_key;
ALTER TABLE catalog_pages ADD CONSTRAINT catalog_pages_file_id_page_key_key UNIQUE (file_id, page_key);

-- rambler down
ALTER TABLE catalog_pages DROP CONSTRAINT IF EXISTS catalog_pages_file_id_page_key_key;
DELETE FROM catalog_pages cp
USING catalog_pages newer
WHERE cp.file_id = newer.file_id
  AND cp.page_number = newer.page_number
  AND (cp.updated_at, cp.id) < (newer.updated_at, newer.id);
ALTER TABLE catalog_pages ADD CONSTRAINT catalog_pages_file_id_page_number_key UNIQUE (file_id, page_number);
ALTER TABLE catalog_pages DROP COLUMN IF EXISTS vector_id;
ALTER TABLE catalog_pages DROP COLUMN IF EXISTS page_key;
