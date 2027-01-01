"""Direct mode: Lidarr-free album downloads over HTTP.

An opt-in API (``direct_mode_enabled``) for external clients such as an
Aurral download-source plugin. A client asks for an album by MusicBrainz
ids and/or artist+title metadata, polls the resulting job (reusing the
download-client job registry), streams the finished audio files, and can
delete the job afterwards. No Lidarr or Prowlarr is involved: albums are
resolved against MusicBrainz, cached locally under deterministic ids in
``[DIRECT_ALBUM_ID_BASE, DIRECT_ALBUM_ID_BASE + 999_999_999]``, and run
through the normal download engine as client grabs.

Every endpoint first checks the direct-mode flag (403 when off) and then
the shared ``download_client_api_key`` (401 when missing/wrong), via
``download_client.check_direct_apikey``.
"""

import hashlib
import logging
import os
import re

from flask import Blueprint, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

import download_client
import metadata
import models
from config import load_config
from utils import InvalidRequestBody, _json_object, _str_field
from version import VERSION

logger = logging.getLogger(__name__)

bp = Blueprint("direct_api", __name__)

DOWNLOAD_DIR = os.getenv("DOWNLOAD_PATH", "")

# Re-exported for callers that look for the constant next to the API.
DIRECT_ALBUM_ID_BASE = models.DIRECT_ALBUM_ID_BASE

_AUDIO_EXTS = (".mp3", ".m4a", ".opus", ".flac", ".aac", ".ogg")

_MBID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _valid_mbid(value):
    """Return the stripped MBID if ``value`` is a UUID-shaped string."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value if _MBID_RE.match(value) else ""


def _direct_album_id(*, release_mbid=None, release_group_mbid=None,
                     artist="", title=""):
    """Deterministic local album id for a direct-mode album.

    SHA-256 of the canonical key (release MBID, else release-group MBID,
    else lowercased ``artist\\0title``), mapped into
    ``[DIRECT_ALBUM_ID_BASE, DIRECT_ALBUM_ID_BASE + 999_999_999]`` so the
    id space is disjoint from Lidarr's small positive ids.
    """
    release_mbid = _valid_mbid(release_mbid)
    release_group_mbid = _valid_mbid(release_group_mbid)
    if release_mbid:
        canonical = release_mbid.lower()
    elif release_group_mbid:
        canonical = release_group_mbid.lower()
    else:
        canonical = (
            f"{(artist or '').strip().lower()}"
            f"\0{(title or '').strip().lower()}"
        )
    digest = hashlib.sha256(canonical.encode("utf-8")).digest()
    offset = int.from_bytes(digest[:8], "big") % 1_000_000_000
    return models.DIRECT_ALBUM_ID_BASE + offset


# --- MusicBrainz resolution -------------------------------------------------


def _mb_json(url, params, label):
    """GET JSON via metadata's throttled/retried helper, or None."""
    r = metadata._musicbrainz_get(url, params, label=label)
    if r is None:
        return None
    try:
        data = r.json()
    except Exception:
        logger.debug("MusicBrainz %s returned non-JSON", label)
        return None
    return data if isinstance(data, dict) else None


def _fetch_release(release_id):
    release_id = _valid_mbid(release_id)
    if not release_id:
        return None
    url = f"https://musicbrainz.org/ws/2/release/{release_id}"
    params = {
        "fmt": "json",
        "inc": "recordings+artist-credits+release-groups",
    }
    return _mb_json(url, params, "direct release lookup")


def _artist_credit_name(credits):
    parts = []
    for credit in credits or []:
        if not isinstance(credit, dict):
            continue
        name = (
            credit.get("name")
            or (credit.get("artist") or {}).get("name")
            or ""
        )
        parts.append(str(name))
        parts.append(str(credit.get("joinphrase") or ""))
    return "".join(parts).strip()


def _artist_credit_mbid(credits):
    for credit in credits or []:
        if not isinstance(credit, dict):
            continue
        artist = credit.get("artist")
        if isinstance(artist, dict) and artist.get("id"):
            return str(artist["id"])
    return ""


def _release_score(release, expected_track_count=None):
    """Rank release-group candidates: Official/dated/CD-or-digital first.

    ``media`` entries (from ``inc=media``) carry ``format`` and
    ``track-count``; a release whose total track count matches the
    caller-supplied tracklist is strongly preferred.
    """
    if not isinstance(release, dict):
        return -100
    score = 0
    status = str(release.get("status") or "").lower()
    if status == "official":
        score += 100
    elif status in ("bootleg", "pseudo-release", "promo", "promotion"):
        score -= 50
    if release.get("date"):
        score += 10
    media = [
        m for m in (release.get("media") or []) if isinstance(m, dict)
    ]
    formats = {
        str(m.get("format") or "").lower() for m in media if m.get("format")
    }
    # Older embedded release-group data used a flat "media-format" key.
    if not formats and release.get("media-format"):
        formats = {str(release.get("media-format")).lower()}
    if formats & {"digital media", "cd"}:
        score += 20
    if expected_track_count is not None and media:
        try:
            expected = int(expected_track_count)
        except (TypeError, ValueError):
            expected = None
        if expected is not None:
            total = 0
            for medium in media:
                try:
                    total += int(medium.get("track-count") or 0)
                except (TypeError, ValueError):
                    continue
            if total == expected:
                score += 200
    return score


def _pick_release(releases, expected_track_count=None):
    candidates = [r for r in releases or [] if isinstance(r, dict) and r.get("id")]
    if not candidates:
        return None
    best = None
    best_score = None
    for release in candidates:
        score = _release_score(release, expected_track_count)
        # Strictly greater keeps the earliest release on a tie.
        if best_score is None or score > best_score:
            best = release
            best_score = score
    return best


def _int_or_zero(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _track_has_file(raw):
    """Strict caller-supplied ownership: only a literal ``True`` counts."""
    return isinstance(raw, dict) and (
        raw.get("has_file") is True or raw.get("hasFile") is True
    )


def _normalize_track_title(text):
    return " ".join(str(text or "").lower().split())


_INVALID = object()


def _caller_number(raw, keys):
    """The caller's disc/track number from any known key, or None.

    A present but malformed value (bool, float, ``"1a"``, ``"1.0"``, a
    negative int) yields ``_INVALID`` rather than None, so it can never be
    mistaken for "no number given" (a wildcard) by ``_caller_matches_built``.
    Missing/None/empty keys fall through to the next alias key; if no key
    is present at all, returns None.
    """
    for key in keys:
        if key not in raw:
            continue
        val = raw.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, bool):
            return _INVALID
        if isinstance(val, int):
            return val if val >= 0 else _INVALID
        if isinstance(val, str):
            stripped = val.strip()
            if stripped.isdigit():
                try:
                    return int(stripped)
                except ValueError:
                    return _INVALID
            return _INVALID
        return _INVALID
    return None


_TRACK_NUMBER_KEYS = ("track_number", "trackNumber", "number")
_DISC_NUMBER_KEYS = (
    "disc_number", "discNumber", "medium_number", "mediumNumber",
)


def _caller_matches_built(raw, built):
    """True when a caller track entry unambiguously describes ``built``."""
    if not isinstance(raw, dict):
        return False
    title = raw.get("title") or raw.get("name") or ""
    if _normalize_track_title(title) != _normalize_track_title(built.get("title")):
        return False
    disc = _caller_number(raw, _DISC_NUMBER_KEYS)
    if disc is _INVALID:
        return False
    if disc is not None and disc != _int_or_zero(built.get("mediumNumber")):
        return False
    number = _caller_number(raw, _TRACK_NUMBER_KEYS)
    if number is _INVALID:
        return False
    if number is not None and number != _int_or_zero(built.get("trackNumber")):
        return False
    return True


def _match_caller_has_file(built_track, caller_tracks, all_built_tracks=None):
    """Preserve caller ``hasFile`` only on an unambiguous match.

    The caller entry must be the only one matching the built track, and
    (when the release tracklist is known) the built track must be the only
    release track that entry describes. A title-only caller entry therefore
    needs exactly one release track with that title. Anything ambiguous
    defaults to False, so a wrong track is never skipped.
    """
    if not caller_tracks:
        return False
    candidates = [
        raw for raw in caller_tracks
        if _caller_matches_built(raw, built_track)
    ]
    if len(candidates) != 1:
        return False
    candidate = candidates[0]
    if all_built_tracks is not None:
        matching = [
            built for built in all_built_tracks
            if _caller_matches_built(candidate, built)
        ]
        if len(matching) != 1:
            return False
    elif (
        _caller_number(candidate, _DISC_NUMBER_KEYS) is None
        and _caller_number(candidate, _TRACK_NUMBER_KEYS) is None
    ):
        # Without the release tracklist a title-only entry cannot be
        # shown to be unambiguous.
        return False
    return _track_has_file(candidate)


def _build_tracks(release, album_artist_name, caller_tracks=None):
    tracks = []
    seq = 0
    for m_idx, medium in enumerate(release.get("media") or [], start=1):
        if not isinstance(medium, dict):
            continue
        medium_number = _int_or_zero(medium.get("position")) or m_idx
        for idx, track in enumerate(medium.get("tracks") or [], start=1):
            if not isinstance(track, dict):
                continue
            recording = track.get("recording")
            if not isinstance(recording, dict):
                recording = {}
            seq += 1
            built = {
                "trackNumber": str(
                    track.get("number") or track.get("position") or idx
                ),
                "absoluteTrackNumber": seq,
                "mediumNumber": int(medium_number),
                "title": track.get("title") or recording.get("title") or "",
                "duration": _int_or_zero(
                    track.get("length") or recording.get("length") or 0
                ),
                "foreignTrackId": track.get("id") or "",
                "foreignRecordingId": recording.get("id") or "",
                "hasFile": False,
            }
            credits = (
                track.get("artist-credit") or recording.get("artist-credit")
            )
            credit_name = _artist_credit_name(credits)
            if credit_name and credit_name.lower() != (
                album_artist_name or ""
            ).lower():
                built["trackArtist"] = credit_name
                built["artist"] = credit_name
            tracks.append(built)
    if caller_tracks:
        for built in tracks:
            built["hasFile"] = _match_caller_has_file(
                built, caller_tracks, tracks,
            )
    return tracks


def _album_from_release(release, *, album_id, release_group_mbid="",
                        release_group=None, artist="", title="",
                        caller_tracks=None):
    credits = release.get("artist-credit") or []
    resolved_artist = _artist_credit_name(credits) or (artist or "").strip()
    resolved_artist_mbid = _artist_credit_mbid(credits)
    release_group = release_group if isinstance(release_group, dict) else {}
    embedded_group = release.get("release-group")
    if isinstance(embedded_group, dict) and embedded_group:
        release_group = embedded_group
    # Only a genuine release MBID may be used here: never fall back to
    # the release-group MBID (that would wrongly populate
    # ``foreignReleaseId`` and the CAA ``/release/<id>/front`` URL).
    raw_release_id = release.get("id")
    resolved_release_id = _valid_mbid(raw_release_id) or (
        str(raw_release_id).strip()
        if isinstance(raw_release_id, str) and raw_release_id.strip()
        else ""
    )
    built_tracks = _build_tracks(
        release, resolved_artist, caller_tracks=caller_tracks,
    )
    foreign_album_id = (
        release_group.get("id") or _valid_mbid(release_group_mbid) or ""
    )
    release_date = (
        release.get("date")
        or release_group.get("first-release-date")
        or ""
    )
    images = []
    if resolved_release_id:
        images = [{
            "coverType": "cover",
            "remoteUrl": (
                "https://coverartarchive.org/release/"
                f"{resolved_release_id}/front"
            ),
        }]
    return {
        "id": album_id,
        "_direct": True,
        "foreignAlbumId": foreign_album_id,
        "title": release.get("title") or title or "",
        "releaseDate": release_date or "",
        "artist": {
            "id": 0,
            "artistName": resolved_artist,
            "foreignArtistId": resolved_artist_mbid,
        },
        "releases": [{
            "id": 1,
            "monitored": True,
            "foreignReleaseId": resolved_release_id,
            "country": release.get("country") or "",
            "trackCount": len(built_tracks),
        }],
        "tracks": built_tracks,
        "statistics": {
            "trackCount": len(built_tracks),
            "trackFileCount": sum(
                1 for t in built_tracks if t.get("hasFile")
            ),
        },
        "images": images,
    }


def _synthesize_album(*, album_id, release_mbid="", release_group_mbid="",
                      artist, title, tracks):
    """Build a Lidarr-shaped album from caller-provided tracks."""
    built = []
    for idx, raw in enumerate(tracks or [], start=1):
        seq = len(built) + 1
        if isinstance(raw, str):
            track_title = raw.strip()
            if not track_title:
                continue
            built.append({
                "trackNumber": str(seq),
                "absoluteTrackNumber": seq,
                "mediumNumber": 1,
                "title": track_title,
                "duration": 0,
                "foreignTrackId": "",
                "foreignRecordingId": "",
                "hasFile": False,
            })
            continue
        if not isinstance(raw, dict):
            continue
        track_title = str(
            raw.get("title") or raw.get("name") or ""
        ).strip()
        if not track_title:
            continue
        duration = raw.get(
            "duration_ms", raw.get("duration", raw.get("length", 0)),
        )
        # Accept camelCase and snake_case caller keys, preserving exact
        # track numbers and multi-disc medium numbers.
        track_number = None
        for key in ("trackNumber", "number", "track_number"):
            if raw.get(key) is not None and raw.get(key) != "":
                track_number = raw.get(key)
                break
        medium_number = None
        for key in (
            "mediumNumber", "discNumber", "disc_number", "medium_number",
        ):
            if raw.get(key) is not None and raw.get(key) != "":
                medium_number = raw.get(key)
                break
        absolute_number = None
        for key in ("absoluteTrackNumber", "absolute_track_number"):
            if raw.get(key) is not None and raw.get(key) != "":
                absolute_number = raw.get(key)
                break
        entry = {
            "trackNumber": str(
                track_number if track_number is not None else seq
            ),
            "absoluteTrackNumber": _int_or_zero(
                absolute_number
            ) or seq,
            "mediumNumber": _int_or_zero(medium_number) or 1,
            "title": track_title,
            "duration": _int_or_zero(duration),
            "foreignTrackId": str(raw.get("foreignTrackId") or ""),
            "foreignRecordingId": str(raw.get("foreignRecordingId") or ""),
            "hasFile": _track_has_file(raw),
        }
        track_artist = str(
            raw.get("trackArtist") or raw.get("artist") or ""
        ).strip()
        if track_artist and track_artist.lower() != (artist or "").lower():
            entry["trackArtist"] = track_artist
            entry["artist"] = track_artist
        built.append(entry)
    return {
        "id": album_id,
        "_direct": True,
        "foreignAlbumId": _valid_mbid(release_group_mbid),
        "title": title or "",
        "releaseDate": "",
        "artist": {
            "id": 0,
            "artistName": artist or "",
            "foreignArtistId": "",
        },
        "releases": [{
            "id": 1,
            "monitored": True,
            "foreignReleaseId": _valid_mbid(release_mbid),
            "trackCount": len(built),
        }],
        "tracks": built,
        "statistics": {
            "trackCount": len(built),
            "trackFileCount": sum(1 for t in built if t.get("hasFile")),
        },
        "images": [],
    }


def resolve_album_from_musicbrainz(*, release_mbid=None,
                                   release_group_mbid=None, artist="",
                                   title="", tracks=None):
    """Resolve an album to a Lidarr-shaped dict for direct mode, or None.

    Order: release MBID, then release-group MBID (best release), then an
    artist+title MusicBrainz search. When MusicBrainz yields nothing
    usable and the caller supplied artist+title+tracks, the album is
    synthesized from the caller's track list instead.
    """
    artist = (artist or "").strip() if isinstance(artist, str) else ""
    title = (title or "").strip() if isinstance(title, str) else ""
    release_mbid = _valid_mbid(release_mbid)
    release_group_mbid = _valid_mbid(release_group_mbid)
    album_id = _direct_album_id(
        release_mbid=release_mbid,
        release_group_mbid=release_group_mbid,
        artist=artist,
        title=title,
    )

    release = None
    release_group = {}
    if release_mbid:
        release = _fetch_release(release_mbid)
    elif release_group_mbid:
        expected_track_count = len(tracks) if tracks else None
        # Query the release endpoint with inc=media so each release
        # carries its media formats and track counts for ranking, and
        # consider up to 100 releases.
        chosen = None
        list_data = _mb_json(
            "https://musicbrainz.org/ws/2/release",
            {
                "release-group": release_group_mbid,
                "inc": "media",
                "limit": 100,
                "fmt": "json",
            },
            "direct release-group lookup",
        )
        if list_data:
            chosen = _pick_release(
                list_data.get("releases"),
                expected_track_count=expected_track_count,
            )
        if not chosen:
            # Fall back to the release-group endpoint (its embedded
            # releases may not carry media, but ranking still applies).
            url = (
                "https://musicbrainz.org/ws/2/release-group/"
                f"{release_group_mbid}"
            )
            params = {"fmt": "json", "inc": "releases+artist-credits"}
            group_data = _mb_json(
                url, params, "direct release-group lookup",
            )
            if group_data:
                release_group = group_data
                chosen = _pick_release(
                    group_data.get("releases"),
                    expected_track_count=expected_track_count,
                )
        if chosen and chosen.get("id"):
            fetched = _fetch_release(str(chosen["id"]))
            if fetched:
                release = fetched
            elif any(
                isinstance(m, dict) and m.get("tracks")
                for m in (chosen.get("media") or [])
            ):
                # The list response already carries full track data.
                release = chosen
    elif artist and title:
        try:
            found_id = metadata._musicbrainz_release_id(artist, title)
        except Exception:
            logger.debug("MusicBrainz release search failed", exc_info=True)
            found_id = None
        if found_id:
            release = _fetch_release(str(found_id))

    if release:
        album = _album_from_release(
            release,
            album_id=album_id,
            release_group_mbid=release_group_mbid,
            release_group=release_group,
            artist=artist,
            title=title,
            caller_tracks=tracks,
        )
        if album.get("tracks"):
            return album

    # Graceful fallback: caller-provided tracks, or an empty tracklist the
    # download engine will fill from iTunes (artist+title only).
    if artist and title and tracks:
        album = _synthesize_album(
            album_id=album_id,
            release_mbid=release_mbid,
            release_group_mbid=release_group_mbid,
            artist=artist,
            title=title,
            tracks=tracks,
        )
        if album.get("tracks"):
            return album
    if artist and title:
        return _synthesize_album(
            album_id=album_id,
            release_mbid=release_mbid,
            release_group_mbid=release_group_mbid,
            artist=artist,
            title=title,
            tracks=[],
        )
    return None


# --- Shared gate / filesystem helpers ---------------------------------------


def _gate():
    """Return (cfg, error_response); error_response is None when allowed."""
    cfg = load_config()
    if not cfg.get("direct_mode_enabled"):
        return cfg, (jsonify({"error": "Direct mode not enabled"}), 403)
    if not download_client.check_direct_apikey(cfg):
        return cfg, (jsonify({"error": "Invalid API key"}), 401)
    return cfg, None


def _download_bases(cfg=None):
    """Configured download bases (realpaths), de-duplicated, non-empty."""
    candidates = [DOWNLOAD_DIR, getattr(download_client, "DOWNLOAD_DIR", "")]
    if cfg is not None:
        candidates.append(cfg.get("download_path", ""))
    candidates.append(os.getenv("DOWNLOAD_PATH", ""))
    bases = []
    for candidate in candidates:
        if not candidate:
            continue
        try:
            real = os.path.realpath(str(candidate))
        except (OSError, ValueError):
            continue
        # "/" is never an acceptable download base.
        if real and real != os.sep and real not in bases:
            bases.append(real)
    return bases


def _strictly_under(path, bases):
    return any(
        path.startswith(base + os.sep) for base in bases if base != os.sep
    )


def _is_direct_job(job):
    """True only for direct-mode jobs (positive direct id or category)."""
    if not job:
        return False
    if job.get("category") == "direct":
        return True
    try:
        return int(job.get("album_id") or 0) >= models.DIRECT_ALBUM_ID_BASE
    except (TypeError, ValueError):
        return False


def _job_storage(job, cfg=None):
    """The job's storage dir if it is a real dir under a download base."""
    storage = (job or {}).get("storage") or ""
    if not storage:
        return ""
    try:
        real = os.path.realpath(storage)
    except (OSError, ValueError):
        return ""
    if not os.path.isdir(real):
        return ""
    if not _strictly_under(real, _download_bases(cfg)):
        return ""
    return real


def _audio_files(storage_real):
    files = []
    try:
        names = os.listdir(storage_real)
    except OSError:
        return files
    for name in sorted(names):
        if name.startswith("temp_"):
            continue
        if os.path.splitext(name)[1].lower() not in _AUDIO_EXTS:
            continue
        fpath = os.path.join(storage_real, name)
        if not os.path.isfile(fpath):
            continue
        try:
            size = os.path.getsize(fpath)
        except OSError:
            continue
        files.append({"name": name, "size": size})
    return files


@bp.errorhandler(Exception)
def _direct_errorhandler(exc):
    """Unexpected direct-API errors answer JSON, never Flask's HTML 500."""
    if isinstance(exc, HTTPException):
        return exc.get_response()
    logger.exception("Direct API error")
    return jsonify({"error": "Internal server error"}), 500


# --- Endpoints ----------------------------------------------------------------


@bp.route("/api/direct/ping", methods=["GET"])
def direct_ping():
    cfg, error = _gate()
    if error:
        return error
    return jsonify({
        "ok": True,
        "version": VERSION,
        "audio_format": cfg.get("audio_format", "mp3"),
        "audio_quality": str(cfg.get("audio_quality", "320")),
    })


@bp.route("/api/direct/albums", methods=["POST"])
def direct_create_album():
    cfg, error = _gate()
    if error:
        return error
    try:
        data = _json_object()
        artist = _str_field(data, "artist", nullable=True)
        title = _str_field(data, "title", nullable=True)
        release_mbid = _str_field(data, "release_mbid", nullable=True)
        release_group_mbid = _str_field(
            data, "release_group_mbid", nullable=True,
        )
    except InvalidRequestBody as exc:
        return jsonify({"error": str(exc)}), 400
    tracks = data.get("tracks")
    if tracks is not None and not isinstance(tracks, list):
        return jsonify({"error": "tracks must be a list"}), 400
    if tracks is not None and not all(
        isinstance(item, (str, dict)) for item in tracks
    ):
        return jsonify({"error": "tracks must be strings or objects"}), 400
    if artist is not None and len(artist) > 500:
        return jsonify({"error": "artist must be at most 500 characters"}), 400
    if title is not None and len(title) > 500:
        return jsonify({"error": "title must be at most 500 characters"}), 400
    if tracks is not None and len(tracks) > 500:
        return jsonify({"error": "tracks must contain at most 500 items"}), 400
    if tracks:
        for item in tracks:
            track_title = ""
            if isinstance(item, str):
                track_title = item
            elif isinstance(item, dict):
                raw_title = item.get("title") or item.get("name") or ""
                track_title = raw_title if isinstance(
                    raw_title, str,
                ) else str(raw_title)
            if len(track_title) > 500:
                return jsonify({
                    "error": "track titles must be at most 500 characters"
                }), 400

    album = resolve_album_from_musicbrainz(
        release_mbid=release_mbid or None,
        release_group_mbid=release_group_mbid or None,
        artist=artist,
        title=title,
        tracks=tracks,
    )
    if album is None:
        return jsonify({
            "error": (
                "Could not resolve album: provide a MusicBrainz id or "
                "artist and title"
            )
        }), 400

    # A MusicBrainz outage falls back to a synthesized album with no
    # releaseDate, which would drop "(<year>)" from the _direct folder
    # path and force a full re-download. Keep the cached date instead.
    if not album.get("releaseDate"):
        try:
            cached_before = models.get_cached_album(album["id"])
        except Exception:
            logger.debug("Direct album lookup failed", exc_info=True)
            cached_before = None
        cached_date = (
            cached_before.get("release_date") if cached_before else None
        )
        if isinstance(cached_date, str) and cached_date.strip():
            album["releaseDate"] = cached_date.strip()

    if album.get("tracks") and all(
        t.get("hasFile") for t in album["tracks"]
    ):
        return jsonify({"error": "All tracks already have files"}), 400

    # An active job is already working from the cached album row; a repeat
    # request must not overwrite it (raw_json) underneath that job.
    active_job_id = download_client.active_job_id_for_album(album["id"])
    if active_job_id:
        active_job = download_client.get_job(active_job_id) or {}
        return jsonify({
            "job_id": active_job_id,
            "album_id": album["id"],
            "name": active_job.get("name", ""),
            "status": active_job.get("status", "queued"),
            "track_count": len(album.get("tracks", [])),
        }), 202

    models.upsert_missing_album(album, run_id=0)
    cached = None
    try:
        cached = models.get_cached_album(album["id"])
    except Exception:
        logger.debug("Direct album lookup failed", exc_info=True)
    if cached:
        name = download_client._release_title(cached, cfg)
    else:
        name = download_client._release_title(
            {
                "artist_name": (
                    (album.get("artist") or {}).get("artistName", "")
                ),
                "title": album.get("title", ""),
                "release_date": album.get("releaseDate", ""),
            },
            cfg,
        )
    nzo_id = download_client.register_grab(album["id"], name, "direct")
    job = download_client.get_job(nzo_id) or {}
    return jsonify({
        "job_id": nzo_id,
        "album_id": album["id"],
        "name": name,
        "status": job.get("status", "queued"),
        "track_count": len(album.get("tracks", [])),
    }), 202


@bp.route("/api/direct/jobs/<job_id>", methods=["GET"])
def direct_get_job(job_id):
    cfg, error = _gate()
    if error:
        return error
    job = download_client.get_job(job_id)
    if not job or not _is_direct_job(job):
        return jsonify({"error": "Job not found"}), 404
    files = []
    if job.get("status") == "completed":
        storage_real = _job_storage(job, cfg)
        if storage_real:
            files = _audio_files(storage_real)
    return jsonify({
        "job_id": job.get("nzo_id", job_id),
        "album_id": job.get("album_id"),
        "name": job.get("name", ""),
        "status": job.get("status", ""),
        "progress": download_client.get_job_progress(job),
        "error": job.get("error", ""),
        "size": int(job.get("size") or 0),
        "files": files,
    })


@bp.route("/api/direct/jobs/<job_id>/files/<path:filename>", methods=["GET"])
def direct_get_job_file(job_id, filename):
    cfg, error = _gate()
    if error:
        return error
    job = download_client.get_job(job_id)
    if not job or not _is_direct_job(job) or job.get("status") != "completed":
        return jsonify({"error": "Job not found"}), 404
    storage_real = _job_storage(job, cfg)
    if not storage_real:
        return jsonify({"error": "Job not found"}), 404
    if (
        not filename
        or "\x00" in filename
        or os.path.basename(filename).startswith("temp_")
        or os.path.splitext(filename)[1].lower() not in _AUDIO_EXTS
    ):
        return jsonify({"error": "File not found"}), 404
    try:
        candidate = os.path.realpath(os.path.join(storage_real, filename))
    except (OSError, ValueError):
        return jsonify({"error": "File not found"}), 404
    if not _strictly_under(candidate, [storage_real]):
        return jsonify({"error": "File not found"}), 404
    try:
        is_file = os.path.isfile(candidate)
    except (OSError, ValueError):
        return jsonify({"error": "File not found"}), 404
    if not is_file:
        return jsonify({"error": "File not found"}), 404
    return send_file(candidate)


@bp.route("/api/direct/jobs/<job_id>", methods=["DELETE"])
def direct_delete_job(job_id):
    cfg, error = _gate()
    if error:
        return error
    job = download_client.get_job(job_id)
    if not job or not _is_direct_job(job):
        return jsonify({"error": "Job not found"}), 404
    raw = (request.args.get("delete_files") or "").strip().lower()
    delete_files = raw in ("1", "true")
    removed = download_client.remove_job(job_id, delete_files=delete_files)
    if not removed:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({"ok": True, "removed": True})
