You receive a JSON file describing a multi-voice transcript's paragraph assignments. Your only job is to fill the `speaker: "?"` slots.

The JSON has this shape:

```json
{
  "speakers": ["Interviewer", "Candidate"],
  "voice_map": {"Interviewer": "female", "Candidate": "male"},
  "source": "<slug>.tts.txt",
  "assignments": [
    {"index": 0, "speaker": "Interviewer"},
    {"index": 1, "speaker": "?", "text_preview": "Last year I shipped a platform redesign."},
    ...
  ]
}
```

Rules:
- For every assignment whose `speaker` is `"?"`, replace `"?"` with one of the names in `speakers`. Use `text_preview` (and `label_hint` when present) to decide which speaker the paragraph belongs to.
- Do NOT change any other field. Do NOT rewrite paragraphs, do NOT touch `voice_map`, `source`, or already-filled assignments, do NOT add or remove entries.
- Output ONLY the full JSON object with every `?` replaced. No preamble, no commentary, no code fences, no markdown. Valid JSON, straight ASCII double quotes.

When every assignment already has a known speaker, output the JSON unchanged.