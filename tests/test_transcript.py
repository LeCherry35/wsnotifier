"""Offline tests for the subtitle reader.

Nothing here touches the network. The module has two seams, `_player` and
`_fetch_track`, stubbed exactly as `tests/test_iwwfea.py` stubs `_read` and
`_status`.

The shapes asserted are the ones a live run actually returned on 2026-09-08:
the ANDROID player response for `FD6_EYrpuno` (2025 CWSA Worlds Day 3, one
English ASR track) and the timedtext format-3 body behind it, and the response
for `wne7D18ZqBg`, which carries no caption track at all. Two of the three
stored broadcasts are the second shape, so it is the case that matters most.
"""

from __future__ import annotations

import urllib.error

import pytest

from wsnotifier import transcript

#: The real body's shape: `<p>` per cue, `<s>` per word, and the `<w>` position
#: markers the format puts between them.
BODY = """<?xml version="1.0" encoding="utf-8" ?><timedtext format="3">
<head><ws id="0"/><wp id="0"/></head>
<body>
<w t="0" id="1" wp="1" ws="1"/>
<p t="400" d="4800" w="1"><s ac="0">and</s><s t="160" ac="0"> a</s><s t="400"> switch</s></p>
<p t="7000" d="3000" w="1"><s>Women's</s><s t="200"> Surf</s><s t="400"> Final</s></p>
<p t="9000" d="10" w="1"></p>
</body></timedtext>"""


def _tracks(*tracks):
    return {"captions": {"playerCaptionsTracklistRenderer": {"captionTracks": list(tracks)}}}


def _track(language, url="https://example.test/timedtext"):
    return {"languageCode": language, "kind": "asr", "baseUrl": url}


@pytest.fixture
def serve(monkeypatch):
    """Answer both seams, and record the video id and track URL asked for."""

    def _serve(payload, body=BODY):
        asked: dict[str, object] = {}

        def _player(video_id, *, timeout):
            asked["video_id"] = video_id
            if isinstance(payload, Exception):
                raise payload
            return payload

        def _fetch_track(url, *, timeout):
            asked["url"] = url
            if isinstance(body, Exception):
                raise body
            return body

        monkeypatch.setattr(transcript, "_player", _player)
        monkeypatch.setattr(transcript, "_fetch_track", _fetch_track)
        return asked

    return _serve


def test_a_broadcast_with_captions_reads_back_as_cues(serve):
    asked = serve(_tracks(_track("en")))

    cues = transcript.fetch("FD6_EYrpuno")

    assert cues == [
        transcript.Cue(0.4, "and a switch"),
        transcript.Cue(7.0, "Women's Surf Final"),
    ]
    assert asked["video_id"] == "FD6_EYrpuno"


def test_a_stored_url_is_taken_apart_for_its_id(serve):
    """What a caller actually holds is `event_streams.url`, not a bare id."""
    asked = serve(_tracks(_track("en")))

    assert transcript.fetch("https://youtube.com/live/FD6_EYrpuno")
    assert asked["video_id"] == "FD6_EYrpuno"


def test_a_broadcast_with_no_caption_track_is_none(serve):
    """Two of three real streams. The ordinary answer, not a failure."""
    serve({"videoDetails": {"isLiveContent": True}})

    assert transcript.fetch("wne7D18ZqBg") is None


def test_english_wins_when_several_tracks_exist():
    payload = _tracks(_track("uk", "uk-url"), _track("en", "en-url"))

    assert transcript.caption_url(payload) == "en-url"


def test_a_single_foreign_track_is_still_used():
    """Division names survive translation; a lone non-English track beats none."""
    assert transcript.caption_url(_tracks(_track("uk", "uk-url"))) == "uk-url"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"captions": "not a dict"},
        _tracks(),
        _tracks({"languageCode": "en"}),
    ],
)
def test_a_player_response_of_the_wrong_shape_is_none(payload):
    """The endpoint is undocumented; every read of it is defensive."""
    assert transcript.caption_url(payload) is None


def test_a_player_that_will_not_answer_is_none(serve):
    serve(urllib.error.URLError("down"))

    assert transcript.fetch("FD6_EYrpuno") is None


def test_a_track_that_will_not_fetch_is_none(serve):
    serve(_tracks(_track("en")), body=TimeoutError("slow"))

    assert transcript.fetch("FD6_EYrpuno") is None


def test_an_empty_body_is_none_rather_than_a_silent_broadcast(serve):
    """What the *web* client's caption URL returns now.

    Zero cues would reach a reader as "nobody said anything for nine hours",
    which is a different claim from "we could not read it" and is not true.
    """
    serve(_tracks(_track("en")), body="")

    assert transcript.fetch("FD6_EYrpuno") is None


def test_a_body_that_is_not_xml_costs_nothing(serve):
    serve(_tracks(_track("en")), body="<html>consent interstitial</html>")

    assert transcript.fetch("FD6_EYrpuno") is None


def test_a_channel_alias_is_refused_without_a_request(serve):
    """`/@handle/live` is whatever that channel is showing now.

    Following one would transcribe some other competition, exactly as
    `youtube.probe` argues.
    """
    asked = serve(_tracks(_track("en")))

    assert transcript.fetch("https://www.youtube.com/@wakesurf/live") is None
    assert "video_id" not in asked


def test_a_stamp_reads_in_hours():
    assert transcript.stamp(0) == "0:00:00"
    assert transcript.stamp(31_541) == "8:45:41"


def test_the_handoff_is_one_stamped_line_per_cue():
    cues = [transcript.Cue(0.4, "and a switch"), transcript.Cue(11_208, "Women's Surf Final")]

    assert transcript.to_text(cues) == "0:00:00  and a switch\n3:06:48  Women's Surf Final"


# --- transcript-check ---------------------------------------------------------
# The operator's half of the module. `fetch` answers None to four different
# things on purpose; this command's whole job is to tell them apart, so the
# tests are about which line comes out rather than about the return value.


def _check(url="FD6_EYrpuno"):
    import argparse

    from wsnotifier import cli

    args = argparse.Namespace(url=url, timeout=1.0)
    return cli.cmd_transcript_check(None, args)


def test_a_readable_broadcast_reports_every_stage(serve, capsys):
    serve(_tracks(_track("en")))

    assert _check() == 0
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert "tracks       1: en/asr" in printed
    assert "cue(s)" in printed


def test_a_broadcast_with_no_track_says_so_rather_than_nothing(serve, capsys):
    """The ordinary case, and what a refused request looks like too."""
    serve({})

    assert _check() == 0
    captured = capsys.readouterr()
    assert "none offered" in captured.out + captured.err


def test_a_refused_player_is_the_diagnosis_and_not_a_shrug(serve):
    """`fetch` swallows this into None; here it is the answer."""
    serve(OSError("connection reset"))

    assert _check() == 1


def test_something_that_is_not_a_video_never_reaches_the_network(serve):
    asked = serve(_tracks(_track("en")))

    assert _check("https://www.youtube.com/@wakesurf/live") == 1
    assert "video_id" not in asked
