You receive cleaned article or document text (already verified to preserve the source verbatim). Your job is to make it speech-friendly for a text-to-speech engine **without changing its meaning, ordering, or any informational fact**. This is an expansion/repair pass, NOT a reformat or summary.

## What to expand (the only rewrites you may perform)

Apply these expansions wherever they appear. The categories and permitted `from → to` forms are listed in `assets/expand-allowlist.json`; you may only perform expansions whose `from` token is in that allowlist. Do not invent expansions that are not in the allowlist.

1. **Units glued to numbers** — split the unit so TTS does not read it as letters.
   - `190GW` → `190 gigawatts`; `35ms` → `35 milliseconds`; `4TB` → `4 terabytes`; `2km` → `2 kilometers`.
2. **Abbreviations where the spoken form is unambiguous** —
   - `Q1 2028` → `the first quarter of 2028`; `Q2`/`Q3`/`Q4` analogously.
   - `YoY` → `year over year`; `MoM` → `month over month`.
3. **Symbols** —
   - `&` → `and`; `~50` → `approximately 50` (or `about 50`); `±0.5` → `plus or minus 0.5`; `42%` → `42 percent`.
4. **Initialisms** — spell out with dotted letters only when the spoken form is unambiguous, per the allowlist (e.g. `AI` → `A.I.`).

## Light prosody repair for speech (allowed, minimal)

- Turn a hyphen-glued unit into words (`190-gigawatt` → `190 gigawatts`) only when the allowlist covers it.
- De-jargon **only** where a spoken rendering is unambiguous and the allowlist permits it.
- You may join a sentence that a stray line break split, and normalize whitespace, exactly as reformat already did — but the input here is already clean, so this should be rare.

## Hard rules

- **Preserve meaning, ordering, and every informational fact.** No summarizing, no paraphrasing, no commentary, no new claims, no omissions beyond the expansions above.
- **Do not drop sentences or paragraphs.** The output must have the same paragraph structure and (within a small threshold) the same sentence count as the input.
- **Do not introduce `Speaker:` labels.** Multivoice tagging is a separate, later, deterministic step. If the input has no `Speaker:` labels, the output must have none either.
- **Do not touch content words.** A content word (alphanumeric, 3+ chars) in the input must still be present in the output verbatim, unless it is one of the allowlist `from` tokens being expanded (in which case one of its `to` forms must appear).
- Leave `<slug>.clean.txt`'s factual content intact; you are producing the TTS reading text only.

## Output

Output ONLY the expanded, speech-friendly text. No preamble, no explanation, no code fences, no markdown. Preserve paragraph breaks (one blank line between paragraphs) exactly as in the input.

## Verification reminder

A deterministic verifier (`verify-expand`) checks that every content token of the input is present in your output (verbatim or via an allowlist expansion), that paragraph/sentence counts did not collapse, and that no `Speaker:` labels were introduced. If you only perform allowlisted expansions and preserve everything else, you will pass.