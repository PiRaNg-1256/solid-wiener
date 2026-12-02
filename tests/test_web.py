"""The browser app, driven over HTTP the way its page does."""

from __future__ import annotations

import http.client
import json
import threading
import time
from urllib.parse import quote

import pytest

from clipper import web

from .conftest import make_video, needs_ffmpeg


@pytest.fixture
def app(tmp_path, fake_transcribe):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: out\ncache_dir: cache\nmusic:\n  enabled: false\nrender:\n  preset: ultrafast\n",
                      encoding="utf-8")
    server = web.serve(config, port=0, open_browser=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def call(server, method, path, body=None, headers=None, raw=None):
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    sent = {"Host": f"127.0.0.1:{port}", **(headers or {})}
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        sent.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=sent)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response.status, payload, dict(response.getheaders())


def wait_idle(server, seconds=300):
    end = time.time() + seconds
    while time.time() < end:
        state = json.loads(call(server, "GET", "/api/state")[1])
        if state["pending"] == 0:
            return state
        time.sleep(0.3)
    raise AssertionError("the app is still working")


def test_page_form_and_safety(app):
    status, body, _ = call(app, "GET", "/")
    assert status == 200 and b"Make clips" in body
    columns = json.loads(call(app, "GET", "/api/columns")[1])
    assert [c["key"] for c in columns][:4] == ["link", "times", "count", "hooks"]
    assert "status" not in [c["key"] for c in columns] and any(c["key"] == "swears" for c in columns)
    bad = call(app, "POST", "/api/make", body={"cells": {"link": "x", "count": "99"}})
    assert bad[0] == 400 and "between 1 and 10" in json.loads(bad[1])["error"]  # the sheet's own checks
    # only this PC's pages may use it
    assert call(app, "GET", "/api/clips", headers={"Host": "evil.example"})[0] == 403  # DNS rebinding
    assert call(app, "POST", "/api/make", body={"cells": {}}, headers={"Origin": "http://evil.example"})[0] == 403
    assert call(app, "POST", "/api/make", raw=b"cells=x", headers={"Content-Type": "text/plain"})[0] == 403
    assert call(app, "GET", "/api/clip?id=" + quote("../../etc"))[0] == 404


@needs_ffmpeg
def test_add_a_video_check_captions_and_make_the_short(app, tmp_path):
    src = make_video(tmp_path / "talk.mp4", duration=50, burst_at=25.0)
    made = call(app, "POST", "/api/make", body={"cells": {"link": str(src), "times": "0:15-0:37", "hooks": "MY HOOK"}})
    assert made[0] == 202
    state = wait_idle(app)
    assert any(line.startswith("✓ Finished") for line in state["log"]), state["log"]
    clips = json.loads(call(app, "GET", "/api/clips")[1])
    assert len(clips) == 1 and not clips[0]["done"] and clips[0]["hook"] == "MY HOOK"
    cid = quote(clips[0]["id"])
    detail = json.loads(call(app, "GET", f"/api/clip?id={cid}")[1])
    assert "-->" in detail["captions"] and detail["end"] > detail["start"]

    broken = call(app, "POST", f"/api/save?id={cid}", body={"captions": "1\nnot a time\nhello", "hook": "X"})
    assert broken[0] == 400 and "first line must be like 00:00:01,200" in json.loads(broken[1])["error"]
    assert json.loads(call(app, "GET", f"/api/clip?id={cid}")[1])["captions"] == detail["captions"]  # file kept
    edited = detail["captions"].replace("cops", "kops", 1)
    assert call(app, "POST", f"/api/save?id={cid}", body={"captions": edited, "hook": "NEW HOOK"})[0] == 200

    vtt = call(app, "GET", f"/file?id={cid}&name=captions.vtt")[1].decode()
    assert vtt.startswith("WEBVTT") and "kops" in vtt
    status, body, headers = call(app, "GET", f"/file?id={cid}&name=source", headers={"Range": "bytes=0-99"})
    assert status == 206 and len(body) == 100 and headers["Content-Range"].startswith("bytes 0-99/")

    assert call(app, "POST", f"/api/render?id={cid}", body={})[0] == 202
    wait_idle(app)
    assert json.loads(call(app, "GET", "/api/clips")[1])[0]["done"]
    status, body, headers = call(app, "GET", f"/file?id={cid}&name=clip.mp4")
    assert status == 200 and headers["Content-Type"] == "video/mp4" and len(body) > 10_000
    assert "NEW HOOK" in json.loads(call(app, "GET", f"/api/clip?id={cid}")[1])["hook"]
