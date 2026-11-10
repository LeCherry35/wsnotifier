"""The Data API client, against saved answers. No network anywhere in this file."""

from __future__ import annotations

import datetime as dt
import json
import urllib.error

from wsnotifier import youtube, youtube_api


def _item(video_id: str, broadcast: str = "none", *, privacy="public", **details) -> dict:
    item = {
        "id": video_id,
        "snippet": {
            "title": f"Test Cup {video_id}",
            "channelId": "UCDvI34N0RkAhMKRaDlr9g7w",
            "liveBroadcastContent": broadcast,
        },
        "status": {"privacyStatus": privacy},
    }
    if details:
        item["liveStreamingDetails"] = details
    return item


def _answer(*items: dict) -> str:
    return json.dumps({"kind": "youtube#videoListResponse", "items": list(items)})


def _utc(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 10, day, hour, minute, tzinfo=dt.timezone.utc)


def test_an_upcoming_broadcast_states_its_plan_and_nothing_else():
    found = youtube_api.parse_videos(
        _answer(_item("up", "upcoming", scheduledStartTime="2026-10-12T23:30:00Z"))
    )
    video = found["up"]
    assert video.state == youtube.UPCOMING
    assert video.scheduled_at == _utc(12, 23, 30)
    assert video.started_at is None and video.ended_at is None
    assert video.starts_at == _utc(12, 23, 30)
    assert video.title == "Test Cup up"
    assert video.channel_id == "UCDvI34N0RkAhMKRaDlr9g7w"


def test_a_live_broadcast_states_when_it_actually_began():
    found = youtube_api.parse_videos(
        _answer(
            _item(
                "on",
                "live",
                scheduledStartTime="2026-10-11T23:30:00Z",
                actualStartTime="2026-10-11T23:31:07Z",
            )
        )
    )
    video = found["on"]
    assert video.state == youtube.LIVE
    assert video.started_at == dt.datetime(2026, 10, 11, 23, 31, 7, tzinfo=dt.timezone.utc)
    # The fact, not the plan.
    assert video.starts_at == video.started_at


BEGAN = "2026-10-11T23:31:07Z"


def test_a_live_broadcast_states_its_audience_and_a_hidden_count_is_none():
    found = youtube_api.parse_videos(
        _answer(
            _item("seen", "live", actualStartTime=BEGAN, concurrentViewers="42"),
            _item("empty", "live", actualStartTime=BEGAN, concurrentViewers="0"),
            _item("hidden", "live", actualStartTime=BEGAN),
        )
    )
    assert found["seen"].viewers == 42
    assert found["empty"].viewers == 0
    assert found["hidden"].viewers is None


def test_an_ended_broadcast_keeps_the_time_it_began():
    """The whole reason for the API: the day a broadcast aired outlives it."""
    found = youtube_api.parse_videos(
        _answer(
            _item(
                "done",
                actualStartTime="2026-10-10T00:05:00Z",
                actualEndTime="2026-10-10T08:40:00Z",
            )
        )
    )
    video = found["done"]
    assert video.state == youtube.ENDED
    assert video.started_at == _utc(10, 0, 5)
    assert video.ended_at == _utc(10, 8, 40)


def test_a_broadcast_that_began_and_is_no_longer_live_is_over():
    """`actualEndTime` can lag the end; `live` is the API's word, and it is gone."""
    found = youtube_api.parse_videos(
        _answer(_item("lag", "none", actualStartTime="2026-10-10T00:05:00Z"))
    )
    assert found["lag"].state == youtube.ENDED


def test_an_ordinary_upload_is_not_a_broadcast():
    found = youtube_api.parse_videos(_answer(_item("clip")))
    assert found["clip"].state == youtube.NOT_LIVE
    assert found["clip"].starts_at is None


def test_a_video_taken_private_says_so():
    found = youtube_api.parse_videos(_answer(_item("hid", privacy="private")))
    assert found["hid"].public is False


def test_a_video_the_answer_leaves_out_is_absent_not_an_error():
    found = youtube_api.parse_videos(_answer(_item("kept")))
    assert found is not None and "gone" not in found


def test_an_error_body_is_not_an_answer():
    """A spent quota answers in JSON too, and it must not read as "no videos"."""
    body = json.dumps({"error": {"code": 403, "message": "quotaExceeded"}})
    assert youtube_api.parse_videos(body) is None
    assert youtube_api.parse_videos("<html>") is None
    assert youtube_api.parse_uploads(body) is None


def test_videos_asks_fifty_at_a_time_and_never_twice(monkeypatch):
    asked = []

    def get(resource, params, *, key, timeout):
        asked.append((resource, params["id"].split(","), key))
        return _answer(*(_item(i) for i in params["id"].split(",")))

    monkeypatch.setattr(youtube_api, "_get", get)
    ids = [f"v{n}" for n in range(60)]

    found = youtube_api.videos([*ids, "v0", ""], key="k")

    assert len(found) == 60
    assert [len(batch) for _, batch, _ in asked] == [50, 10]
    assert {resource for resource, _, _ in asked} == {"videos"}


def test_half_an_answer_is_no_answer(monkeypatch):
    """An id missing from the answer means gone, so a failed batch cannot be
    passed off as fifty deleted videos."""
    answers = iter([_answer(_item("v0")), None])
    monkeypatch.setattr(youtube_api, "_get", lambda *a, **k: next(answers))

    assert youtube_api.videos([f"v{n}" for n in range(60)], key="k") is None


def test_no_key_asks_nothing(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("asked without a key")

    monkeypatch.setattr(youtube_api, "_get", explode)
    assert youtube_api.videos(["a"], key="") is None
    assert youtube_api.uploads("UCDvI34N0RkAhMKRaDlr9g7w", key="") is None


def test_a_refused_request_is_none_and_does_not_raise(monkeypatch):
    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "quota", None, None)

    monkeypatch.setattr(youtube_api.urllib.request, "urlopen", refuse)
    assert youtube_api.videos(["a"], key="k") is None


def test_the_uploads_playlist_is_the_channel_id_with_another_prefix():
    assert youtube_api.uploads_playlist("UCDvI34N0RkAhMKRaDlr9g7w") == "UUDvI34N0RkAhMKRaDlr9g7w"
    assert youtube_api.uploads_playlist("@wakesurf") is None


def test_uploads_lists_a_channels_latest_videos(monkeypatch):
    asked = {}

    def get(resource, params, *, key, timeout):
        asked.update(params, resource=resource)
        return json.dumps(
            {
                "items": [
                    {
                        "snippet": {"title": "2026 CWSA World Championship DAY4"},
                        "contentDetails": {
                            "videoId": "Yr-Venqdg40",
                            "videoPublishedAt": "2026-10-06T20:03:19Z",
                        },
                    },
                    {"snippet": {"title": ""}, "contentDetails": {"videoId": "untitled"}},
                ]
            }
        )

    monkeypatch.setattr(youtube_api, "_get", get)

    (upload,) = youtube_api.uploads("UCDvI34N0RkAhMKRaDlr9g7w", key="k", limit=200)

    assert asked["resource"] == "playlistItems"
    assert asked["playlistId"] == "UUDvI34N0RkAhMKRaDlr9g7w"
    assert asked["maxResults"] == "50"
    assert upload.video_id == "Yr-Venqdg40"
    assert upload.published_at == dt.datetime(2026, 10, 6, 20, 3, 19, tzinfo=dt.timezone.utc)
