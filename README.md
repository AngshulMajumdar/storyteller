# Storyteller

Give it a 150 to 250 word outline. It plans, writes and proofreads a short story of about 1,500 words, then narrates it with a different voice for each character.

It runs serverless in your own AWS account and installs with one command.

![The outline form, the progress view and a finished story](docs/screens.png)

**Read a sample:** [The Clockmaker's Daughter](examples/the-clockmakers-daughter.md), an outline and the unedited story it became.

**Hear it:** [the narration](https://github.com/AngshulMajumdar/storyteller/raw/main/examples/The%20Clockmakers%20Daughter.mp3) (MP3, 8 min 48 s). A different run of the same outline.

## How it works

```mermaid
flowchart LR
    O[Outline] --> P[Plan<br/>Kimi K3]
    P -->|story bible| W[Write<br/>Kimi K3]
    W --> A[Audit<br/>Kimi K3]
    A -->|contradictions| R[Repair<br/>Kimi K3]
    R --> D[Direct<br/>Nova Pro]
    D -->|moods and speakers| V[Narrate<br/>Polly Generative]
    V --> M[Story and MP3]
```

1. **Plan.** The outline becomes a story bible: characters, fixed facts, a dated timeline, who holds each object, and scenes with word budgets.
2. **Write.** The whole story is written in one call, against the bible.
3. **Audit.** A separate call builds a ledger of every place, secret, object, time span and person, then compares the entries to find contradictions.
4. **Repair.** Only the paragraphs that need it are rewritten. The page shows what was found and what changed.
5. **Direct.** A cheaper model gives each paragraph a mood and each line of dialogue a speaker.
6. **Narrate.** Moods become pace, volume and pauses. Characters get voices that match their gender where the language has one.

## Design choices

- **Consistency is a separate job.** A story can read well and still move a lighthouse from a pier to a cliff. In early trials, a general "check for errors" prompt on a smaller model missed exactly that. The ledger makes the model collect the facts before it judges them.
- **Low reasoning effort is the default.** At maximum effort, the writer produced about 16,700 words of reasoning for a 1,542-word story, much of it counting words. Here the code does the counting.
- **Each step is its own Lambda run.** No step can use up another's time limit. A failed step resumes where it stopped, so finished steps are not paid for twice.
- **Repairs cannot spoil the length.** A set of edits that pushes the story further from its target is refused.
- **Only supported languages are offered.** The menu holds the languages Kimi's maker lists that also have a Polly generative voice in your region.

## Languages

English, French, German, Italian, Korean, Portuguese (Brazil) and Spanish.

Hindi, Dutch, Polish and Finnish have voices, but Kimi's maker does not list them. You can switch them on to try them:

```bash
EXTRA_LANGUAGES=hi bash deploy.sh
```

So far the stories have been reviewed only in English.

## Install

You need an AWS account with access to Kimi K3 and Amazon Nova Pro in Amazon Bedrock. Try Kimi K3 once in the [Bedrock playground](https://console.aws.amazon.com/bedrock/home#/text-generation-playground) first, so that the model is enabled for your account.

In [AWS CloudShell](https://console.aws.amazon.com/cloudshell/home):

```bash
git clone https://github.com/AngshulMajumdar/storyteller.git
cd storyteller
bash deploy.sh
```

It prints a web address and an access code.

| To do this | Run |
|---|---|
| Update, keeping the address, code and stories | `bash deploy.sh` |
| Change the daily limit (normally 10 stories) | `DAILY_LIMIT=5 bash deploy.sh` |
| Use another region (normally Sydney) | `STORY_REGION=us-east-1 bash deploy.sh` |
| Remove the app and every story | `bash deploy.sh delete` |

The daily limit returns to 10 on an update unless you set it again.

## Cost

Roughly **$0.45 to $0.50 per story** with the default settings, estimated from December 2026 list prices. About half is narration. Each finished story shows its own estimate.

## Security

- Stories and recordings sit in a private S3 bucket. Audio links expire after an hour.
- The page is public, but every action needs the access code, which is generated during installation and never stored in this repository.
- Everyone with the code shares the same story list, daily limit and AWS bill.

## Tests

The suite runs the whole pipeline on simulated storage, with the AI services faked, so it costs nothing:

```bash
pip install -r tests/requirements.txt
pytest tests
```

It checks, among other things, that every word is narrated exactly once, that a failed step resumes without repeating paid work, and that unsupported languages are refused. It does not measure story or voice quality.

## Limits

- The audit reduces contradictions; it does not guarantee there are none. The sample story still has a few small ones.
- Polly has no direct control for emotion. Feeling comes from the wording, plus pace, volume and pauses.
- There are no children's voices, so child characters are read by adults.
- Some languages have few voices, so characters may share one.

## Files

| Path | What it is |
|---|---|
| `app/app.py` | The Lambda function: pipeline, storage and web API |
| `app/index.html` | The web page |
| `deploy.sh` | Installs, updates and removes everything |
| `tests/` | The test suite |
| `examples/` | A sample story with its narration, and an outline to try |

Created by [Angshul Majumdar](https://github.com/AngshulMajumdar).
