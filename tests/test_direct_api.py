"""Tests for direct mode (Lidarr-free album downloads, direct_api.py)."""

import os

import pytest

import config
import db
import direct_api
import download_client
import metadata
import models
import processing
from config import load_config, save_config

RELEASE_MBID = "11111111-2222-3333-4444-555555555555"
RELEASE_GROUP_MBID = "66666666-7777-8888-9999-aaaaaaaaaaaa"
ARTIST_MBID = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
OTHER_RELEASE_MBID = "12345678-9abc-def0-1234-56789abcdef0"


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test.db")
    monkeypatch.setattr("db.DB_PATH", db_path)
    db.init_db()
    monkeypatch.setattr(models, "_album_index_key", None)
    yield db_path
    db.close_db()


@pytest.fixture(autouse=True)
def clear_registry():
    download_client._jobs.clear()
    download_client._album_to_nzo.clear()
    yield
    download_client._jobs.clear()
    download_client._album_to_nzo.clear()


@pytest.fixture()
def downloads(tmp_path, monkeypatch):
    path = tmp_path / "downloads"
    path.mkdir()
    monkeypatch.setattr(download_client, "DOWNLOAD_DIR", str(path))
    monkeypatch.setattr(direct_api, "DOWNLOAD_DIR", str(path))
    monkeypatch.setattr(processing, "DOWNLOAD_DIR", str(path))
    return path


@pytest.fixture()
def configured(tmp_path, monkeypatch, downloads):
    config_file = str(tmp_path / "config.json")
    monkeypatch.setattr("config.CONFIG_FILE", config_file)
    monkeypatch.delenv("DIRECT_MODE_ENABLED", raising=False)
    monkeypatch.delenv("DOWNLOAD_CLIENT_API_KEY", raising=False)
    cfg = load_config()
    cfg["direct_mode_enabled"] = True
    cfg["download_client_api_key"] = "secret"
    cfg["download_path"] = str(downloads)
    save_config(cfg)
    yield cfg


@pytest.fixture()
def client(configured):
    from app import app

    app.config["TESTING"] = True  # nosemgrep
    with app.test_client() as c:
        yield c


def _headers(key="secret"):
    return {"X-Api-Key": key}


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _release_payload(release_id=RELEASE_MBID):
    return {
        "id": release_id,
        "title": "Discovery",
        "date": "2001-03-12",
        "country": "FR",
        "artist-credit": [{
            "name": "Daft Punk",
            "artist": {"id": ARTIST_MBID, "name": "Daft Punk"},
        }],
        "release-group": {
            "id": RELEASE_GROUP_MBID,
            "first-release-date": "2001-03-12",
        },
        "media": [
            {
                "position": 1,
                "tracks": [
                    {
                        "id": "t1111111-2222-3333-4444-555555555555",
                        "number": "1",
                        "position": 1,
                        "title": "One More Time",
                        "length": 320000,
                        "recording": {
                            "id": "r1111111-2222-3333-4444-555555555555",
                            "title": "One More Time",
                        },
                    },
                    {
                        "id": "t2222222-2222-3333-4444-555555555555",
                        "number": "2",
                        "position": 2,
                        "title": "Aerodynamic",
                        "length": 212000,
                        "recording": {
                            "id": "r2222222-2222-3333-4444-555555555555",
                            "title": "Aerodynamic",
                        },
                    },
                ],
            },
            {
                "position": 2,
                "tracks": [{
                    "id": "t3333333-2222-3333-4444-555555555555",
                    "number": "1",
                    "position": 1,
                    "title": "Digital Love",
                    "length": 301000,
                    "recording": {
                        "id": "r3333333-2222-3333-4444-555555555555",
                        "title": "Digital Love",
                    },
                }],
            },
        ],
    }


def _patch_musicbrainz(monkeypatch, *, release=None, group=None,
                       release_id=None):
    calls = []

    def fake_get(url, params, label="lookup"):
        calls.append(url)
        if "/release-group/" in url:
            return _FakeResponse(group) if group else None
        if "/release/" in url:
            return _FakeResponse(release) if release else None
        return None

    monkeypatch.setattr(metadata, "_musicbrainz_get", fake_get)
    if release_id is not None:
        monkeypatch.setattr(
            metadata, "_musicbrainz_release_id", lambda a, t: release_id,
        )
    return calls


def _seed_direct_album(album_id=None, *, artist="Daft Punk",
                       title="Discovery", has_file=True):
    album_id = album_id or direct_api._direct_album_id(
        release_mbid=RELEASE_MBID,
    )
    album = {
        "id": album_id,
        "_direct": True,
        "foreignAlbumId": RELEASE_GROUP_MBID,
        "title": title,
        "releaseDate": "2001-03-12",
        "artist": {
            "id": 0,
            "artistName": artist,
            "foreignArtistId": ARTIST_MBID,
        },
        "releases": [{
            "id": 1,
            "monitored": True,
            "foreignReleaseId": RELEASE_MBID,
            "trackCount": 2,
        }],
        "tracks": [
            {
                "trackNumber": "1",
                "absoluteTrackNumber": 1,
                "mediumNumber": 1,
                "title": "One More Time",
                "duration": 320000,
                "foreignTrackId": "t1",
                "foreignRecordingId": "r1",
                "hasFile": has_file,
            },
            {
                "trackNumber": "2",
                "absoluteTrackNumber": 2,
                "mediumNumber": 1,
                "title": "Aerodynamic",
                "duration": 212000,
                "foreignTrackId": "t2",
                "foreignRecordingId": "r2",
                "hasFile": has_file,
            },
        ],
        "statistics": {"trackCount": 2, "trackFileCount": 0},
        "images": [],
    }
    models.upsert_missing_album(album, run_id=0)
    return album


# --- Config / auth plumbing -------------------------------------------------


def test_direct_mode_config_defaults_and_env(tmp_path, monkeypatch):
    assert "direct_mode_enabled" in config.ALLOWED_CONFIG_KEYS
    assert "direct_mode_enabled" in config.BOOL_CONFIG_KEYS
    assert config.coerce_config_value("direct_mode_enabled", "true") is True
    assert config.coerce_config_value("direct_mode_enabled", 0) is False
    monkeypatch.setattr(
        "config.CONFIG_FILE", str(tmp_path / "env-config.json"),
    )
    monkeypatch.delenv("DIRECT_MODE_ENABLED", raising=False)
    config.invalidate_config_cache()
    assert load_config()["direct_mode_enabled"] is False
    monkeypatch.setenv("DIRECT_MODE_ENABLED", "true")
    config.invalidate_config_cache()
    assert load_config()["direct_mode_enabled"] is True
    monkeypatch.setenv("DOWNLOAD_CLIENT_API_KEY", "env-secret")
    config.invalidate_config_cache()
    assert load_config()["download_client_api_key"] == "env-secret"


def test_direct_prefix_is_public_for_login():
    import auth

    assert "/api/direct/" in auth.PUBLIC_PREFIXES


def test_ping_disabled_returns_403(client, configured):
    cfg = load_config()
    cfg["direct_mode_enabled"] = False
    save_config(cfg)
    resp = client.get("/api/direct/ping", headers=_headers())
    assert resp.status_code == 403
    assert resp.get_json() == {"error": "Direct mode not enabled"}


def test_ping_requires_api_key(client):
    assert client.get("/api/direct/ping").status_code == 401
    resp = client.get("/api/direct/ping", headers=_headers("wrong"))
    assert resp.status_code == 401
    assert resp.get_json() == {"error": "Invalid API key"}


def test_ping_accepts_header_and_query_key(client):
    resp = client.get("/api/direct/ping", headers=_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["version"]
    assert data["audio_format"]
    assert str(data["audio_quality"])

    resp = client.get("/api/direct/ping?apikey=secret")
    assert resp.status_code == 200


def test_header_key_takes_precedence_over_query(client):
    resp = client.get(
        "/api/direct/ping?apikey=secret", headers=_headers("wrong"),
    )
    assert resp.status_code == 401


# --- MusicBrainz resolution ---------------------------------------------------


def test_resolve_by_release_mbid(monkeypatch):
    calls = _patch_musicbrainz(monkeypatch, release=_release_payload())
    album = direct_api.resolve_album_from_musicbrainz(
        release_mbid=RELEASE_MBID,
    )
    assert album is not None
    assert RELEASE_MBID in calls[-1]
    assert models.DIRECT_ALBUM_ID_BASE <= album["id"] <= 1_999_999_999
    assert album["_direct"] is True
    assert album["foreignAlbumId"] == RELEASE_GROUP_MBID
    assert album["title"] == "Discovery"
    assert album["releaseDate"] == "2001-03-12"
    assert album["artist"] == {
        "id": 0,
        "artistName": "Daft Punk",
        "foreignArtistId": ARTIST_MBID,
    }
    assert album["releases"][0]["foreignReleaseId"] == RELEASE_MBID
    assert album["releases"][0]["trackCount"] == 3
    tracks = album["tracks"]
    assert [t["absoluteTrackNumber"] for t in tracks] == [1, 2, 3]
    assert [t["mediumNumber"] for t in tracks] == [1, 1, 2]
    assert [t["trackNumber"] for t in tracks] == ["1", "2", "1"]
    assert tracks[0]["duration"] == 320000
    assert tracks[0]["foreignRecordingId"].startswith("r1111111")
    assert album["statistics"] == {"trackCount": 3, "trackFileCount": 0}
    assert album["images"][0]["remoteUrl"] == (
        f"https://coverartarchive.org/release/{RELEASE_MBID}/front"
    )
    # Deterministic for the same MBID.
    again = direct_api.resolve_album_from_musicbrainz(
        release_mbid=RELEASE_MBID,
    )
    assert again["id"] == album["id"]


def test_resolve_by_release_group_picks_official(monkeypatch):
    group = {
        "id": RELEASE_GROUP_MBID,
        "first-release-date": "2001-03-12",
        "releases": [
            {
                "id": OTHER_RELEASE_MBID,
                "status": "Bootleg",
                "date": "2001-01-01",
            },
            {
                "id": RELEASE_MBID,
                "status": "Official",
                "date": "2001-03-12",
                "media-format": "CD",
            },
        ],
    }
    calls = _patch_musicbrainz(
        monkeypatch, release=_release_payload(), group=group,
    )
    album = direct_api.resolve_album_from_musicbrainz(
        release_group_mbid=RELEASE_GROUP_MBID,
    )
    assert album is not None
    assert any(
        f"/release/{RELEASE_MBID}" in url for url in calls
    )
    assert album["releases"][0]["foreignReleaseId"] == RELEASE_MBID
    assert album["foreignAlbumId"] == RELEASE_GROUP_MBID
    assert len(album["tracks"]) == 3


def test_resolve_by_artist_and_title(monkeypatch):
    _patch_musicbrainz(
        monkeypatch,
        release=_release_payload(),
        release_id=RELEASE_MBID,
    )
    album = direct_api.resolve_album_from_musicbrainz(
        artist="Daft Punk", title="Discovery",
    )
    assert album is not None
    assert album["title"] == "Discovery"
    assert len(album["tracks"]) == 3
    assert album["id"] == direct_api._direct_album_id(
        artist="daft punk", title="discovery",
    )


def test_resolve_falls_back_to_caller_tracks(monkeypatch):
    _patch_musicbrainz(monkeypatch, release=None, release_id=None)
    monkeypatch.setattr(
        metadata, "_musicbrainz_release_id", lambda a, t: None,
    )
    album = direct_api.resolve_album_from_musicbrainz(
        artist="Daft Punk",
        title="Discovery",
        tracks=[
            {"title": "One More Time", "duration": 320000},
            {"title": "Aerodynamic", "duration": 212000},
        ],
    )
    assert album is not None
    assert album["_direct"] is True
    assert [t["title"] for t in album["tracks"]] == [
        "One More Time", "Aerodynamic",
    ]
    assert album["releases"][0]["trackCount"] == 2
    assert album["statistics"]["trackCount"] == 2


def test_resolve_invalid_mbid_is_never_interpolated(monkeypatch):
    calls = _patch_musicbrainz(monkeypatch, release=None)
    monkeypatch.setattr(
        metadata, "_musicbrainz_release_id", lambda a, t: None,
    )
    album = direct_api.resolve_album_from_musicbrainz(
        release_mbid="not-a-uuid; DROP",
        artist="Daft Punk",
        title="Discovery",
        tracks=[{"title": "One More Time"}],
    )
    assert album is not None
    assert all("not-a-uuid" not in url for url in calls)


def test_resolve_returns_none_without_identifiers(monkeypatch):
    _patch_musicbrainz(monkeypatch, release=None)
    assert direct_api.resolve_album_from_musicbrainz() is None


# --- POST /api/direct/albums ---------------------------------------------------


def test_post_album_seeds_cache_and_enqueues(client, monkeypatch):
    _patch_musicbrainz(monkeypatch, release=_release_payload())
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={"release_mbid": RELEASE_MBID},
    )
    assert resp.status_code == 202, resp.get_json()
    data = resp.get_json()
    assert data["album_id"] >= models.DIRECT_ALBUM_ID_BASE
    assert data["status"] == "queued"
    assert data["track_count"] == 3
    assert "Daft Punk" in data["name"]
    cached = models.get_cached_album_raw(data["album_id"])
    assert cached is not None
    assert cached["_direct"] is True
    assert len(cached["tracks"]) == 3
    assert download_client.is_client_album(data["album_id"])
    assert models.get_queue()[0]["album_id"] == data["album_id"]
    job = download_client.get_job(data["job_id"])
    assert job is not None
    assert job["category"] == "direct"


def test_post_album_is_idempotent_for_active_job(client, monkeypatch):
    _patch_musicbrainz(monkeypatch, release=_release_payload())
    payload = {"release_mbid": RELEASE_MBID}
    first = client.post(
        "/api/direct/albums", headers=_headers(), json=payload,
    ).get_json()
    second = client.post(
        "/api/direct/albums", headers=_headers(), json=payload,
    ).get_json()
    assert second["job_id"] == first["job_id"]
    assert second["album_id"] == first["album_id"]
    assert len(models.get_queue()) == 1


def test_post_album_rejects_invalid_payload(client, configured):
    resp = client.post(
        "/api/direct/albums", headers=_headers(), json={},
    )
    assert resp.status_code == 400
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={"artist": "A", "title": "B", "tracks": "nope"},
    )
    assert resp.status_code == 400
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={"artist": 42, "title": "B"},
    )
    assert resp.status_code == 400


def test_post_album_fallback_tracks_when_musicbrainz_fails(
    client, monkeypatch,
):
    _patch_musicbrainz(monkeypatch, release=None)
    monkeypatch.setattr(
        metadata, "_musicbrainz_release_id", lambda a, t: None,
    )
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={
            "artist": "Daft Punk",
            "title": "Discovery",
            "tracks": [{"title": "One More Time"}, {"title": "Aerodynamic"}],
        },
    )
    assert resp.status_code == 202, resp.get_json()
    data = resp.get_json()
    assert data["track_count"] == 2
    cached = models.get_cached_album_raw(data["album_id"])
    assert [t["title"] for t in cached["tracks"]] == [
        "One More Time", "Aerodynamic",
    ]


# --- Models: prune / visibility ----------------------------------------------


def test_prune_missing_albums_keeps_direct_albums():
    direct_id = models.DIRECT_ALBUM_ID_BASE + 12345
    models.upsert_missing_album(
        {"id": 5, "title": "Lidarr", "artist": {"artistName": "A"}},
        run_id=1,
    )
    models.upsert_missing_album(
        {"id": 6, "title": "Stale", "artist": {"artistName": "A"}},
        run_id=0,
    )
    _seed_direct_album(direct_id)
    pruned = models.prune_missing_albums(1)
    assert pruned == 1
    assert models.get_cached_album_raw(direct_id) is not None
    assert models.get_cached_album_raw(5) is not None
    assert models.get_cached_album_raw(6) is None


def test_direct_albums_excluded_from_lidarr_views_but_visible_by_id():
    direct = _seed_direct_album()
    models.upsert_missing_album(
        {"id": 42, "title": "Lidarr Album",
         "artist": {"artistName": "Someone"},
         "statistics": {"trackCount": 3}},
        run_id=1,
    )
    models._album_index_key = None
    assert [a["id"] for a in models.get_cached_missing_albums_summary()] == [42]
    assert {
        a["album_id"] for a in models.get_cached_album_index()
    } == {42}
    assert models.count_cached_missing_albums() == 1
    # Still visible to single-album lookups (grab naming, queue joins).
    assert models.get_cached_album(direct["id"]) is not None
    assert models.get_cached_album_raw(direct["id"])["title"] == "Discovery"
    assert models.get_cached_album_raw(999999999) is None


# --- process_album_download ----------------------------------------------------


def _forbid_lidarr(monkeypatch):
    calls = []

    def fake_request(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Lidarr must not be called for direct albums")

    retry_calls = []
    monkeypatch.setattr(processing, "lidarr_request", fake_request)
    monkeypatch.setattr(
        processing, "lidarr_request_with_retry",
        lambda *a, **k: retry_calls.append((a, k)),
    )
    return calls, retry_calls


def test_process_direct_album_loads_from_cache_without_lidarr(
    monkeypatch, downloads,
):
    album = _seed_direct_album()
    calls, retry_calls = _forbid_lidarr(monkeypatch)
    result = processing.process_album_download(
        album["id"], client_grab=True,
    )
    assert result.get("success") is True, result
    assert calls == []
    assert retry_calls == []


def test_process_direct_missing_album_logs_error(monkeypatch, downloads):
    _forbid_lidarr(monkeypatch)
    album_id = models.DIRECT_ALBUM_ID_BASE + 999
    result = processing.process_album_download(album_id, client_grab=True)
    assert result == {
        "error": f"Direct album {album_id} not found in cache"
    }
    logs = models.get_logs(log_type="album_error")["items"]
    assert any(
        f"Direct album {album_id} not found" in (row["details"] or "")
        for row in logs
    )


def test_process_cached_direct_album_falls_back_when_lidarr_fails(
    monkeypatch, configured, downloads,
):
    album = _seed_direct_album(album_id=777)
    lidarr_calls = []
    monkeypatch.setattr(
        processing, "lidarr_request",
        lambda *a, **k: lidarr_calls.append(a) or {
            "error": "LIDARR_URL not configured"
        },
    )
    retry_calls = []
    monkeypatch.setattr(
        processing, "lidarr_request_with_retry",
        lambda *a, **k: retry_calls.append((a, k)),
    )
    result = processing.process_album_download(777, client_grab=True)
    assert result.get("success") is True, result
    # Album fetch attempted once, then the cache fallback took over; the
    # Lidarr track fetch and refresh commands were skipped for the
    # _direct album.
    assert lidarr_calls == [("album/777",)]
    assert retry_calls == []
    assert album["id"] == 777


# --- Job endpoints --------------------------------------------------------------


def _register_job(album_id=None):
    album_id = album_id or direct_api._direct_album_id(
        artist="Daft Punk", title="Discovery",
    )
    nzo_id = download_client.register_grab(
        album_id, "Daft Punk - Discovery", "direct",
    )
    return album_id, nzo_id


def _completed_job_with_files(downloads):
    album_id, nzo_id = _register_job()
    storage = downloads / "Daft Punk" / "Discovery (2001)"
    storage.mkdir(parents=True)
    (storage / "01 - One More Time.mp3").write_bytes(b"fake-mp3")
    (storage / "02 - Aerodynamic.flac").write_bytes(b"fake-flac!")
    (storage / "temp_01.mp3").write_bytes(b"partial")
    (storage / "notes.txt").write_text("not audio")
    download_client.mark_completed(album_id, str(storage), size=1234)
    return album_id, nzo_id, storage


def test_get_job_queued_and_downloading_progress(client, monkeypatch):
    _album_id, nzo_id = _register_job()
    resp = client.get(
        f"/api/direct/jobs/{nzo_id}", headers=_headers(),
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "queued"
    assert data["progress"] == 0
    assert data["files"] == []

    download_client.mark_downloading(_album_id)
    monkeypatch.setattr(
        download_client, "_album_percentage", lambda album_id: 42,
    )
    data = client.get(
        f"/api/direct/jobs/{nzo_id}", headers=_headers(),
    ).get_json()
    assert data["status"] == "downloading"
    assert data["progress"] == 42


def test_get_job_completed_lists_audio_files(client, downloads):
    _aid, nzo_id, _storage = _completed_job_with_files(downloads)
    resp = client.get(f"/api/direct/jobs/{nzo_id}", headers=_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "completed"
    assert data["progress"] == 100
    assert data["size"] == 1234
    assert data["files"] == [
        {"name": "01 - One More Time.mp3", "size": 8},
        {"name": "02 - Aerodynamic.flac", "size": 10},
    ]


def test_get_job_failed_and_unknown(client):
    album_id, nzo_id = _register_job()
    download_client.mark_failed(album_id, "boom")
    data = client.get(
        f"/api/direct/jobs/{nzo_id}", headers=_headers(),
    ).get_json()
    assert data["status"] == "failed"
    assert data["error"] == "boom"
    assert data["progress"] == 0

    resp = client.get("/api/direct/jobs/nope", headers=_headers())
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Job not found"}


def test_get_job_completed_outside_download_dir_lists_no_files(
    client, downloads, tmp_path,
):
    album_id, nzo_id = _register_job()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "01 - Song.mp3").write_bytes(b"x")
    download_client.mark_completed(album_id, str(outside))
    data = client.get(
        f"/api/direct/jobs/{nzo_id}", headers=_headers(),
    ).get_json()
    assert data["status"] == "completed"
    assert data["files"] == []


def test_download_completed_audio_file(client, downloads):
    _aid, nzo_id, _storage = _completed_job_with_files(downloads)
    resp = client.get(
        f"/api/direct/jobs/{nzo_id}/files/01%20-%20One%20More%20Time.mp3",
        headers=_headers(),
    )
    assert resp.status_code == 200
    assert resp.get_data() == b"fake-mp3"


def test_download_rejects_traversal_non_audio_and_non_completed(
    client, downloads,
):
    _aid, nzo_id, storage = _completed_job_with_files(downloads)
    (downloads / "secret.mp3").write_bytes(b"secret")

    for suffix in (
        "../secret.mp3",
        "%2e%2e%2fsecret.mp3",
        "sub%2f..%2f..%2fsecret.mp3",
        "notes.txt",
        "missing.mp3",
        "temp_01.mp3",
    ):
        resp = client.get(
            f"/api/direct/jobs/{nzo_id}/files/{suffix}",
            headers=_headers(),
        )
        assert resp.status_code == 404, suffix
        assert resp.get_data() != b"secret"

    # A symlink escaping the storage dir is refused too.
    secret = downloads / "secret.mp3"
    link = storage / "link.mp3"
    try:
        os.symlink(str(secret), str(link))
    except OSError:
        pytest.skip("symlinks unavailable")
    resp = client.get(
        f"/api/direct/jobs/{nzo_id}/files/link.mp3", headers=_headers(),
    )
    assert resp.status_code == 404

    # Non-completed jobs never serve files.
    _aid2, queued_id = _register_job(
        direct_api._direct_album_id(artist="Other", title="Queued"),
    )
    queued_storage = downloads / "queued"
    queued_storage.mkdir()
    (queued_storage / "01 - Song.mp3").write_bytes(b"x")
    resp = client.get(
        f"/api/direct/jobs/{queued_id}/files/01%20-%20Song.mp3",
        headers=_headers(),
    )
    assert resp.status_code == 404

    resp = client.get(
        "/api/direct/jobs/nope/files/01%20-%20Song.mp3",
        headers=_headers(),
    )
    assert resp.status_code == 404


def test_delete_job_with_files_removes_safely(client, downloads):
    _aid, nzo_id, storage = _completed_job_with_files(downloads)
    resp = client.delete(
        f"/api/direct/jobs/{nzo_id}?delete_files=1", headers=_headers(),
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "removed": True}
    assert download_client.get_job(nzo_id) is None
    assert not storage.exists()


def test_delete_job_without_files_keeps_files(client, downloads):
    _aid, nzo_id, storage = _completed_job_with_files(downloads)
    resp = client.delete(
        f"/api/direct/jobs/{nzo_id}", headers=_headers(),
    )
    assert resp.status_code == 200
    assert download_client.get_job(nzo_id) is None
    assert (storage / "01 - One More Time.mp3").exists()

    resp = client.delete(
        "/api/direct/jobs/nope?delete_files=true", headers=_headers(),
    )
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Job not found"}


def test_job_endpoints_require_direct_mode_and_key(client, configured):
    cfg = load_config()
    cfg["direct_mode_enabled"] = False
    save_config(cfg)
    _aid, nzo_id = _register_job()
    resp = client.get(f"/api/direct/jobs/{nzo_id}", headers=_headers())
    assert resp.status_code == 403

    cfg = load_config()
    cfg["direct_mode_enabled"] = True
    save_config(cfg)
    assert client.get(f"/api/direct/jobs/{nzo_id}").status_code == 401
    assert client.delete(
        f"/api/direct/jobs/{nzo_id}",
    ).status_code == 401


# --- Code-review regression tests -------------------------------------------


def test_snake_case_caller_track_fallback_preserves_numbers(monkeypatch):
    _patch_musicbrainz(monkeypatch, release=None)
    monkeypatch.setattr(
        metadata, "_musicbrainz_release_id", lambda a, t: None,
    )
    album = direct_api.resolve_album_from_musicbrainz(
        artist="Daft Punk",
        title="Discovery",
        tracks=[
            {
                "title": "One More Time", "track_number": 3,
                "disc_number": 2, "duration_ms": 320000,
            },
            {
                "title": "Aerodynamic", "track_number": "1",
                "disc_number": 1, "duration_ms": 212000,
            },
            {
                "title": "Digital Love", "track_number": 2,
                "mediumNumber": 2, "duration": 301000,
            },
        ],
    )
    assert album is not None
    tracks = album["tracks"]
    assert [t["trackNumber"] for t in tracks] == ["3", "1", "2"]
    assert [t["mediumNumber"] for t in tracks] == [2, 1, 2]
    assert [t["duration"] for t in tracks] == [320000, 212000, 301000]
    assert [t["absoluteTrackNumber"] for t in tracks] == [1, 2, 3]


def test_release_score_prefers_media_format_and_track_count():
    cassette = {
        "status": "Official", "date": "2001-01-01",
        "media": [{"format": "Cassette", "track-count": 2}],
    }
    vinyl = {
        "status": "Official", "date": "2001-01-01",
        "media": [{"format": "Vinyl", "track-count": 2}],
    }
    digital = {
        "status": "Official", "date": "2001-01-01", "id": RELEASE_MBID,
        "media": [{"format": "Digital Media", "track-count": 2}],
    }
    cd = {
        "status": "Official", "date": "2001-01-01", "id": OTHER_RELEASE_MBID,
        "media": [{"format": "CD", "track-count": 2}],
    }
    digital_mismatch = {
        "status": "Official", "date": "2001-01-01",
        "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "media": [{"format": "Digital Media", "track-count": 99}],
    }
    assert direct_api._release_score(digital) > direct_api._release_score(
        cassette,
    )
    assert direct_api._release_score(digital) > direct_api._release_score(
        vinyl,
    )
    assert direct_api._release_score(cd) > direct_api._release_score(cassette)
    # Matching caller track count is strongly preferred.
    assert direct_api._release_score(
        digital, expected_track_count=2,
    ) > direct_api._release_score(
        digital_mismatch, expected_track_count=2,
    )
    picked = direct_api._pick_release(
        [dict(cassette, id=OTHER_RELEASE_MBID), digital_mismatch, digital],
        expected_track_count=2,
    )
    assert picked["id"] == RELEASE_MBID
    # The flat nonexistent "media-format" key alone must not be needed:
    # media-based ranking above already covers it, and a release with
    # only Cassette media scores below a Digital one.


def test_release_group_query_uses_media_and_picks_matching_release(
    monkeypatch,
):
    captured = []

    def fake_get(url, params, label="lookup"):
        captured.append((url, dict(params)))
        if url == "https://musicbrainz.org/ws/2/release":
            return _FakeResponse({"releases": [
                {
                    "id": OTHER_RELEASE_MBID, "status": "Official",
                    "date": "2001-01-01",
                    "media": [
                        {"format": "Cassette", "track-count": 3},
                    ],
                },
                {
                    "id": RELEASE_MBID, "status": "Official",
                    "date": "2001-03-12",
                    "media": [
                        {"format": "Digital Media", "track-count": 2},
                        {"format": "Digital Media", "track-count": 1},
                    ],
                },
            ]})
        if "/release/" in url:
            return _FakeResponse(_release_payload())
        return None

    monkeypatch.setattr(metadata, "_musicbrainz_get", fake_get)
    album = direct_api.resolve_album_from_musicbrainz(
        release_group_mbid=RELEASE_GROUP_MBID,
        tracks=[{"title": "One"}, {"title": "Two"}, {"title": "Three"}],
    )
    assert album is not None
    assert album["releases"][0]["foreignReleaseId"] == RELEASE_MBID
    assert album["foreignAlbumId"] == RELEASE_GROUP_MBID
    list_calls = [
        p for u, p in captured
        if u == "https://musicbrainz.org/ws/2/release"
    ]
    assert list_calls and list_calls[0]["release-group"] == RELEASE_GROUP_MBID
    assert list_calls[0]["inc"] == "media"
    assert list_calls[0]["limit"] == 100
    assert list_calls[0]["fmt"] == "json"


def test_album_from_release_never_copies_release_group_into_release_id():
    album = direct_api._album_from_release(
        {
            "title": "No Id Release", "artist-credit": [], "media": [],
        },
        album_id=123,
        release_group_mbid=RELEASE_GROUP_MBID,
        release_group={"id": RELEASE_GROUP_MBID},
        artist="A", title="T",
    )
    assert album["releases"][0]["foreignReleaseId"] == ""
    assert album["images"] == []


def test_direct_download_isolated_storage_and_no_lidarr_cover(
    monkeypatch, configured, downloads, tmp_path,
):
    album = _seed_direct_album(has_file=False)
    # Exact MusicBrainz cover on the seeded album.
    album["images"] = [{
        "coverType": "cover",
        "remoteUrl": (
            "https://coverartarchive.org/release/"
            f"{RELEASE_MBID}/front"
        ),
    }]
    models.upsert_missing_album(album, run_id=0)
    lidarr_path = tmp_path / "music"
    lidarr_path.mkdir()
    cfg = load_config()
    cfg["lidarr_path"] = str(lidarr_path)
    cfg["direct_mode_enabled"] = True
    save_config(cfg)
    _forbid_lidarr(monkeypatch)
    monkeypatch.setattr(processing, "get_valid_release_id", lambda a: 1)
    monkeypatch.setattr(
        processing, "get_itunes_artwork", lambda *a, **k: b"itunes-cover",
    )
    monkeypatch.setattr(
        processing, "get_artwork_from_url",
        lambda url: b"exact-cover",
    )
    monkeypatch.setattr(
        processing, "find_album_on_ytmusic", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        processing, "_resolve_track_artists", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        processing, "_send_album_notification", lambda *a, **k: None,
    )
    monkeypatch.setattr(processing, "set_permissions", lambda *a: None)
    monkeypatch.setattr(
        processing.vpn, "note_album_finished", lambda *a, **k: None,
    )

    def fake_download(run_tracks, album_path, a, c, state=None):
        os.makedirs(album_path, exist_ok=True)
        for t in run_tracks:
            p = os.path.join(album_path, f"{t['title']}.mp3")
            with open(p, "wb") as fh:
                fh.write(b"audio")
        return (
            [],
            [{"title": t["title"], "track_download_id": None}
             for t in run_tracks],
            0,
            {"verified_count": 0},
        )

    monkeypatch.setattr(processing, "_download_tracks", fake_download)
    monkeypatch.setattr(
        processing, "_handle_post_download", lambda *a, **k: None,
    )
    result = processing.process_album_download(
        album["id"], client_grab=True,
    )
    assert result.get("success") is True, result
    expected_album_path = str(
        downloads / "_direct" / str(album["id"]) / "Discovery (2001)"
    )
    assert result["album_path"] == expected_album_path
    cover = downloads / "_direct" / str(album["id"]) / "Discovery (2001)" / "cover.jpg"
    assert cover.read_bytes() == b"exact-cover"
    # Nothing created under lidarr_path.
    assert list(lidarr_path.rglob("cover.jpg")) == []
    assert list(lidarr_path.iterdir()) == []


def test_non_direct_cached_album_not_used_on_lidarr_failure(
    monkeypatch, configured, downloads,
):
    models.upsert_missing_album(
        {
            "id": 778,
            "title": "Stale Lidarr Album",
            "releaseDate": "2000-01-01",
            "artist": {"id": 99, "artistName": "Someone"},
            "tracks": [{
                "trackNumber": "1", "absoluteTrackNumber": 1,
                "mediumNumber": 1, "title": "Song", "duration": 1000,
                "hasFile": False,
            }],
            "statistics": {"trackCount": 1, "trackFileCount": 0},
            "images": [],
        },
        run_id=0,
    )
    monkeypatch.setattr(
        processing, "lidarr_request",
        lambda *a, **k: {"error": "LIDARR_URL not configured"},
    )
    monkeypatch.setattr(
        processing, "lidarr_request_with_retry", lambda *a, **k: None,
    )
    result = processing.process_album_download(778, client_grab=True)
    assert result == {"error": "LIDARR_URL not configured"}


def test_direct_job_endpoints_404_for_non_direct_jobs(client, downloads):
    nzo_id = download_client.register_grab(42, "Lidarr Album", "music")
    storage = downloads / "Artist" / "Album"
    storage.mkdir(parents=True)
    (storage / "01 - Song.mp3").write_bytes(b"lidarr-audio")
    download_client.mark_completed(42, str(storage))
    assert client.get(
        f"/api/direct/jobs/{nzo_id}", headers=_headers(),
    ).status_code == 404
    resp = client.get(
        f"/api/direct/jobs/{nzo_id}/files/01%20-%20Song.mp3",
        headers=_headers(),
    )
    assert resp.status_code == 404
    assert resp.get_data() != b"lidarr-audio"
    resp = client.delete(
        f"/api/direct/jobs/{nzo_id}?delete_files=1", headers=_headers(),
    )
    assert resp.status_code == 404
    # The non-direct job and its files are untouched by the direct API.
    assert download_client.get_job(nzo_id) is not None
    assert (storage / "01 - Song.mp3").exists()


def test_direct_file_null_byte_404_and_special_names_succeed(
    client, downloads,
):
    album_id, nzo_id, storage = _completed_job_with_files(downloads)
    special = "100% # Café · Song.mp3"
    (storage / special).write_bytes(b"special-audio")
    from urllib.parse import quote

    resp = client.get(
        f"/api/direct/jobs/{nzo_id}/files/{quote(special)}",
        headers=_headers(),
    )
    assert resp.status_code == 200, resp.get_data()
    assert resp.get_data() == b"special-audio"

    resp = client.get(
        f"/api/direct/jobs/{nzo_id}/files/bad%00.mp3", headers=_headers(),
    )
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "File not found"}


def test_post_album_oversized_payload_returns_400(client):
    tracks = [{"title": f"Track {i}"} for i in range(501)]
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={"artist": "A", "title": "B", "tracks": tracks},
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={"artist": "x" * 501, "title": "B"},
    )
    assert resp.status_code == 400
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={
            "artist": "A", "title": "B",
            "tracks": [{"title": "y" * 501}],
        },
    )
    assert resp.status_code == 400


# --- Caller-supplied hasFile (owned tracks must not re-download) ------------


def test_track_has_file_is_strict_boolean_only():
    assert direct_api._track_has_file({"has_file": True}) is True
    assert direct_api._track_has_file({"hasFile": True}) is True
    assert direct_api._track_has_file({"has_file": "true"}) is False
    assert direct_api._track_has_file({"has_file": "false"}) is False
    assert direct_api._track_has_file({"has_file": 1}) is False
    assert direct_api._track_has_file({"has_file": False}) is False
    assert direct_api._track_has_file({}) is False
    assert direct_api._track_has_file("One More Time") is False


def test_synthesize_album_preserves_strict_has_file():
    album = direct_api._synthesize_album(
        album_id=1,
        artist="A",
        title="T",
        tracks=[
            {"title": "One", "has_file": True},
            {"title": "Two", "hasFile": True},
            {"title": "Three", "has_file": "true"},
            {"title": "Four", "has_file": "false"},
            {"title": "Five", "has_file": 1},
            "Six",
        ],
    )
    assert [t["hasFile"] for t in album["tracks"]] == [
        True, True, False, False, False, False,
    ]
    assert album["statistics"] == {"trackCount": 6, "trackFileCount": 2}


def test_album_from_release_preserves_caller_has_file_on_match():
    album = direct_api._album_from_release(
        _release_payload(),
        album_id=123,
        release_group_mbid=RELEASE_GROUP_MBID,
        artist="Daft Punk",
        title="Discovery",
        caller_tracks=[
            {
                "title": " one   more TIME ", "has_file": True,
                "track_number": 1, "disc_number": 1,
            },
            {"title": "Aerodynamic", "hasFile": True},
            {
                "title": "Digital Love", "has_file": True,
                "track_number": 2, "disc_number": 2,
            },
            {"title": "Not On Release", "has_file": True},
        ],
    )
    by_title = {t["title"]: t["hasFile"] for t in album["tracks"]}
    assert by_title == {
        "One More Time": True,
        "Aerodynamic": True,
        # Caller track number does not match the release track: no skip.
        "Digital Love": False,
    }
    assert album["statistics"] == {"trackCount": 3, "trackFileCount": 2}


def test_album_from_release_ambiguous_caller_has_file_defaults_false():
    release = _release_payload()
    # Two release tracks share a title: a title-only caller entry cannot
    # tell which one is owned.
    for medium in release["media"]:
        for track in medium["tracks"]:
            track["title"] = "Intro"
    album = direct_api._album_from_release(
        release,
        album_id=123,
        artist="Daft Punk",
        title="Discovery",
        caller_tracks=[{"title": "Intro", "has_file": True}],
    )
    assert [t["hasFile"] for t in album["tracks"]] == [False, False, False]
    assert album["statistics"]["trackFileCount"] == 0

    # Duplicate caller entries for one release track are ambiguous too,
    # even when they carry disc/track numbers.
    album = direct_api._album_from_release(
        _release_payload(),
        album_id=123,
        artist="Daft Punk",
        title="Discovery",
        caller_tracks=[
            {
                "title": "One More Time", "has_file": True,
                "track_number": 1, "disc_number": 1,
            },
            {
                "title": "One More Time", "has_file": True,
                "track_number": 1, "disc_number": 1,
            },
        ],
    )
    assert [t["hasFile"] for t in album["tracks"]] == [False, False, False]


def test_post_album_preserves_caller_has_file(client, monkeypatch):
    _patch_musicbrainz(monkeypatch, release=_release_payload())
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={
            "release_mbid": RELEASE_MBID,
            "tracks": [
                {
                    "title": "One More Time", "has_file": True,
                    "track_number": 1, "disc_number": 1,
                },
                {
                    "title": "Aerodynamic", "has_file": "true",
                    "track_number": 2, "disc_number": 1,
                },
            ],
        },
    )
    assert resp.status_code == 202, resp.get_json()
    cached = models.get_cached_album_raw(resp.get_json()["album_id"])
    assert [t["hasFile"] for t in cached["tracks"]] == [True, False, False]
    assert cached["statistics"] == {"trackCount": 3, "trackFileCount": 1}


def test_post_album_keeps_cached_release_date_on_musicbrainz_fallback(
    client, monkeypatch,
):
    _seed_direct_album()
    _patch_musicbrainz(monkeypatch, release=None)
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={
            "release_mbid": RELEASE_MBID,
            "artist": "Daft Punk",
            "title": "Discovery",
            "tracks": [
                {"title": "One More Time", "has_file": True},
                {"title": "Aerodynamic"},
            ],
        },
    )
    assert resp.status_code == 202, resp.get_json()
    data = resp.get_json()
    # The synthesized fallback album must not drop "(2001)" from the
    # _direct folder path.
    assert "(2001)" in data["name"]
    cached = models.get_cached_album_raw(data["album_id"])
    assert cached["releaseDate"] == "2001-03-12"
    assert cached["tracks"][0]["hasFile"] is True
    assert cached["statistics"]["trackFileCount"] == 1


def test_filter_tracks_skips_has_file_tracks(tmp_path):
    tracks = [
        {
            "title": "Owned", "trackNumber": "1", "mediumNumber": 1,
            "absoluteTrackNumber": 1, "hasFile": True,
        },
        {
            "title": "Missing", "trackNumber": "2", "mediumNumber": 1,
            "absoluteTrackNumber": 2, "hasFile": False,
        },
        {
            "title": "Also Missing", "trackNumber": "3", "mediumNumber": 1,
            "absoluteTrackNumber": 3,
        },
    ]
    result = processing._filter_tracks(tracks, False, str(tmp_path))
    assert [t["title"] for t in result] == ["Missing", "Also Missing"]


# --- Caller-number strictness / all-owned guards -------------------------------


def test_malformed_caller_numbers_never_match():
    for bad in ("1a", "1.0", True, 1.5):
        album = direct_api._album_from_release(
            _release_payload(),
            album_id=123,
            artist="Daft Punk",
            title="Discovery",
            caller_tracks=[{
                "title": "One More Time", "has_file": True,
                "track_number": bad, "disc_number": 1,
            }],
        )
        assert [t["hasFile"] for t in album["tracks"]] == [
            False, False, False,
        ], bad
        # Malformed disc numbers are equally non-matching.
        album = direct_api._album_from_release(
            _release_payload(),
            album_id=123,
            artist="Daft Punk",
            title="Discovery",
            caller_tracks=[{
                "title": "One More Time", "has_file": True,
                "track_number": 1, "disc_number": bad,
            }],
        )
        assert album["tracks"][0]["hasFile"] is False, bad
    assert direct_api._caller_number(
        {"track_number": "1a"}, direct_api._TRACK_NUMBER_KEYS,
    ) is direct_api._INVALID
    assert direct_api._caller_number(
        {"track_number": -1}, direct_api._TRACK_NUMBER_KEYS,
    ) is direct_api._INVALID
    assert direct_api._caller_number(
        {"track_number": " 2 "}, direct_api._TRACK_NUMBER_KEYS,
    ) == 2
    assert direct_api._caller_number(
        {}, direct_api._TRACK_NUMBER_KEYS,
    ) is None


def test_caller_number_fallback_alias_after_none_or_empty():
    album = direct_api._album_from_release(
        _release_payload(),
        album_id=123,
        artist="Daft Punk",
        title="Discovery",
        caller_tracks=[{
            "title": "One More Time", "has_file": True,
            "track_number": None, "trackNumber": 1,
            "disc_number": "", "discNumber": 1,
        }],
    )
    assert album["tracks"][0]["hasFile"] is True
    assert direct_api._caller_number(
        {"disc_number": None, "discNumber": "2"},
        direct_api._DISC_NUMBER_KEYS,
    ) == 2
    assert direct_api._caller_number(
        {"track_number": "", "number": 3},
        direct_api._TRACK_NUMBER_KEYS,
    ) == 3


def test_post_album_all_owned_returns_400_without_side_effects(
    client, monkeypatch,
):
    seeded = _seed_direct_album(has_file=False)
    before = models.get_cached_album_raw(seeded["id"])
    _patch_musicbrainz(monkeypatch, release=_release_payload())
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={
            "release_mbid": RELEASE_MBID,
            "tracks": [
                {
                    "title": "One More Time", "has_file": True,
                    "track_number": 1, "disc_number": 1,
                },
                {
                    "title": "Aerodynamic", "has_file": True,
                    "track_number": 2, "disc_number": 1,
                },
                {
                    "title": "Digital Love", "has_file": True,
                    "track_number": 1, "disc_number": 2,
                },
            ],
        },
    )
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json() == {"error": "All tracks already have files"}
    assert download_client._jobs == {}
    assert models.get_queue() == []
    assert models.get_cached_album_raw(seeded["id"]) == before


def test_process_all_owned_direct_album_does_not_remove_cache(
    monkeypatch, downloads,
):
    album = _seed_direct_album(has_file=True)
    removed = []
    monkeypatch.setattr(
        models, "remove_missing_album", lambda album_id: removed.append(album_id),
    )
    _forbid_lidarr(monkeypatch)
    assert processing._filter_tracks(
        album["tracks"], False, str(downloads),
    ) == []
    result = processing.process_album_download(
        album["id"], client_grab=True,
    )
    assert result.get("success") is True, result
    assert removed == []
    assert models.get_cached_album_raw(album["id"]) is not None


def test_post_album_strips_whitespace_cached_release_date(
    client, monkeypatch,
):
    seeded = _seed_direct_album()
    conn = db.get_db()
    conn.execute(
        "UPDATE missing_albums_cache SET release_date = ? WHERE album_id = ?",
        ("  2001-03-12  ", seeded["id"]),
    )
    conn.commit()
    _patch_musicbrainz(monkeypatch, release=None)
    resp = client.post(
        "/api/direct/albums",
        headers=_headers(),
        json={
            "release_mbid": RELEASE_MBID,
            "artist": "Daft Punk",
            "title": "Discovery",
            "tracks": [
                {"title": "One More Time", "has_file": True},
                {"title": "Aerodynamic"},
            ],
        },
    )
    assert resp.status_code == 202, resp.get_json()
    cached = models.get_cached_album_raw(seeded["id"])
    assert cached["releaseDate"] == "2001-03-12"
