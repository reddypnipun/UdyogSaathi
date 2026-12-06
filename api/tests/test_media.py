"""T2.1 voice-note media: api.whatsapp.download_media. OWNER: Tarang. Run: pytest -q api/tests/test_media.py

Offline only: Meta is an httpx.MockTransport that records every request, Groq is monkeypatched, local audio lives
in tmp_path. The token below is a placeholder, never a real credential. Env is scoped per test (monkeypatch).
"""
import gzip
import hashlib
import json
import logging
import traceback
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent import stt
from agent.evals.fixtures import FAKE_TRANSCRIPTS
from agent.store import InMemoryStore
from agent.tools.read_tools import TranscribeIn, transcribe_voice
from api import whatsapp
from shared.models import Channel, Party, PartyType, RawInput

TOKEN = "placeholder-token-not-real"
MEDIA_ID = "1234567890"
SECRET_QUERY = "hash=SIGNEDSECRET"
SIGNED = f"https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid={MEDIA_ID}&ext=1764900000&{SECRET_QUERY}"
SIGNED_2 = SIGNED.replace("SIGNEDSECRET", "FRESHSECRET")
AUDIO = b"OggS\x00fake-opus-voice-note-bytes"
MIME = "audio/ogg; codecs=opus"
SUPPLIER = "910000000001"  # fake demo number (seed: Sharma Steel)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def meta(url=SIGNED, mime=MIME, body=AUDIO, **extra) -> dict:
    return {"messaging_product": "whatsapp", "url": url, "mime_type": mime, "sha256": sha(body),
            "file_size": len(body), "id": MEDIA_ID} | extra


def ok_meta(**kw) -> httpx.Response:
    return httpx.Response(200, json=meta(**kw))


def ok_audio(body=AUDIO, ctype="audio/ogg") -> httpx.Response:
    return httpx.Response(200, content=body, headers={"content-type": ctype} if ctype else {})


class FakeMeta:
    """MockTransport handler. Answers graph.facebook.com and lookaside.fbsbx.com from queues (the last answer
    repeats); anything else is recorded and answered 500. "timeout" in a queue raises httpx.ReadTimeout."""

    def __init__(self, metas=None, media=None):
        self.metas = list(metas or [ok_meta()])
        self.media = list(media or [ok_audio()])
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        queue = {"graph.facebook.com": self.metas, "lookaside.fbsbx.com": self.media}.get(req.url.host)
        if queue is None:
            return httpx.Response(500)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if item == "timeout":
            raise httpx.ReadTimeout("timed out", request=req)
        if item == "invalid_url":
            raise httpx.InvalidURL(f"Invalid URL {req.url}")
        return item

    def client(self, **kw) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self), **kw)

    def hosts(self) -> list[str]:
        return [r.url.host for r in self.requests]

    def count(self, host) -> int:
        return self.hosts().count(host)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("WHATSAPP_TOKEN", TOKEN)
    monkeypatch.setenv("WHATSAPP_GRAPH_URL", "https://graph.facebook.com/v21.0")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "")
    monkeypatch.setenv("USE_FAKE_LLM", "1")
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")
    monkeypatch.setenv("STT_PROVIDER", "fake")
    monkeypatch.delenv("LOCAL_MEDIA_ENABLED", raising=False)
    voice = tmp_path / "voice"
    voice.mkdir()
    monkeypatch.setattr(whatsapp, "LOCAL_MEDIA_DIR", voice, raising=False)
    return voice


@pytest.fixture
def voice_dir(env):
    return env


def download(fake: FakeMeta, media_id=MEDIA_ID):
    with fake.client() as c:
        return whatsapp.download_media(media_id, client=c)


def fails(fake: FakeMeta, media_id=MEDIA_ID) -> Exception:
    with pytest.raises(whatsapp.MediaError) as e:
        download(fake, media_id)
    return e.value


# ================================================================ interface and happy path
def test_downloads_bytes_and_mime_for_pallavi():
    fake = FakeMeta()
    assert download(fake) == (AUDIO, MIME)  # same shape as agent/tests/test_transcribe_voice.fake_download
    graph, media = fake.requests
    assert str(graph.url) == f"https://graph.facebook.com/v21.0/{MEDIA_ID}"
    assert str(media.url) == SIGNED
    assert graph.headers["authorization"] == media.headers["authorization"] == f"Bearer {TOKEN}"


def test_every_request_has_a_15_second_timeout():
    fake = FakeMeta()
    download(fake)
    for r in fake.requests:
        assert r.extensions["timeout"] == {"connect": 15.0, "read": 15.0, "write": 15.0, "pool": 15.0}


def test_media_error_is_a_runtime_error():
    assert issubclass(whatsapp.MediaError, RuntimeError)


# ================================================================ configuration and media id
def test_missing_token_sends_nothing(monkeypatch):
    monkeypatch.setenv("WHATSAPP_TOKEN", "")
    fake = FakeMeta()
    fails(fake)
    assert fake.requests == []


@pytest.mark.parametrize("media_id", ["", "../x", "a/b", "x?y", "x#y", "a b", "a" * 129, "%2e%2e", None, 5])
def test_bad_media_id_sends_nothing(media_id):
    fake = FakeMeta()
    fails(fake, media_id)
    assert fake.requests == []


@pytest.mark.parametrize("graph", [
    "http://graph.facebook.com/v21.0",
    "https://graph.facebook.com.evil.example/v21.0",
    "https://evil.example/v21.0",
    "https://fake-graph.facebook.com/v21.0",
    "https://user:pw@graph.facebook.com/v21.0",
    "https://graph.facebook.com:8443/v21.0",
    "https://graph.facebook.com:abc/v21.0",
    "https://graph.facebook.com/v21.0?x=1",
    "https://graph.facebook.com/v21.0#frag",
    "https://graph.facebook.com/v21.0/../me",
    "https://graph.facebook.com/evil",
    "graph.facebook.com/v21.0",
    "not a url",
    "",
])
def test_untrusted_graph_endpoint_is_rejected_before_the_token_is_sent(monkeypatch, graph):
    monkeypatch.setenv("WHATSAPP_GRAPH_URL", graph)
    fake = FakeMeta()
    fails(fake)
    assert fake.requests == []


@pytest.mark.parametrize("graph", ["https://graph.facebook.com/v21.0", "https://graph.facebook.com/v27.0/",
                                   "https://GRAPH.facebook.com:443/v21.0"])
def test_trusted_graph_endpoint_forms(monkeypatch, graph):
    monkeypatch.setenv("WHATSAPP_GRAPH_URL", graph)
    assert download(FakeMeta()) == (AUDIO, MIME)


# ================================================================ media URL from Meta
@pytest.mark.parametrize("url", [
    "http://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1",
    "https://lookaside.fbsbx.com.evil.example/x",
    "https://evil.fbsbx.com/x",  # exact allowlist, no wildcard
    "https://evil.example/x",
    "https://u:p@lookaside.fbsbx.com/x",
    "https://lookaside.fbsbx.com@evil.example/x",
    "https://lookaside.fbsbx.com\\@evil.example/x",
    "https://lookaside.fbsbx.com:8443/x",
    "https://lookaside.fbsbx.com:abc/x",
    "https:///x",
    "https://lookaside.fbsbx.com/x y",
    "https://lookaside.fbsbx.com/x\r\nHost: evil",
    "//lookaside.fbsbx.com/x",
    "",
    5,
    None,
])
def test_untrusted_media_url_gets_no_request_and_no_token(url):
    fake = FakeMeta(metas=[ok_meta(url=url)])
    fails(fake)
    assert fake.hosts() == ["graph.facebook.com"]


def test_explicit_port_443_on_the_media_url_is_accepted():
    fake = FakeMeta(metas=[ok_meta(url=SIGNED.replace("fbsbx.com/", "fbsbx.com:443/"))])
    assert download(fake) == (AUDIO, MIME)


def test_redirects_are_never_followed_even_if_the_client_would():
    for metas, media in [
        ([httpx.Response(302, headers={"location": "https://evil.example/steal"})], None),
        (None, [httpx.Response(302, headers={"location": "https://evil.example/steal"})]),
        (None, [httpx.Response(307, headers={"location": "https://lookaside.fbsbx.com/other"})]),
    ]:
        fake = FakeMeta(metas=metas, media=media)
        with fake.client(follow_redirects=True) as c, pytest.raises(whatsapp.MediaError):
            whatsapp.download_media(MEDIA_ID, client=c)
        assert "evil.example" not in fake.hosts()
        assert fake.count("lookaside.fbsbx.com") <= 1


# ================================================================ metadata validation
@pytest.mark.parametrize("response", [
    httpx.Response(200, content=b"not json"),
    httpx.Response(200, json=["a", "list"]),
    httpx.Response(200, json="text"),
    httpx.Response(200, json={k: v for k, v in meta().items() if k != "url"}),
    httpx.Response(200, json={k: v for k, v in meta().items() if k != "mime_type"}),
    httpx.Response(200, json=meta(mime=None)),
    httpx.Response(200, json=meta(mime=5)),
    httpx.Response(200, json=meta(mime="")),
    httpx.Response(200, json=meta(mime="image/jpeg")),
    httpx.Response(200, json=meta(mime="application/octet-stream")),
    httpx.Response(200, json=meta(mime="audio/ogg\r\nX: y")),
    httpx.Response(200, json=meta(file_size="abc")),
    httpx.Response(200, json=meta(file_size=-1)),
    httpx.Response(200, json=meta(file_size=True)),
    httpx.Response(200, json=meta(file_size=1.5)),
    httpx.Response(200, json=meta(sha256="xyz")),
    httpx.Response(200, json=meta(sha256="g" * 64)),
    httpx.Response(200, json=meta(sha256=12345)),
    httpx.Response(200, json=meta(id="9999")),
    httpx.Response(200, json=meta(id=5)),
])
def test_malformed_metadata_is_rejected_before_download(response):
    fake = FakeMeta(metas=[response])
    fails(fake)
    assert fake.count("lookaside.fbsbx.com") == 0


@pytest.mark.parametrize("mime", ["audio/ogg; codecs=opus", "audio/ogg", "audio/mpeg", "audio/mp4", "audio/aac",
                                  "audio/amr", "AUDIO/OGG; codecs=opus"])
def test_supported_audio_types(mime):
    assert download(FakeMeta(metas=[ok_meta(mime=mime)], media=[ok_audio(ctype=None)])) == (AUDIO, mime)


def test_optional_fields_may_be_absent():
    body = {"url": SIGNED, "mime_type": MIME}
    assert download(FakeMeta(metas=[httpx.Response(200, json=body)])) == (AUDIO, MIME)


def test_file_size_as_a_digit_string_is_accepted():
    assert download(FakeMeta(metas=[ok_meta(file_size=str(len(AUDIO)))])) == (AUDIO, MIME)


def test_uppercase_sha256_is_accepted():
    assert download(FakeMeta(metas=[ok_meta(sha256=sha(AUDIO).upper())])) == (AUDIO, MIME)


def test_sha256_mismatch_fails():
    fails(FakeMeta(media=[ok_audio(body=AUDIO + b"tampered")], metas=[ok_meta(file_size=None)]))


def test_file_size_mismatch_fails():
    fails(FakeMeta(metas=[ok_meta(file_size=len(AUDIO) + 1)]))


@pytest.mark.parametrize("ctype", ["text/html", "image/jpeg", "audio/mpeg"])
def test_download_content_type_must_match_the_metadata(ctype):
    fails(FakeMeta(media=[ok_audio(ctype=ctype)]))


@pytest.mark.parametrize("ctype", ["audio/ogg", "audio/ogg; codecs=opus", "application/octet-stream", None])
def test_compatible_download_content_types(ctype):
    assert download(FakeMeta(media=[ok_audio(ctype=ctype)])) == (AUDIO, MIME)


# ================================================================ size limit (remote)
def test_declared_content_length_over_the_limit_fails_before_reading(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 16)
    fake = FakeMeta(metas=[ok_meta(file_size=None, sha256=None)],
                    media=[httpx.Response(200, content=b"x" * 10, headers={"content-length": "17"})])
    fails(fake)


def test_metadata_file_size_over_the_limit_fails_before_download(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 16)
    fake = FakeMeta(metas=[ok_meta(file_size=17, sha256=None)])
    fails(fake)
    assert fake.count("lookaside.fbsbx.com") == 0


def test_body_without_content_length_is_cut_off_at_the_limit(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 64)
    pulled = []

    def endless():
        for i in range(10_000):
            pulled.append(i)
            yield b"x" * 16

    fake = FakeMeta(metas=[ok_meta(file_size=None, sha256=None)], media=[httpx.Response(200, content=endless())])
    fails(fake)
    assert len(pulled) < 50  # stopped soon after 64 bytes, not after reading everything


def test_body_larger_than_its_content_length_is_still_bounded(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 16)
    fake = FakeMeta(metas=[ok_meta(file_size=None, sha256=None)],
                    media=[httpx.Response(200, content=b"x" * 40, headers={"content-length": "8"})])
    fails(fake)


def test_exactly_at_the_limit_is_accepted(monkeypatch):
    body = b"y" * 16
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 16)
    assert download(FakeMeta(metas=[ok_meta(body=body)], media=[ok_audio(body=body)])) == (body, MIME)


# ================================================================ retries (bounded)
def test_metadata_timeout_is_retried_once():
    fake = FakeMeta(metas=["timeout", ok_meta()])
    assert download(fake) == (AUDIO, MIME)
    assert fake.count("graph.facebook.com") == 2


def test_two_metadata_timeouts_fail():
    fake = FakeMeta(metas=["timeout"])
    fails(fake)
    assert fake.count("graph.facebook.com") == 2 and fake.count("lookaside.fbsbx.com") == 0


@pytest.mark.parametrize("status", [429, 500, 503])
def test_download_transient_status_is_retried_once(status):
    fake = FakeMeta(media=[httpx.Response(status), ok_audio()])
    assert download(fake) == (AUDIO, MIME)
    assert fake.count("lookaside.fbsbx.com") == 2


def test_download_timeout_is_retried_once_then_fails():
    fake = FakeMeta(media=["timeout"])
    fails(fake)
    assert fake.count("lookaside.fbsbx.com") == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_metadata_client_errors_are_not_retried(status):
    fake = FakeMeta(metas=[httpx.Response(status, json={"error": {"message": "nope"}})])
    fails(fake)
    assert fake.hosts() == ["graph.facebook.com"]


@pytest.mark.parametrize("status", [400, 401, 403])
def test_download_client_errors_are_not_retried(status):
    fake = FakeMeta(media=[httpx.Response(status)])
    fails(fake)
    assert fake.count("lookaside.fbsbx.com") == 1 and fake.count("graph.facebook.com") == 1


def test_download_404_fetches_a_fresh_url_once():
    """Meta: a failed download is a 404; get a new media URL and download again."""
    fake = FakeMeta(metas=[ok_meta(), ok_meta(url=SIGNED_2)], media=[httpx.Response(404), ok_audio()])
    assert download(fake) == (AUDIO, MIME)
    assert [str(r.url) for r in fake.requests if r.url.host == "lookaside.fbsbx.com"] == [SIGNED, SIGNED_2]
    assert fake.count("graph.facebook.com") == 2


def test_download_404_twice_fails_and_stays_bounded():
    fake = FakeMeta(media=[httpx.Response(404)])
    fails(fake)
    assert fake.count("graph.facebook.com") == 2 and fake.count("lookaside.fbsbx.com") == 2


def test_total_requests_are_bounded_in_the_worst_case():
    fake = FakeMeta(metas=["timeout", ok_meta()], media=[httpx.Response(503)])
    fails(fake)
    assert len(fake.requests) <= 8


# ================================================================ robustness review (numbers, JSON, empty, encoding, URLs)
@pytest.mark.parametrize("size", ["²", "١٢", "9" * 5000, "1_0", " 5", "5 ", "0x10", "-1", "1e3", ""])
def test_malformed_file_size_strings_are_a_media_error(size):
    fake = FakeMeta(metas=[ok_meta(file_size=size)])
    fails(fake)
    assert fake.count("lookaside.fbsbx.com") == 0


@pytest.mark.parametrize("length", ["²".encode("latin-1"), b"9" * 5000, b"1_0", b"-1", b"abc", b"0x10", b""])
def test_malformed_content_length_is_a_media_error(length):
    fails(FakeMeta(media=[httpx.Response(200, content=iter([AUDIO]),
                                         headers=[(b"content-length", length), (b"content-type", b"audio/ogg")])]))


@pytest.mark.parametrize("body", [
    b"[" * 100_000 + b"]" * 100_000,  # absurd nesting (RecursionError inside json)
    b'{"url": "x", "file_size": ' + b"9" * 5000 + b"}",  # integer too long for int()
    b"\xff\xfe\x00garbage",  # not UTF-8 / JSON
    b'{"url": ' * 50_000,
])
def test_malformed_metadata_json_is_a_media_error(body):
    fake = FakeMeta(metas=[httpx.Response(200, content=body)])
    fails(fake)
    assert fake.count("lookaside.fbsbx.com") == 0


def test_oversized_metadata_is_refused(monkeypatch):
    fails(FakeMeta(metas=[httpx.Response(200, json=meta(padding="p" * 70_000))]))


def _streamed(chunks, pulled, headers=None):
    def gen():
        for c in chunks:
            pulled.append(len(c))
            yield c
    return httpx.Response(200, content=gen(), headers=headers or {})


def test_streamed_metadata_without_content_length_is_cut_off_at_the_limit(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_METADATA_BYTES", 256)
    pulled = []
    fake = FakeMeta(metas=[_streamed([b'{"url": "' + b"p" * 64 for _ in range(10_000)], pulled)])
    e = fails(fake)
    assert "over the size limit" in str(e) and sum(pulled) < 256 + 2 * 73  # stopped soon after the limit
    assert fake.count("lookaside.fbsbx.com") == 0


def test_streamed_metadata_larger_than_its_content_length_is_still_bounded(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_METADATA_BYTES", 256)
    pulled = []
    fake = FakeMeta(metas=[_streamed([b"x" * 100] * 50, pulled, headers={"content-length": "10"})])
    fails(fake)
    assert sum(pulled) <= 300


@pytest.mark.parametrize("length", [b"300", b"abc", b"9" * 5000, b"-1"])
def test_metadata_content_length_is_checked_before_reading(monkeypatch, length):
    monkeypatch.setattr(whatsapp, "MAX_METADATA_BYTES", 256)
    pulled = []
    fails(FakeMeta(metas=[httpx.Response(200, content=iter([b"{}"]), headers=[(b"content-length", length)])]))
    fake = FakeMeta(metas=[_streamed([b"{}"], pulled, headers={"content-length": length.decode()})])
    fails(fake)
    assert pulled == []


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "zstd"])
def test_compressed_metadata_is_refused_before_reading(encoding):
    pulled = []
    fake = FakeMeta(metas=[_streamed([gzip.compress(json.dumps(meta()).encode())], pulled,
                                     headers={"content-encoding": encoding})])
    e = fails(fake)
    assert "compressed" in str(e) and pulled == [] and fake.count("lookaside.fbsbx.com") == 0


def test_metadata_error_and_redirect_bodies_are_never_read():
    for status in (302, 401, 404, 500):
        pulled = []
        response = _streamed([b"x" * 10], pulled)
        response.status_code = status
        if status == 302:
            response.headers["location"] = "https://evil.example/"
        fails(FakeMeta(metas=[response]))
        assert pulled == [], status


def test_download_error_bodies_are_never_read():
    pulled = []
    response = _streamed([b"x" * 10], pulled)
    response.status_code = 403
    fails(FakeMeta(media=[response]))
    assert pulled == []


def test_empty_remote_audio_is_refused():
    fails(FakeMeta(metas=[ok_meta(file_size=None, sha256=None)], media=[ok_audio(body=b"")]))


@pytest.mark.parametrize("size", [0, "0"])
def test_zero_file_size_is_refused_before_download(size):
    fake = FakeMeta(metas=[ok_meta(file_size=size, sha256=None)])
    e = fails(fake)
    assert "empty" in str(e) and fake.count("lookaside.fbsbx.com") == 0


def test_empty_local_audio_is_refused(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    write(voice_dir, "empty.ogg", b"")
    fake = FakeMeta()
    e = fails(fake, "local:empty.ogg")
    assert "empty" in str(e) and fake.requests == []


def test_requests_ask_for_uncompressed_bodies():
    fake = FakeMeta()
    download(fake)
    assert all(r.headers["accept-encoding"] == "identity" for r in fake.requests)


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "zstd", "gzip, identity"])
def test_compressed_audio_is_refused_not_decompressed(encoding):
    body = gzip.compress(b"\x00" * 100_000)  # would expand ~100x if decoded
    pulled = []

    def stream():
        pulled.append(1)
        yield body

    fake = FakeMeta(metas=[ok_meta(file_size=None, sha256=None)],
                    media=[httpx.Response(200, content=stream(), headers={"content-encoding": encoding,
                                                                          "content-type": "audio/ogg"})])
    e = fails(fake)
    assert "compressed" in str(e) and pulled == []  # refused before a single byte was read or decoded


@pytest.mark.parametrize("encoding", ["identity", "Identity", None])
def test_identity_encoding_is_accepted(encoding):
    headers = {"content-type": "audio/ogg"} | ({"content-encoding": encoding} if encoding else {})
    assert download(FakeMeta(media=[httpx.Response(200, content=AUDIO, headers=headers)])) == (AUDIO, MIME)


def test_size_limit_counts_the_bytes_that_arrive(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 32)
    fake = FakeMeta(metas=[ok_meta(file_size=None, sha256=None)], media=[ok_audio(body=b"r" * 33)])
    fails(fake)


@pytest.mark.parametrize("queue", ["metas", "media"])
def test_http_client_invalid_url_errors_are_sanitized(caplog, queue):
    caplog.set_level(logging.DEBUG)
    fake = FakeMeta(**{queue: ["invalid_url"]})
    e = fails(fake)
    assert "invalid URL" in str(e)
    assert e.__cause__ is None and e.__context__ is None
    _assert_clean(_full_error_text(e))
    _assert_clean(caplog.text)


@pytest.mark.parametrize("url", [
    "https://lookaside.fbsbx.com/%zz?hash=SIGNEDSECRET",
    "https://lookaside.fbsbx.com/é?hash=SIGNEDSECRET",
    "https://lookaside.fbsbx.com/a?b=[]&hash=SIGNEDSECRET",
    "https://lookaside.fbsbx.com:/x?hash=SIGNEDSECRET",
    "https://lookaside.fbsbx.com:0443/x?hash=SIGNEDSECRET",
    "https://lookaside.fbsbx.com:99999/x",
    "https://[lookaside.fbsbx.com/x",
    "https://lookaside.fbsbx.com]/x",
    "https://lookaside.fbsbx.com/" + "a" * 5000,
    "https://lookaside.fbsbx.com/\udcff",
    "https://xn--lookaside-.fbsbx.com/x",
])
def test_odd_media_urls_only_succeed_or_raise_media_error(caplog, url):
    caplog.set_level(logging.DEBUG)
    body = json.dumps(meta(url=url)).encode("ascii")  # escapes as Meta would send them (e.g. "\udcff")
    try:
        download(FakeMeta(metas=[httpx.Response(200, content=body)]))
    except whatsapp.MediaError as e:
        _assert_clean(_full_error_text(e))
    _assert_clean(caplog.text)


def test_httpcore_debug_trace_of_a_redirect_location_is_redacted(caplog):
    """httpcore logs response headers (not request headers) at DEBUG, as preformatted text."""
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpcore.http11").debug(
        f"receive_response_headers.complete return_value=(b'HTTP/1.1', 302, b'Found', "
        f"[(b'Location', b'{SIGNED}')])")
    assert "lookaside.fbsbx.com/<redacted>" in caplog.text
    _assert_clean(caplog.text)


def test_local_load_log_has_no_file_name(monkeypatch, voice_dir, caplog):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    write(voice_dir, "sharma_rate.ogg")
    caplog.set_level(logging.INFO)
    whatsapp.download_media("local:sharma_rate.ogg")
    assert "loaded local development voice note" in caplog.text and "sharma_rate" not in caplog.text


# ================================================================ no leaks (logs, exceptions)
LEAKS = (TOKEN, "SIGNEDSECRET", "FRESHSECRET", "ext=1764900000", "fake-opus-voice-note")


def _assert_clean(text: str):
    for s in LEAKS:
        assert s not in text, s


def _full_error_text(e: BaseException) -> str:
    return "".join(traceback.format_exception(e)) + repr(e) + str(e)


def test_success_logs_never_show_the_signed_url_or_token(caplog):
    caplog.set_level(logging.DEBUG)
    download(FakeMeta(metas=[ok_meta(), ok_meta(url=SIGNED_2)], media=[httpx.Response(404), ok_audio()]))
    assert caplog.records  # httpx did log the requests
    _assert_clean(caplog.text)
    assert "lookaside.fbsbx.com" in caplog.text  # the host is fine to show


@pytest.mark.parametrize("fake", [
    lambda: FakeMeta(media=["timeout"]),
    lambda: FakeMeta(media=[httpx.Response(403, text=f"denied {SIGNED} {TOKEN}")]),
    lambda: FakeMeta(metas=[httpx.Response(401, text=f"bad token {TOKEN}")]),
    lambda: FakeMeta(media=[ok_audio(body=AUDIO + b"!")]),
    lambda: FakeMeta(metas=[ok_meta(url=SIGNED.replace("https", "http"))]),
    lambda: FakeMeta(media=[httpx.Response(302, headers={"location": SIGNED_2})]),
])
def test_failures_never_show_the_signed_url_token_or_audio(caplog, fake):
    caplog.set_level(logging.DEBUG)
    e = fails(fake())
    _assert_clean(_full_error_text(e))
    _assert_clean(caplog.text)


def test_media_error_is_not_chained_to_httpx_errors():
    e = fails(FakeMeta(media=["timeout"]))
    assert e.__cause__ is None and e.__context__ is None


def test_other_hosts_httpx_logs_are_left_alone(caplog):
    caplog.set_level(logging.INFO)
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as c:
        c.get("https://api.example.com/v1/thing?page=2")
    assert "https://api.example.com/v1/thing?page=2" in caplog.text


# ================================================================ local media (development only)
def write(voice_dir, name, body=AUDIO):
    p = voice_dir / name
    p.write_bytes(body)
    return p


def test_local_media_is_disabled_by_default(voice_dir):
    write(voice_dir, "sharma_rate.ogg")
    fake = FakeMeta()
    e = fails(fake, "local:sharma_rate.ogg")
    assert "disabled" in str(e) and fake.requests == []


def test_local_media_disabled_with_zero(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "0")
    write(voice_dir, "sharma_rate.ogg")
    fake = FakeMeta()
    fails(fake, "local:sharma_rate.ogg")
    assert fake.requests == []


@pytest.mark.parametrize("value", ["true", "yes", "2", " 1"])
def test_only_exactly_1_enables_local_media(monkeypatch, voice_dir, value):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", value)
    write(voice_dir, "sharma_rate.ogg")
    fails(FakeMeta(), "local:sharma_rate.ogg")


@pytest.mark.parametrize("name,mime", [("sharma_rate.ogg", "audio/ogg"), ("a.opus", "audio/opus"),
                                       ("b-2.mp3", "audio/mpeg"), ("C_3.m4a", "audio/mp4"), ("d.wav", "audio/wav")])
def test_local_media_when_enabled(monkeypatch, voice_dir, name, mime):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    write(voice_dir, name)
    fake = FakeMeta()
    assert download(fake, f"local:{name}") == (AUDIO, mime)
    assert fake.requests == []  # never touches the network


def test_local_media_needs_no_whatsapp_token(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    monkeypatch.setenv("WHATSAPP_TOKEN", "")
    write(voice_dir, "sharma_rate.ogg")
    assert whatsapp.download_media("local:sharma_rate.ogg") == (AUDIO, "audio/ogg")


@pytest.mark.parametrize("name", ["../secret.ogg", "..\\secret.ogg", "/etc/passwd", "C:\\secret.ogg",
                                  "C:secret.ogg", "sub/a.ogg", "sub\\a.ogg", ".ogg", "a.txt", "a.ogg.txt",
                                  "a b.ogg", "a.OGG.exe", "", "a" * 65 + ".ogg", "a.ogg\x00", "a.ogg ", "~/a.ogg",
                                  "%2e%2e/a.ogg"])
def test_unsafe_local_names_fail_without_network_fallback(monkeypatch, voice_dir, name):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    (voice_dir.parent / "secret.ogg").write_bytes(b"outside the folder")
    fake = FakeMeta()
    fails(fake, f"local:{name}")
    assert fake.requests == []


def test_missing_local_file_fails_without_network_fallback(monkeypatch):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    fake = FakeMeta()
    fails(fake, "local:not_there.ogg")
    assert fake.requests == []


def test_local_directory_is_not_a_file(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    (voice_dir / "folder.ogg").mkdir()
    fails(FakeMeta(), "local:folder.ogg")


def test_local_symlink_out_of_the_folder_is_refused(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    outside = voice_dir.parent / "outside.ogg"
    outside.write_bytes(AUDIO)
    try:
        (voice_dir / "link.ogg").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks need extra rights on this machine")
    fake = FakeMeta()
    fails(fake, "local:link.ogg")
    assert fake.requests == []


def test_local_size_limit_is_enforced_while_reading(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 16)
    write(voice_dir, "big.ogg", b"z" * 17)
    write(voice_dir, "fits.ogg", b"z" * 16)
    fails(FakeMeta(), "local:big.ogg")
    assert whatsapp.download_media("local:fits.ogg") == (b"z" * 16, "audio/ogg")


def test_local_errors_do_not_show_the_folder_path(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    e = fails(FakeMeta(), "local:not_there.ogg")
    assert str(voice_dir) not in _full_error_text(e)


# ================================================================ webhook never accepts local media
def _audio_payload(media_id, mid):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"messages": [
        {"from": SUPPLIER, "id": mid, "timestamp": "1764900000", "type": "audio",
         "audio": {"id": media_id, "mime_type": MIME, "voice": True}}]}}]}]}


@pytest.mark.parametrize("media_id", ["local:sharma_rate.ogg", "LOCAL:x.ogg", "../x", "a/b", "x?y", "a" * 129])
def test_parse_message_rejects_non_meta_media_ids(media_id):
    m = _audio_payload(media_id, "wamid.X")["entry"][0]["changes"][0]["value"]["messages"][0]
    assert whatsapp._parse_message(m) is None


def test_parse_message_keeps_meta_media_ids():
    m = _audio_payload(MEDIA_ID, "wamid.X")["entry"][0]["changes"][0]["value"]["messages"][0]
    assert whatsapp._parse_message(m) == ("wamid.X", "inbound", (SUPPLIER, None, MEDIA_ID, "voice"))


def test_webhook_ignores_local_media_even_when_enabled(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    write(voice_dir, "sharma_rate.ogg")
    handled, downloads = [], []
    monkeypatch.setattr(whatsapp, "handle_inbound", lambda *a: handled.append(a))
    monkeypatch.setattr(whatsapp, "download_media", lambda *a, **k: downloads.append(a), raising=False)
    r = TestClient(api.main.app).post("/webhook/whatsapp", json=_audio_payload("local:sharma_rate.ogg", "wamid.LOCAL1"))
    assert r.status_code == 200 and handled == [] and downloads == []


# ================================================================ transcription pipeline (Pallavi's tool, unchanged)
class Ctx:
    def __init__(self, store):
        self.store = store


def _store(media_id):
    s = InMemoryStore(parties=[Party(id="s1", name="Sharma Steel", type=PartyType.supplier, phone=SUPPLIER)])
    s.raw["raw_1"] = RawInput(id="raw_1", party_id="s1", channel=Channel.voice, media_id=media_id,
                              received_at=datetime(2026, 12, 6, 10))
    return s


@pytest.fixture
def groq(monkeypatch):
    """Real-STT path with Groq replaced (no network, no key)."""
    calls = []
    monkeypatch.setenv("STT_PROVIDER", "groq")

    def fake_groq(audio, filename="voice.ogg", **kw):
        calls.append((audio, filename))
        if isinstance(calls_result := fake_groq.result, Exception):
            raise calls_result
        return fake_groq.result

    fake_groq.result = {"transcript": "MS angle 84 rupaye kilo, GST alag", "language": "hi"}
    monkeypatch.setattr(stt, "transcribe_groq", fake_groq)
    fake_groq.calls = calls
    return fake_groq


def test_local_voice_note_goes_through_real_transcription(monkeypatch, voice_dir, groq):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    write(voice_dir, "sharma_rate.ogg")
    s = _store("local:sharma_rate.ogg")
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert res.ok and res.data["transcript"] == "MS angle 84 rupaye kilo, GST alag"
    assert groq.calls == [(AUDIO, "voice.ogg")]
    assert s.get_raw_input("raw_1").text == "MS angle 84 rupaye kilo, GST alag"


def test_disabled_local_media_gives_no_transcript(voice_dir, groq):
    write(voice_dir, "sharma_rate.ogg")
    s = _store("local:sharma_rate.ogg")
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert not res.ok and "could not download" in res.error
    assert groq.calls == [] and s.get_raw_input("raw_1").text is None


def test_stt_failure_is_not_replaced_by_a_made_up_transcript(monkeypatch, voice_dir, groq):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    write(voice_dir, "sharma_rate.ogg")
    groq.result = RuntimeError("Groq STT failed: HTTP 500")
    s = _store("local:sharma_rate.ogg")
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert not res.ok and s.get_raw_input("raw_1").text is None


def test_fake_stt_on_local_audio_is_an_honest_empty_result(monkeypatch, voice_dir):
    monkeypatch.setenv("LOCAL_MEDIA_ENABLED", "1")
    write(voice_dir, "sharma_rate.ogg")
    s = _store("local:sharma_rate.ogg")
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert not res.ok and "no speech" in res.error and s.get_raw_input("raw_1").text is None


def test_meta_voice_note_through_the_tool(monkeypatch, groq):
    fake = FakeMeta()
    real = whatsapp.download_media
    monkeypatch.setattr(whatsapp, "download_media", lambda mid: real(mid, client=fake.client()))
    s = _store(MEDIA_ID)
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert res.ok and groq.calls == [(AUDIO, "voice.ogg")]


# ================================================================ canned fake transcripts unchanged
def test_canned_fake_transcript_still_works_without_local_media(monkeypatch):
    s = api.deps._seeded_store()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    called = []
    monkeypatch.setattr(whatsapp, "download_media", lambda *a, **k: called.append(a), raising=False)
    r = TestClient(api.main.app).post("/simulate/message",
                                      json={"from_phone": SUPPLIER, "media_id": "demo_voice_sharma"})
    assert r.status_code == 200
    raw = s.raw[r.json()["raw_input_id"]]
    assert raw.text == FAKE_TRANSCRIPTS["demo_voice_sharma"] and raw.media_id == "demo_voice_sharma"
    assert called == []
