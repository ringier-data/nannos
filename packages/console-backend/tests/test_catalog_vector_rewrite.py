"""MultimodalS3Vectors.rewrite_metadata: a moved page's vector written again without embedding."""

from unittest.mock import MagicMock

from console_backend.catalog.vectorstore.s3_vectors import MultimodalS3Vectors


def _store(stored: dict[str, list[float]]) -> MultimodalS3Vectors:
    store = object.__new__(MultimodalS3Vectors)
    store.vector_bucket_name = "bucket"
    store.index_name = "catalog-1"
    store.page_content_metadata_key = "_page_content"
    store._embedding = MagicMock()
    store.client = MagicMock()

    def get_vectors(*, keys, **_):
        return {"vectors": [{"key": k, "data": {"float32": stored[k]}} for k in keys if k in stored]}

    store.client.get_vectors.side_effect = get_vectors
    return store


def test_the_stored_embedding_is_written_under_the_new_id_with_the_new_metadata():
    store = _store({"f#page_3": [0.1, 0.2]})

    written = store.rewrite_metadata([("f#page_3", "f#page_g1", 'Slide: "Yaleo"', {"page_number": 4})])

    assert written == {"f#page_g1"}
    store._embedding.embed_documents.assert_not_called()
    store._embedding.embed_with_image.assert_not_called()
    [put] = store.client.put_vectors.call_args_list
    assert put.kwargs["vectors"] == [
        {
            "key": "f#page_g1",
            "data": {"float32": [0.1, 0.2]},
            "metadata": {"page_number": 4, "_page_content": 'Slide: "Yaleo"'},
        }
    ]


def test_a_missing_stored_vector_is_left_for_the_caller_to_embed():
    store = _store({})
    assert store.rewrite_metadata([("f#page_3", "f#page_g1", "x", {})]) == set()
    store.client.put_vectors.assert_not_called()


def test_reads_go_in_batches_of_100():
    stored = {f"f#page_{i}": [float(i)] for i in range(250)}
    store = _store(stored)
    written = store.rewrite_metadata([(k, k, "x", {}) for k in stored])
    assert len(written) == 250
    assert [len(c.kwargs["keys"]) for c in store.client.get_vectors.call_args_list] == [100, 100, 50]
