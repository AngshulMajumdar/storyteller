"""Runs the whole pipeline with storage simulated by moto and the three AI services faked.

    pip install -r tests/requirements.txt
    pytest tests
"""
import html, io, json, os, re, sys
from collections import Counter
from pathlib import Path
from xml.dom import minidom

import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[1]
os.environ.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_REGION="ap-southeast-2", AWS_DEFAULT_REGION="ap-southeast-2",
                  BUCKET="storyteller-test", ACCESS_CODE="secret", AWS_LAMBDA_FUNCTION_NAME="storyteller", DAILY_LIMIT="3", EXTRA_LANGUAGES="none")
sys.path.insert(0, str(ROOT / "app"))
aws = mock_aws()
aws.start()
import app  # noqa: E402

STORY = (ROOT / "examples/the-clockmakers-daughter.md").read_text(encoding="utf-8").split("## The story that came out")[1]
OUTLINE = (ROOT / "examples/outline-the-last-passenger.txt").read_text(encoding="utf-8")
BIBLE = {"outline_language": "en", "scenes": [1], "characters": [
    {"name": "Eleanor", "age": 26, "gender": "female"}, {"name": "Thomas", "age": 30, "gender": "male"}]}
FAULT, MENDED = "stopping it felt like keeping him", "leaving it stopped felt like keeping him"

LABEL = b"ID3\x04\x00\x00\x00\x00\x00\x02xx"            # what Polly puts before every clip


def aws_error(code):
    return ClientError({"Error": {"Code": code, "Message": "simulated"}}, "Call")


class Bedrock:
    def __init__(self):
        self.calls, self.fail_on, self.story, self.bible = [], None, "The Clockmaker's Daughter\n\n" + STORY, BIBLE

    def invoke_model(self, modelId, body):
        body = json.loads(body)
        prompt = body["messages"][0]["content"]
        step = ("plan" if "planning a" in prompt else "write" if "complete story" in prompt
                else "audit" if "continuity editor. This" in prompt else "repair")
        self.calls.append((step, body))
        if self.fail_on == step:
            raise aws_error("AccessDeniedException")
        if step == "plan":
            text = "```json\n" + json.dumps(self.bible) + "\n```"
        elif step == "write":
            text = "<reasoning>private notes</reasoning>" + self.story
        elif step == "audit":
            text = json.dumps({"ledger": {}, "issues": [{"para": 1, "quote": FAULT, "problem": "The sea stopped it.", "fix": MENDED},
                                                         {"para": 2, "quote": "words that are not there", "problem": "invented", "fix": ""}]})
        else:
            hit = re.search(r"\[(\d+)\] (.*%s.*)" % FAULT, prompt)
            text = json.dumps({"edits": [{"para": int(hit[1]), "text": hit[2].replace(FAULT, MENDED), "why": "The sea stopped it."}] if hit else []})
        answer = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 10}}
        return {"body": io.BytesIO(json.dumps(answer).encode())}

    def converse(self, modelId, messages, inferenceConfig):
        lines = json.loads(re.search(r"<lines>\n(.*)\n</lines>", messages[0]["content"][0]["text"], re.S)[1])
        text = json.dumps({"moods": {"1": "sad", "2": "no such mood"}, "speakers": {str(l["id"]): "Thomas" for l in lines}})
        return {"output": {"message": {"content": [{"text": text}]}}, "usage": {"inputTokens": 10, "outputTokens": 10}}


class Polly:
    def __init__(self):
        self.spoken, self.plain_only = [], False

    def describe_voices(self, **_):
        rows = [("Kajal", "en-IN", "Female", ["hi-IN"]), ("Arjun", "en-IN", "Male", ["hi-IN"]), ("Lea", "fr-FR", "Female", []),
                ("Remi", "fr-FR", "Male", []), ("Vicki", "de-DE", "Female", []), ("Ewa", "pl-PL", "Female", [])]
        return {"Voices": [dict(Id=i, LanguageCode=c, Gender=g, AdditionalLanguageCodes=a) for i, c, g, a in rows]}

    def synthesize_speech(self, **k):
        minidom.parseString(k["Text"])                       # must be well-formed markup
        if self.plain_only and "prosody" in k["Text"]:
            raise aws_error("InvalidSsmlException")
        self.spoken.append((k["VoiceId"], k["LanguageCode"], html.unescape(re.sub("<[^>]+>", "", k["Text"]))))
        return {"AudioStream": io.BytesIO(LABEL + b"sound")}


@pytest.fixture
def world(monkeypatch):
    s3 = app.s3
    try:
        s3.create_bucket(Bucket="storyteller-test", CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"})
    except ClientError:
        pass
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket="storyteller-test"):
        for o in page.get("Contents", []):
            s3.delete_object(Bucket="storyteller-test", Key=o["Key"])
    app._voices.update(at=0, all=None)
    w = type("World", (), {})()
    w.bedrock, w.polly, w.queue = Bedrock(), Polly(), []
    monkeypatch.setattr(app, "bedrock", w.bedrock)
    monkeypatch.setattr(app, "polly", w.polly)
    monkeypatch.setattr(app, "launch", lambda job, step: w.queue.append({"job": job, "step": step}))

    def post(action, code="secret", **data):
        r = app.handler({"requestContext": {"http": {"method": "POST"}}, "body": json.dumps({"action": action, "code": code, **data})}, None)
        return r["statusCode"], json.loads(r["body"])

    def start(**data):
        status, job = post("start", **{"outline": OUTLINE, "language": "en", "narrator": "Kajal", **data})
        assert status == 200, job
        finish()
        return post("get", id=job["id"])[1]

    def finish():
        while w.queue:
            app.handler(w.queue.pop(0), None)

    w.post, w.start, w.finish = post, start, finish
    return w


def test_full_run(world):
    job = world.start()
    assert job["status"] == "done", job["error"]
    assert job["title"] == "The Clockmaker's Daughter"
    assert app.LOW <= job["words"] <= app.HIGH
    text = " ".join(job["paras"])
    assert MENDED in text and FAULT not in text and "private notes" not in text
    assert [i["problem"] for i in job["issues"]] == ["The sea stopped it."]          # the invented note was dropped
    assert job["cast"] == {"Narrator": "Kajal", "Thomas": "Arjun"}
    assert "X-Amz-Signature" in job["audio"]


@pytest.mark.parametrize("mode", ["cast", "single"])
def test_every_word_is_narrated_once(world, mode):
    job = world.start(mode=mode)
    words = lambda t: Counter(re.findall(r"\w+", t))
    assert words(job["title"] + " " + " ".join(job["paras"])) == words(" ".join(s[2] for s in world.polly.spoken))


def test_failed_step_resumes_without_paying_again(world):
    world.bedrock.fail_on = "audit"
    job = world.start()
    assert (job["status"], job["step"]) == ("failed", "check")
    world.bedrock.fail_on, before = None, len(world.bedrock.calls)
    world.post("retry", id=job["id"])
    world.finish()
    assert world.post("get", id=job["id"])[1]["status"] == "done"
    assert [c[0] for c in world.bedrock.calls[before:]] == ["audit", "repair"]


def test_rerecording_keeps_the_story(world):
    job = world.start()
    calls = len(world.bedrock.calls)
    world.polly.plain_only = True                              # Polly refuses the mood markup: plain speech is used
    world.post("revoice", id=job["id"], narrator="Arjun", mode="single")
    world.finish()
    again = world.post("get", id=job["id"])[1]
    assert again["status"] == "done" and again["paras"] == job["paras"] and len(world.bedrock.calls) == calls


def test_only_confirmed_languages_with_a_voice_are_offered(world):
    offered = [l["code"] for l in world.post("options")[1]["languages"]]
    assert offered == ["en", "fr", "de"]                       # Polish has a voice but is not confirmed for the writer
    assert world.post("start", outline=OUTLINE, language="hi", narrator="Kajal")[0] == 400
    assert world.post("start", outline=OUTLINE, language="fr", narrator="Kajal")[0] == 400
    assert world.post("start", outline="শব্দ " * 180, language="en", narrator="Kajal")[0] == 400
    world.bedrock.bible = {**BIBLE, "outline_language": "nl"}
    assert "not in a supported language" in world.start()["error"]


def test_story_language_reaches_writer_and_voice(world):
    assert world.start(language="fr", narrator="Lea")["status"] == "done"
    assert all("French" in body["messages"][0]["content"] for _, body in world.bedrock.calls)
    assert {s[1] for s in world.polly.spoken} == {"fr-FR"}


@pytest.mark.parametrize("line", ["„Ja“ sagte er. „Nein.“", "»Ja« sagte er. »Nein.«", "« Oui » dit-il. « Non. »", "“Yes” he said. “No.”"])
def test_quotation_styles(line):
    assert [s["speech"] for s in app.segments([line])] == [True, False, True]


def test_access_code_limits_and_bad_input(world):
    assert world.post("list", code="wrong")[0] == 401
    assert world.post("start", outline="too short", language="en", narrator="Kajal")[0] == 400
    assert world.post("get", id="../secret")[0] == 400
    for _ in range(3):
        world.start()
    assert "limit" in world.post("start", outline=OUTLINE, language="en", narrator="Kajal")[1]["error"]


def test_a_browser_cannot_start_a_background_step(world):
    r = app.handler({"requestContext": {"http": {"method": "POST"}}, "body": json.dumps({"job": "x", "step": "voice"})}, None)
    assert r["statusCode"] == 401


def test_joined_recording_has_no_labels_inside(world):
    job = app.load(world.start()["id"])
    audio = app.s3.get_object(Bucket="storyteller-test", Key=job["audio"])["Body"].read()
    assert audio == b"sound" * len(world.polly.spoken)
