"""Storyteller: outline -> story (Kimi K3) -> check and repair (Kimi K3) -> narration (Polly Generative).

One Lambda does everything. A browser request is answered at once; the slow work
runs as four background steps (plan, write, check, voice), each its own invocation,
so no step can hit another's time limit and a failed step can be retried alone.
"""
import base64, concurrent.futures as cf, datetime as dt, hmac, json, os, re, time, traceback, uuid
from urllib.parse import quote
from xml.sax.saxutils import escape
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
BUCKET = os.environ["BUCKET"]
ACCESS_CODE = os.environ["ACCESS_CODE"]
WRITER = os.environ.get("WRITER_MODEL", "global.moonshotai.kimi-k3")
CHECKERS = os.environ.get("CHECKER_MODELS", "amazon.nova-pro-v1:0,apac.amazon.nova-pro-v1:0").split(",")
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "10"))
LOW, HIGH = 1400, 1600                       # accepted story length, in words
PRICE = {"writer": (3.0, 15.0), "checker": (0.8, 3.2), "polly": 30.0}   # USD per million
STEPS = ["plan", "write", "check", "voice"]
STALE = 960                                  # seconds after which a silent step is dead

# No automatic retry on the writer: a repeated call would be paid for twice.
bedrock = boto3.client("bedrock-runtime", region_name=REGION,
                       config=Config(read_timeout=840, connect_timeout=10, retries={"total_max_attempts": 1}))
polly = boto3.client("polly", region_name=REGION, config=Config(retries={"max_attempts": 8, "mode": "adaptive"}))
s3 = boto3.client("s3", region_name=REGION, endpoint_url=os.environ.get("S3_ENDPOINT") or f"https://s3.{REGION}.amazonaws.com",
                  config=Config(signature_version="s3v4"))
lam = boto3.client("lambda", region_name=REGION)

# Languages offered = those Kimi's maker lists as supported AND Polly's generative engine speaks.
# EXTRA_LANGUAGES (for example "hi") adds ones Polly speaks but Kimi's maker does not list.
KNOWN = {"en": "English", "fr": "French", "de": "German", "it": "Italian", "ko": "Korean", "pt": "Portuguese (Brazil)", "es": "Spanish",
         "hi": "Hindi", "nl": "Dutch", "pl": "Polish", "fi": "Finnish"}
CONFIRMED = ["en", "fr", "de", "it", "ko", "pt", "es"]
OFFERED = CONFIRMED + [c for c in re.split(r"[^a-z]+", os.environ.get("EXTRA_LANGUAGES", "").lower()) if c in KNOWN and c not in CONFIRMED]
PLACES = {"en-IN": "Indian", "en-GB": "British", "en-US": "American", "en-AU": "Australian", "en-IE": "Irish", "en-NZ": "New Zealand", "en-SG": "Singaporean",
          "en-ZA": "South African", "fr-FR": "France", "fr-CA": "Canada", "fr-BE": "Belgium", "de-DE": "Germany", "de-AT": "Austria", "de-CH": "Switzerland",
          "es-ES": "Spain", "es-MX": "Mexico", "es-US": "United States", "nl-NL": "Netherlands", "nl-BE": "Belgium"}
MAIN = ["en-IN", "fr-FR", "de-DE", "es-ES", "nl-NL"]       # the accent shown first in each language
# Used only if Polly cannot be asked: locale -> female voices / male voices, from the Polly guide.
GUIDE = {"en-IN": "Kajal Kiara/Arjun", "en-GB": "Amy/Brian", "en-US": "Ruth Danielle/Stephen Matthew", "fr-FR": "Lea Ambre/Remi Florian", "de-DE": "Vicki Tina/Daniel Lennart",
         "it-IT": "Bianca Beatrice/Lorenzo", "ko-KR": "Seoyeon/Hyunduk", "pt-BR": "Camila Carolina/Leo", "es-ES": "Lucia/Sergio", "es-MX": "Mia/Andres",
         "hi-IN": "Kajal Kiara/Arjun", "nl-NL": "Laura/", "pl-PL": "Ewa Ola/", "fi-FI": "Suvi/"}
_voices = {"at": 0, "all": None}


def voices():
    """{language: {voice: (locale, gender)}} for this region, asked of Polly and kept for an hour."""
    if _voices["all"] and time.time() - _voices["at"] < 3600:
        return _voices["all"]
    rows = []
    try:
        extra = {"Engine": "generative", "IncludeAdditionalLanguageCodes": True}
        while True:
            page = polly.describe_voices(**extra)
            for v in page["Voices"]:
                if v.get("Gender") in ("Female", "Male"):
                    rows += [(loc, v["Id"], v["Gender"].lower()) for loc in [v["LanguageCode"], *v.get("AdditionalLanguageCodes", [])]]
            if not page.get("NextToken"):
                break
            extra["NextToken"] = page["NextToken"]
    except ClientError:
        traceback.print_exc()
    if not rows:
        for loc, names in GUIDE.items():
            f, m = names.split("/")
            rows += [(loc, v, "female") for v in f.split()] + [(loc, v, "male") for v in m.split()]
    rows.sort(key=lambda x: (x[0] not in MAIN, x[0], x[1] != "Kajal", x[1]))
    out = {}
    for loc, vid, gender in rows:
        if loc[:2] in OFFERED:
            out.setdefault(loc[:2], {}).setdefault(vid, (loc, gender))
    _voices.update(at=time.time(), all=out)
    return out


def languages():
    return [c for c in OFFERED if c in voices()]


def names(codes):
    n = [KNOWN[c] for c in codes]
    return ", ".join(n[:-1]) + " or " + n[-1] if len(n) > 1 else n[0]


def lang(job):
    return job.get("language", "en")


def in_script(text):
    """Quick check that the outline uses the letters of an offered language."""
    import unicodedata
    allowed = ["LATIN"] + [w for c, w in (("ko", "HANGUL"), ("hi", "DEVANAGARI")) if c in languages()]
    letters = [ch for ch in text if ch.isalpha()]
    return sum(unicodedata.name(ch, "").startswith(tuple(allowed)) for ch in letters) >= 0.9 * max(1, len(letters))


MOODS = {  # mood: (rate, volume, pause after the paragraph in ms)
    "neutral": ("96%", "medium", 550), "tense": ("93%", "medium", 750), "eerie": ("87%", "soft", 900),
    "fearful": ("102%", "medium", 650), "sad": ("86%", "soft", 900), "tender": ("88%", "soft", 800),
    "angry": ("104%", "loud", 550), "joyful": ("103%", "medium", 500), "urgent": ("109%", "loud", 400),
}


class UserError(Exception):
    """A message that is safe and useful to show on the page."""


# ---------- storage ----------
def load(job_id):
    if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{8}", job_id or ""):
        raise UserError("Unknown story.")
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=f"jobs/{job_id}.json")["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            raise UserError("Unknown story.")
        raise


def save(job):
    job["updated"] = time.time()
    s3.put_object(Bucket=BUCKET, Key=f"jobs/{job['id']}.json", Body=json.dumps(job, ensure_ascii=False).encode(),
                  ContentType="application/json")


def job_keys(prefix="jobs/"):
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix)
    return [o["Key"] for p in pages for o in p.get("Contents", [])]


# ---------- models ----------
def charge(job, who, tokens_in, tokens_out):
    pin, pout = PRICE[who]
    c = job.setdefault("cost", {})
    c[who] = round(c.get(who, 0) + (tokens_in * pin + tokens_out * pout) / 1e6, 5)


def strip_reasoning(text):
    text = re.sub(r"<(think|reasoning)>.*?</\1>", "", text, flags=re.S)
    return re.split(r"</(?:think|reasoning)>", text)[-1].strip()


def writer(job, prompt, effort="low", temperature=None):
    body = {"messages": [{"role": "user", "content": prompt}], "reasoning_effort": effort,
            "max_tokens": {"none": 8000, "low": 24000}.get(effort, 64000)}
    if temperature is not None:
        body["temperature"] = temperature
    for attempt in range(4):
        try:
            r = json.loads(bedrock.invoke_model(modelId=WRITER, body=json.dumps(body))["body"].read())
            break
        except ClientError as e:
            code, msg = e.response["Error"]["Code"], e.response["Error"]["Message"]
            if code == "ValidationException" and "temperature" in msg and "temperature" in body:
                body.pop("temperature")
                continue
            if code in ("ThrottlingException", "ServiceUnavailableException", "ModelNotReadyException") and attempt < 3:
                time.sleep(8 * (attempt + 1))
                continue
            raise
    u = r.get("usage", {})
    charge(job, "writer", u.get("prompt_tokens", u.get("input_tokens", 0)), u.get("completion_tokens", u.get("output_tokens", 0)))
    save(job)
    choice = r["choices"][0]
    content = choice["message"].get("content") or ""
    if isinstance(content, list):
        content = "".join(c.get("text", "") for c in content if c.get("type") in (None, "text", "output_text"))
    if choice.get("finish_reason") == "length":
        raise UserError("The writer used its whole token allowance before finishing. Retry, or start again with less thinking.")
    text = strip_reasoning(content)
    if not text:
        raise UserError("The writer returned an empty answer. Please retry.")
    return text


def checker(job, prompt):
    error = None
    for model in CHECKERS:
        for attempt in range(3):
            try:
                r = bedrock.converse(modelId=model, messages=[{"role": "user", "content": [{"text": prompt}]}],
                                     inferenceConfig={"maxTokens": 5000, "temperature": 0.0})
                charge(job, "checker", r["usage"]["inputTokens"], r["usage"]["outputTokens"])
                return "".join(b.get("text", "") for b in r["output"]["message"]["content"])
            except ClientError as e:
                error = e
                if e.response["Error"]["Code"] != "ThrottlingException":
                    break
                time.sleep(4 * (attempt + 1))
    raise error


def parse_json(text):
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the answer")
    value, _ = json.JSONDecoder(strict=False).raw_decode(text[start:])
    return value


def ask_json(call, prompt):
    for attempt in range(2):
        try:
            return parse_json(call(prompt))
        except ValueError:
            if attempt:
                raise
            prompt += "\n\nReturn ONLY one valid JSON object, with no other text."


# ---------- text ----------
def count_words(text):
    return sum(1 for w in text.split() if re.search(r"\w", w))


def paragraphs(text):
    return [re.sub(r"\s*\n\s*", " ", p).strip() for p in re.split(r"\n\s*\n", text) if re.search(r"\w", p)]


def clean(text):
    # One kind of quotation mark, whatever the language: „x“ »x« « x » “x” all become "x".
    text = re.sub(r"„([^„“”\"]*)[“”]", r'"\1"', text)
    if (re.search("[«»]", text) or [""])[0] == "»":              # German books point them inwards
        text = re.sub(r"»([^«»]*)«", r'"\1"', text)
    text = re.sub(r"«\s*|\s*»|[“”„‟]", '"', text)
    return re.sub(r"(?<!\w)[*_]+|[*_]+(?!\w)", "", text).strip()


def split_story(text):
    paras = paragraphs(text.replace("\r", ""))
    head = clean(re.sub(r"^#+\s*", "", paras[0]))
    head = re.sub(r"^title:\s*", "", head, flags=re.I).strip("\"“”")
    if count_words(head) <= 14 and len(paras) > 1:
        return head, [clean(p) for p in paras[1:]]
    return "Untitled", [clean(p) for p in paras]


def numbered(paras):
    return "\n".join(f"[{i}] {p}" for i, p in enumerate(paras, 1))


# ---------- step 1: plan ----------
def step_plan(job):
    prompt = f"""You are planning a 1,500-word short story that will be read aloud. Turn the outline into a story bible the writer must obey.

The story will be in {KNOWN[lang(job)]}. Write the values in {KNOWN[lang(job)]}, with every name spelled as it will appear in the story; keep the keys and the gender values in English.

Return ONLY a JSON object with these keys:
"outline_language": the two-letter ISO code of the language the outline is written in,
"pov": string, "tense": string, "tone": string,
"characters": [{{"name", "age" (number or null), "gender" ("male"/"female"/"unknown"), "facts"}}] - every person who speaks, including unnamed ones,
"facts": [strings] - every fixed number, name, date, time and place,
"timeline": [{{"when", "event"}}] - in order, with exact dates and clock times where the story uses them,
"objects": [{{"name", "path" (who holds it, scene by scene), "payoff"}}],
"scenes": [{{"n", "what_happens", "words"}}] - 5 or 6 scenes whose words add up to 1500,
"ending": string - the clear, final choice and its consequence.

Rules: keep every fact in the outline. Do not add subplots. A clock time after midnight belongs to the NEXT calendar date: make anniversaries and "nights remaining" agree with that. Family ages and dates must be arithmetically possible.

<outline>
{job['outline']}
</outline>"""
    bible = ask_json(lambda p: writer(job, p, "low"), prompt)
    code = str(bible.get("outline_language", "")).lower()[:2]
    if re.fullmatch("[a-z]{2}", code) and code not in languages():
        raise UserError(f"That outline is not in a supported language. Please start again with one in {names(languages())}.")
    if not isinstance(bible.get("characters"), list) or not bible.get("scenes"):
        raise UserError("The plan came back incomplete. Please retry.")
    job["bible"] = bible


# ---------- step 2: write ----------
def step_write(job):
    prompt = f"""Write the complete story from this outline and story bible.

Language: {KNOWN[lang(job)]}. Write as a native author would, in natural literary {KNOWN[lang(job)]}; never translate word for word.

Length: about 1,500 words. Do not count words one by one; follow the scene budgets.
- Obey every fact, date, time and object path in the bible. When an object changes hands, show it.
- One point of view and one tense throughout, as the bible says.
- Show scenes; do not summarise them. Let discoveries happen on the page.
- No cliches ("heart skipped a beat", "cold dread", "blood ran cold"), no gore, no dream ending.
- It will be read aloud: natural sentences of varied length, some dialogue, always inside straight double quotation marks (") whatever the language normally uses, and wording that itself carries the emotion.
- Resolve the ending clearly, through what happens. The last paragraph must end on an image, an action or a line of dialogue. Never explain what the story meant, name its lesson or sum up the emotion.
- When someone recognises a name, face or fact, show how they could know it.
- When someone leaves a place and is later back there, show or mention the return.
Output the title on the first line, a blank line, then only the story, with a blank line between paragraphs. No headings, no markdown, no notes.

<outline>
{job['outline']}
</outline>
<bible>
{json.dumps(job['bible'], ensure_ascii=False)}
</bible>"""
    job["title"], job["paras"] = split_story(writer(job, prompt, job["effort"], 0.8))
    if count_words(" ".join(job["paras"])) < 700:
        raise UserError("The writer stopped far too early. Please retry.")


# ---------- step 3: check and patch ----------
def plain(text):
    text = clean(str(text)).translate(str.maketrans("“”‘’", "\"\"''"))
    return re.sub(r"\s+", " ", text).strip(" .\"'").lower()


def find_issues(job):
    prompt = f"""You are a continuity editor. This story, in {KNOWN[lang(job)]}, was written by someone else and contains mistakes. Your only job is to find them; do not rewrite anything.

First fill in a ledger from the story itself, with the paragraph number of EVERY mention:
- "places": for each building or location, every description of where it is and how people reach it. Two descriptions that cannot both be true are an error.
- "secrets": for each thing that is hidden or must not be known, who knows it and when, and every line of dialogue that gives it away, even politely or by hint. A holder who reveals it before the story means them to is an error.
- "objects": for each important object, who holds it and what state it is in, scene by scene, and what must already have been opened, seen or done for each step.
- "intervals": every stated span ("ten weeks", "the sixth night"), its start and end dates, and the span you calculate from those dates. A time after midnight belongs to the next calendar date.
- "people": for each person, how they know each name or fact they recognise, and how they got back to any place they had left.

Then compare the entries with each other and with the outline, and list every clash. Also list: replies that do not answer the line before them, statements that clash with earlier events, broken or ungrammatical sentences, and a last paragraph that explains the story's meaning. Do not comment on style otherwise.

Return ONLY JSON: {{"ledger": {{"places": [strings], "secrets": [strings], "objects": [strings], "intervals": [strings], "people": [strings]}}, "issues": [{{"para": number, "quote": "a few exact words copied from that paragraph", "problem": "what clashes with what, with both paragraph numbers", "fix": "the smallest change that mends it"}}]}}. Keep ledger entries short. Write everything in English except the quotes.

<outline>
{job['outline']}
</outline>
<story>
{numbered(job['paras'])}
</story>"""
    found = ask_json(lambda p: writer(job, p, "low"), prompt).get("issues", [])
    text, good = [plain(p) for p in job["paras"]], []
    for i in found if isinstance(found, list) else []:
        try:
            n, words = int(i["para"]), plain(i["quote"])
        except (KeyError, TypeError, ValueError):
            continue
        if not words:
            continue
        if not (1 <= n <= len(text) and words in text[n - 1]):      # right words, wrong number
            n = next((k for k, t in enumerate(text, 1) if words in t), 0)
        if n:
            good.append({"para": n, **{k: str(i.get(k, "")) for k in ("quote", "problem", "fix")}})
    return good[:15]


def patch(job, issues, first):
    words = count_words(" ".join(job["paras"]))
    if words < LOW:
        length = f"The story has {words} words and needs about {1500 - words} more: deepen the two or three thinnest paragraphs with action, sound or dialogue. Add no new facts."
    elif words > HIGH:
        length = f"The story has {words} words and must lose about {words - 1500}: tighten the longest paragraphs."
    else:
        length = "The length is right. Keep every edited paragraph close to its present length."
    review = ("A continuity editor's notes are below. Mend every note that is right, in every paragraph it touches, and ignore a note only if the story proves it false. Then read the whole story yourself for "
              "contradictions in dates, times, ages, object handovers and dialogue replies, statements that clash with earlier events, knowledge a character "
              "could not have, and unexplained returns. A missing link usually needs one added sentence. If the last paragraph explains the story's meaning, "
              "cut that and end on an image, an action or dialogue.") if first else "Only the length needs work now."
    prompt = f"""You wrote this story in {KNOWN[lang(job)]}. Repair it in {KNOWN[lang(job)]} with the fewest possible changes; give each "why" in English. Keep all dialogue inside straight double quotation marks ("). {review}
{length}
Return ONLY JSON: {{"edits": [{{"para": number, "text": "the full replacement paragraph", "why": "short reason"}}]}}. Include only paragraphs that must change. Use an empty list if none must.

<bible>
{json.dumps(job['bible'], ensure_ascii=False)}
</bible>
<notes>
{json.dumps(issues, ensure_ascii=False)}
</notes>
<story>
{numbered(job['paras'])}
</story>"""
    edits = ask_json(lambda p: writer(job, p, "low"), prompt).get("edits", [])
    new, log = list(job["paras"]), []
    for e in edits if isinstance(edits, list) else []:
        try:
            n = int(e["para"])
            text = clean(re.sub(r"^\[\d+\]\s*", "", str(e["text"])))
        except (KeyError, TypeError, ValueError):
            continue
        if 1 <= n <= len(new) and text and text != new[n - 1]:
            log.append({"para": n, "before": new[n - 1], "after": text, "why": str(e.get("why", ""))})
            new[n - 1] = text
    after = count_words(" ".join(new))
    # Refuse a patch that damages the length instead of mending it.
    if LOW <= after <= HIGH or abs(after - 1500) <= abs(words - 1500):
        job["paras"] = [q for p in new for q in paragraphs(p)]
        job["changes"] = job.get("changes", []) + log


def step_check(job):
    job["changes"] = []
    job["issues"] = find_issues(job)
    save(job)
    patch(job, job["issues"], True)
    for _ in range(2):
        if LOW <= count_words(" ".join(job["paras"])) <= HIGH:
            break
        patch(job, [], False)
    job["words"] = count_words(" ".join(job["paras"]))


# ---------- step 4: voice ----------
QUOTE = re.compile(r'("[^"]+")')


def segments(paras):
    """Split into narration and speech. Every word is kept, in order."""
    out = []
    for n, p in enumerate(paras, 1):
        p = clean(p)
        balanced = p.count('"') % 2 == 0
        for part in QUOTE.split(p) if balanced else [p]:
            if not part.strip():
                continue
            speech = balanced and bool(QUOTE.fullmatch(part))
            if not re.search(r"\w", part):          # stray punctuation joins its neighbour
                if out and out[-1]["para"] == n:
                    out[-1]["text"] += part
                continue
            out.append({"para": n, "text": part.strip(), "speech": speech})
    return out


def direct(job):
    """Ask the cheap model who speaks each line and how each paragraph feels."""
    segs = segments(job["paras"])
    lines = [{"id": i, "para": s["para"], "line": s["text"]} for i, s in enumerate(segs) if s["speech"]]
    people = [str(c.get("name")) for c in job["bible"]["characters"] if isinstance(c, dict)]
    prompt = f"""You direct an audiobook in {KNOWN[lang(job)]}. Return ONLY JSON:
{{"moods": {{"<paragraph number>": "<mood>"}}, "speakers": {{"<line id>": "<character name>"}}}}
Give every paragraph one mood from: {", ".join(MOODS)}. Let the mood change with the story; use "neutral" for plain narration.
Give every line id a speaker, exactly as spelled in: {json.dumps(people, ensure_ascii=False)}. Work out who is speaking from the text around the line.

<story>
{numbered(job['paras'])}
</story>
<lines>
{json.dumps(lines, ensure_ascii=False)}
</lines>"""
    try:
        d = ask_json(lambda p: checker(job, p), prompt)
        moods, speakers = d.get("moods") or {}, d.get("speakers") or {}
        if isinstance(moods, dict) and isinstance(speakers, dict):
            return {"moods": moods, "speakers": speakers}
    except ValueError:
        pass
    return {"moods": {}, "speakers": {}}          # still narrates, just without direction


def cast_voices(job, narrator):
    """Give each speaking character a voice of the right gender, narrator's accent first."""
    options = voices()[lang(job)]
    accent, used, cast = options[narrator][0], {narrator}, {}
    count = {}
    for s in job["direction"]["speakers"].values():
        count[str(s)] = count.get(str(s), 0) + 1
    people = {str(c.get("name")): c for c in job["bible"]["characters"] if isinstance(c, dict)}
    for name in sorted(count, key=lambda n: -count[n]):
        if name not in people:
            continue
        gender = str(people[name].get("gender", "")).lower()
        pool = [v for v, x in options.items() if x[1] == gender or gender not in ("male", "female")]
        if not pool:                                # no voice of that gender in this language: the narrator reads the lines
            continue
        age = people[name].get("age")
        young = isinstance(age, (int, float)) and age < 16
        pool.sort(key=lambda v: (v in used, options[v][0] != accent, young and v != "Kiara"))
        cast[name] = pool[0]
        used.add(pool[0])
    return cast


def chunks(text, limit=1400):
    out = [""]
    for s in re.split(r"(?<=[.!?।][\"”’']) +|(?<=[.!?।]) +", text):
        while len(s) > limit:
            cut = s.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            out.append(s[:cut])
            s = s[cut:].strip()
        if out[-1] and len(out[-1]) + len(s) > limit:
            out.append(s)
        else:
            out[-1] = (out[-1] + " " + s).strip()
    return [c for c in out if c]


def bare(mp3):
    """Drop the ID3 label Polly puts on every clip, so the joined file is one clean stream."""
    if mp3[:3] == b"ID3" and len(mp3) > 10:
        size = (mp3[6] << 21) | (mp3[7] << 14) | (mp3[8] << 7) | mp3[9]
        return mp3[10 + size:]
    return mp3


def speak(item):
    """One Polly request. Falls back to plainer markup, then to the narrator."""
    rate, volume, _ = MOODS[item["mood"]]
    text = escape(item["text"])
    pause = f'<break time="{item["pause"]}ms"/>' if item["pause"] else ""
    tries = [(item["voice"], f'<speak><prosody rate="{rate}" volume="{volume}">{text}</prosody>{pause}</speak>'),
             (item["voice"], f"<speak>{text}{pause}</speak>"),
             (item["narrator"], f"<speak>{text}{pause}</speak>")]
    for i, (voice, ssml) in enumerate(tries):
        try:
            r = polly.synthesize_speech(Engine="generative", VoiceId=voice, LanguageCode=item["locales"][voice], TextType="ssml",
                                        Text=ssml, OutputFormat="mp3", SampleRate="24000")
            return bare(r["AudioStream"].read()), len(item["text"]), i
        except ClientError as e:
            bad_request = e.response["Error"]["Code"] in ("InvalidSsmlException", "ValidationException", "EngineNotSupportedException",
                                                          "SsmlMarksNotSupportedForTextTypeException", "LanguageNotSupportedException")
            if not bad_request or i == len(tries) - 1:
                raise


def script(job):
    v = job["voice"]
    speakers, moods = job["direction"]["speakers"], job["direction"]["moods"]
    cast = cast_voices(job, v["narrator"]) if v["mode"] == "cast" else {}
    parts = segments(job["paras"]) if v["mode"] == "cast" else [{"para": n, "text": p, "speech": False} for n, p in enumerate(job["paras"], 1)]
    items = []
    for i, s in enumerate(parts):
        mood = str(moods.get(str(s["para"]), "neutral")).lower()
        mood = mood if mood in MOODS else "neutral"
        voice = cast.get(str(speakers.get(str(i))), v["narrator"]) if s["speech"] else v["narrator"]
        last = i == len(parts) - 1 or parts[i + 1]["para"] != s["para"]
        text = re.sub(r'["“”]', "", s["text"]) if v["mode"] == "cast" else s["text"]
        bits = chunks(text)
        for k, bit in enumerate(bits):
            pause = MOODS[mood][2] if last and k == len(bits) - 1 else 0
            if items and items[-1]["voice"] == voice and items[-1]["mood"] == mood and not items[-1]["pause"] and len(items[-1]["text"]) + len(bit) < 1400:
                items[-1]["text"] += " " + bit
                items[-1]["pause"] = pause
            else:
                items.append({"text": bit, "voice": voice, "mood": mood, "pause": pause})
    title = {"text": job["title"] + ".", "voice": v["narrator"], "mood": "neutral", "pause": 1400}
    locales = {v: x[0] for v, x in voices()[lang(job)].items()}
    for i in [title] + items:
        i.update(narrator=v["narrator"], locales=locales)
    return [title] + items, cast


def step_voice(job):
    if not job.get("direction"):
        job["direction"] = direct(job)
        save(job)
    items, cast = script(job)
    with cf.ThreadPoolExecutor(4) as pool:
        done = list(pool.map(speak, items))
    job["take"] = job.get("take", 0) + 1
    key = f"audio/{job['id']}-{job['take']}.mp3"
    s3.put_object(Bucket=BUCKET, Key=key, Body=b"".join(d[0] for d in done), ContentType="audio/mpeg")
    job["audio"], job["cast"] = key, {"Narrator": job["voice"]["narrator"], **cast}
    job["voice_fallbacks"] = sum(1 for d in done if d[2])
    c = job.setdefault("cost", {})
    c["polly"] = round(c.get("polly", 0) + sum(d[1] for d in done) * PRICE["polly"] / 1e6, 5)


# ---------- background runner ----------
def launch(job_id, step):
    lam.invoke(FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"], InvocationType="Event",
               Payload=json.dumps({"job": job_id, "step": step}).encode())


def explain(e):
    if isinstance(e, UserError):
        return str(e)
    if isinstance(e, ClientError):
        return f"AWS said: {e.response['Error']['Code']}: {e.response['Error']['Message']}"[:400]
    return f"{type(e).__name__}: {e}"[:300]


def run_step(job_id, step):
    job = load(job_id)
    if job["status"] != "running" or job["step"] != step:
        return
    try:
        globals()["step_" + step](job)
        i = STEPS.index(step)
        if i + 1 < len(STEPS):
            job["step"] = STEPS[i + 1]
            save(job)
            launch(job_id, STEPS[i + 1])
        else:
            job["status"] = "done"
            save(job)
    except Exception as e:
        traceback.print_exc()
        job.update(status="failed", error=explain(e))
        save(job)


# ---------- web ----------
def pick_voice(b, language):
    narrator, mode = b.get("narrator"), b.get("mode", "cast")
    if narrator not in voices()[language] or mode not in ("cast", "single"):
        raise UserError("Unknown voice setting.")
    return {"narrator": narrator, "mode": mode}


def view(job):
    if job["status"] == "running" and time.time() - job["updated"] > STALE:
        job.update(status="failed", error="This step stopped without an answer. Please retry.")
        save(job)
    v = {"language": lang(job)} | {k: job.get(k) for k in ("id", "status", "step", "error", "title", "paras", "words", "issues", "changes", "cast", "voice", "cost", "outline")}
    if job.get("audio"):
        sign = lambda **extra: s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": job["audio"], **extra}, ExpiresIn=3600)
        name = quote(re.sub(r"[^\w -]", "", job["title"]).strip() or "story")
        v["audio"] = sign()
        v["download"] = sign(ResponseContentDisposition=f"attachment; filename*=UTF-8''{name}.mp3")
    return v


def api(b):
    action = b.get("action")
    if action == "start":
        outline = str(b.get("outline", "")).strip()
        if not 100 <= count_words(outline) <= 350 or len(outline) > 4000:
            raise UserError("The outline should be about 150 to 250 words.")
        language = b.get("language")
        if language not in languages():
            raise UserError(f"Please choose {names(languages())}.")
        if not in_script(outline):
            raise UserError(f"Please write the outline in {names(languages())}.")
        effort = b.get("effort", "low")
        if effort not in ("none", "low", "high"):
            raise UserError("Unknown thinking setting.")
        voice, now = pick_voice(b, language), dt.datetime.now(dt.timezone.utc)
        if len(job_keys(f"jobs/{now:%Y%m%d}-")) >= DAILY_LIMIT:
            raise UserError(f"Today's limit of {DAILY_LIMIT} stories is reached. It resets at midnight UTC.")
        job = {"id": f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}", "status": "running", "step": "plan",
               "language": language, "outline": outline, "effort": effort, "voice": voice}
        save(job)
        launch(job["id"], "plan")
        return view(job)
    if action == "options":
        return {"languages": [{"code": c, "name": KNOWN[c], "voices": [
            {"id": v, "label": ", ".join(x for x in (PLACES.get(loc), gender) if x)} for v, (loc, gender) in voices()[c].items()]} for c in languages()]}
    if action == "list":
        out = []
        for k in sorted(job_keys(), reverse=True)[:20]:
            j = json.loads(s3.get_object(Bucket=BUCKET, Key=k)["Body"].read())
            out.append({"id": j["id"], "title": j.get("title") or "Untitled", "status": j["status"]})
        return {"stories": out}
    job = load(b.get("id"))
    if action == "get":
        return view(job)
    if action in ("retry", "revoice"):
        view(job)                                   # turns a dead step into a failed one
        if job["status"] == "running":
            raise UserError("This story is still being made.")
        if action == "revoice":
            if not job.get("words"):
                raise UserError("The story has to be finished first.")
            job["voice"], job["step"] = pick_voice(b, lang(job)), "voice"
        elif job["status"] != "failed":
            raise UserError("There is nothing to retry.")
        job.update(status="running", error=None)
        save(job)
        launch(job["id"], job["step"])
        return view(job)
    raise UserError("Unknown request.")


def reply(code, body, kind="application/json"):
    return {"statusCode": code, "headers": {"content-type": kind + "; charset=utf-8", "cache-control": "no-store",
                                            "x-content-type-options": "nosniff", "referrer-policy": "no-referrer"},
            "body": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)}


def handler(event, context):
    if "requestContext" not in event:               # background step; a browser request always has requestContext
        return run_step(event["job"], event["step"])
    if event["requestContext"]["http"]["method"] == "GET":
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"), encoding="utf-8") as f:
            return reply(200, f.read(), "text/html")
    try:
        raw = event.get("body") or "{}"
        b = json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
        if not isinstance(b, dict):
            raise UserError("Bad request.")
        if not hmac.compare_digest(str(b.get("code", "")).strip().encode(), ACCESS_CODE.encode()):
            return reply(401, {"error": "That access code is not right."})
        return reply(200, api(b))
    except UserError as e:
        return reply(400, {"error": str(e)})
    except Exception as e:
        traceback.print_exc()
        return reply(500, {"error": explain(e)})
