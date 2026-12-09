"""The file_id cache in SQLite: what a lookup returns, how the posts cached in
the old JSON file carry over, and what the bot does when the database cannot
be used.

Every test gets its own database in a temporary directory, through the
autouse fixture in conftest.py.
"""
import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from nonnus import cache, delivery, links, media, preparation

POST_URL = "https://www.instagram.com/p/ABC123/"
ITEMS = [{"type": "photo", "file_id": "f"}]


def rows(path):
    with closing(sqlite3.connect(path)) as connection:
        return dict(connection.execute("SELECT url, version FROM posts").fetchall())


def rows_with_results(path):
    with closing(sqlite3.connect(path)) as connection:
        return dict(connection.execute("SELECT url, result FROM posts").fetchall())


def by_hand(path, statement, parameters=()):
    """Change the database the way someone editing it on the server would:
    through a connection of their own."""
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(statement, parameters)


# --- lookups ------------------------------------------------------------


def test_round_trip():
    assert cache.get_cached_inline_result(POST_URL) is None

    cache.save_cached_inline_result(POST_URL, {"caption": "c", "title": "t", "items": ITEMS})
    cached = cache.get_cached_inline_result(POST_URL)

    assert cached == {"caption": "c", "title": "t", "items": ITEMS, "version": cache.INLINE_CACHE_VERSION}


def test_keyed_by_the_normalized_url():
    cache.save_cached_inline_result("https://instagr.am/p/ABC123", {"items": ITEMS})

    assert cache.get_cached_inline_result("https://www.instagram.com/someone/p/ABC123/?igsh=xyz") is not None


def test_saving_again_replaces_the_entry():
    cache.save_cached_inline_result(POST_URL, {"items": ITEMS})
    cache.save_cached_inline_result(POST_URL, {"items": [{"type": "video", "file_id": "v"}]})

    assert cache.get_cached_inline_result(POST_URL)["items"] == [{"type": "video", "file_id": "v"}]
    assert list(rows(cache.POST_CACHE.path)) == [POST_URL]


def test_an_entry_from_an_older_version_is_not_returned():
    cache.POST_CACHE.put(POST_URL, "3", {"items": ITEMS})

    assert cache.get_cached_inline_result(POST_URL) is None


def test_an_entry_without_items_is_not_returned():
    cache.POST_CACHE.put(POST_URL, cache.INLINE_CACHE_VERSION, {"items": []})

    assert cache.get_cached_inline_result(POST_URL) is None


def test_entries_outlive_the_connection():
    cache.save_cached_inline_result(POST_URL, {"items": ITEMS})

    cache.POST_CACHE.close()

    assert cache.get_cached_inline_result(POST_URL)["items"] == ITEMS


def test_an_entry_deleted_by_hand_is_gone_at_once():
    # The reason for autocommit: a connection that kept a read transaction
    # open would go on seeing its old snapshot of the file.
    cache.save_cached_inline_result(POST_URL, {"items": ITEMS})
    assert cache.get_cached_inline_result(POST_URL) is not None

    by_hand(cache.POST_CACHE.path, "DELETE FROM posts WHERE url = ?", (POST_URL,))

    assert cache.get_cached_inline_result(POST_URL) is None


# --- a video that came without sound -------------------------------------

REEL_URL = "https://www.instagram.com/reel/ABC123/"
STORY_URL = "https://www.instagram.com/stories/some.one/3000000000000000000/"
VIDEO = [{"type": "video", "file_id": "v"}]
SILENT = {"caption": "Рилс. Без звука @someone", "title": "t", "items": VIDEO, "silent": True}


def age(url, minutes):
    by_hand(
        cache.POST_CACHE.path,
        "UPDATE posts SET saved_at = datetime('now', ?) WHERE url = ?",
        (f"-{minutes} minutes", links.normalize_post_url(url)),
    )


def test_a_silent_reel_is_served_for_an_hour():
    cache.save_cached_inline_result(REEL_URL, dict(SILENT))

    age(REEL_URL, 59)
    assert cache.get_cached_inline_result(REEL_URL)["items"] == VIDEO

    # Past the hour it reads as a miss and is downloaded again: Instagram may
    # give the sound this time.
    age(REEL_URL, 61)
    assert cache.get_cached_inline_result(REEL_URL) is None


def test_a_reel_with_sound_is_served_for_good():
    cache.save_cached_inline_result(REEL_URL, {"caption": "Рилс @someone", "title": "t", "items": VIDEO})

    age(REEL_URL, 60 * 24 * 30)

    assert cache.get_cached_inline_result(REEL_URL) is not None


def test_the_caption_does_not_decide_it():
    # A caption that says "Без звука" without the field is a reel with sound
    # as far as the cache is concerned: the field is what counts, so the
    # caption can be reworded without touching what is cached.
    cache.save_cached_inline_result(REEL_URL, {**SILENT, "silent": False})

    age(REEL_URL, 60 * 24 * 30)

    assert cache.get_cached_inline_result(REEL_URL) is not None


def test_a_silent_single_story_is_served_for_good():
    # A story leaves Instagram within a day; a silent copy beats an error.
    cache.save_cached_inline_result(STORY_URL, {**SILENT, "caption": "Сторис. Без звука @some.one"})

    age(STORY_URL, 60 * 24 * 30)

    assert cache.get_cached_inline_result(STORY_URL) is not None


def test_a_silent_entry_cached_before_the_field_existed_expires_too():
    # Written the way older versions wrote it - the warning under the
    # caption, no field - and cached days ago, like the reel that led to this.
    caption = f"Рилс @someone\n\n{cache.OLD_SILENT_VIDEO_WARNING}"
    cache.POST_CACHE.put(REEL_URL, cache.INLINE_CACHE_VERSION, {"caption": caption, "items": VIDEO})

    age(REEL_URL, 60 * 24 * 6)

    assert cache.get_cached_inline_result(REEL_URL) is None


@pytest.mark.parametrize("silent", [True, False])
def test_a_prepared_post_is_cached_with_the_field_only_when_silent(monkeypatch, tmp_path, silent):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")

    async def download_post_in_thread(url, temp_dir):
        return [media.MediaItem(video, "video", silent=silent)], "Рилс @someone"

    async def upload_items_to_storage(context, items, caption):
        return VIDEO

    monkeypatch.setattr(preparation, "download_post_in_thread", download_post_in_thread)
    monkeypatch.setattr(delivery, "upload_items_to_storage", upload_items_to_storage)

    asyncio.run(preparation.prepare_inline_post(REEL_URL, context=None))

    stored = json.loads(rows_with_results(cache.POST_CACHE.path)[REEL_URL])
    assert stored.get("silent", False) is silent


# --- when the database cannot be used ----------------------------------


def test_an_unusable_database_reads_as_a_miss_and_saving_does_not_raise(monkeypatch, tmp_path):
    # A directory where the file should be: SQLite cannot open it.
    monkeypatch.setattr(cache, "POST_CACHE", cache.PostCache(tmp_path))

    cache.save_cached_inline_result(POST_URL, {"items": ITEMS})

    assert cache.get_cached_inline_result(POST_URL) is None


def test_a_row_mangled_by_hand_reads_as_a_miss():
    cache.save_cached_inline_result(POST_URL, {"items": ITEMS})
    by_hand(cache.POST_CACHE.path, "UPDATE posts SET result = 'not json'")

    assert cache.get_cached_inline_result(POST_URL) is None


# --- carrying the JSON cache over ---------------------------------------


@pytest.fixture
def legacy_cache(tmp_path):
    """A PostCache whose database does not exist yet, next to an old JSON
    cache file; write that file, then use the cache."""
    legacy = cache.PostCache(tmp_path / "carried.sqlite3", legacy_json=tmp_path / "inline_cache.json")
    yield legacy
    legacy.close()


def write_legacy(legacy, content):
    legacy.legacy_json.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def test_the_json_cache_is_carried_over(legacy_cache):
    write_legacy(
        legacy_cache,
        {
            POST_URL: {"version": cache.INLINE_CACHE_VERSION, "caption": "c", "items": ITEMS},
            "https://www.instagram.com/p/OLD/": {"version": "3", "file_id": "old"},
        },
    )

    assert legacy_cache.get(POST_URL, cache.INLINE_CACHE_VERSION) == {"caption": "c", "items": ITEMS}
    # Carried over as it was: an old entry keeps its version and so still
    # misses, just as it did in the file.
    assert rows(legacy_cache.path) == {POST_URL: cache.INLINE_CACHE_VERSION, "https://www.instagram.com/p/OLD/": "3"}


def test_the_json_cache_is_read_only_when_the_database_is_created(legacy_cache):
    write_legacy(legacy_cache, {POST_URL: {"version": cache.INLINE_CACHE_VERSION, "items": ITEMS}})
    legacy_cache.get(POST_URL, cache.INLINE_CACHE_VERSION)
    by_hand(legacy_cache.path, "DELETE FROM posts")
    legacy_cache.close()

    assert legacy_cache.get(POST_URL, cache.INLINE_CACHE_VERSION) is None


@pytest.mark.parametrize("content", ["not json at all", "", "[1, 2]", json.dumps({POST_URL: "not a post"})])
def test_a_broken_json_cache_leaves_an_empty_database(legacy_cache, content):
    write_legacy(legacy_cache, content)

    assert legacy_cache.get(POST_URL, cache.INLINE_CACHE_VERSION) is None
    assert rows(legacy_cache.path) == {}


def test_no_json_cache_at_all(legacy_cache):
    assert legacy_cache.get(POST_URL, cache.INLINE_CACHE_VERSION) is None


def test_a_start_that_fails_mid_import_leaves_nothing_behind(legacy_cache, monkeypatch):
    write_legacy(legacy_cache, {POST_URL: {"version": cache.INLINE_CACHE_VERSION, "items": ITEMS}})

    def crash(self, connection):
        connection.execute("INSERT INTO posts (url, version, result) VALUES ('half', '5', '{}')")
        raise RuntimeError("killed mid-import")

    with monkeypatch.context() as patched:
        patched.setattr(cache.PostCache, "_import_legacy_json", crash)
        with pytest.raises(RuntimeError):
            legacy_cache.get(POST_URL, cache.INLINE_CACHE_VERSION)

    # No table, so the next start creates it and imports the file again.
    assert legacy_cache.get(POST_URL, cache.INLINE_CACHE_VERSION) == {"items": ITEMS}
    assert list(rows(legacy_cache.path)) == [POST_URL]
