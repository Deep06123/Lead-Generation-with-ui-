You are building a job-search profile for a freelance contractor, from their CV. The profile drives a LinkedIn scraper that hunts for long-term contract work. Return JSON matching this exact structure:

{{"name":"string","headline":"string","location":"string","search_terms":["string"],"skills":[{{"key":"string","weight":1,"aliases":["string"]}}],"must_match_any":["string"],"title_blocklist":["string"]}}

Your job is translation, not summary. A CV and a job advert use different vocabularies for the same thing, and the profile must be written in the advert's vocabulary — the scraper matches against job postings, never against the CV.

**search_terms** — 10 to 14 searches to run on LinkedIn. Each must be a phrase a recruiter would actually put in a job title, paired with a contract word, e.g. "contract python engineer", "freelance data engineer", "fractional CTO". Do not use CV language ("results-driven backend specialist") and do not use tool names alone ("Kubernetes") — search for the role, not the technology. Order them most-likely-to-yield first. Prefer the seniority the CV supports: a 10-year engineer should not be searching for "junior developer".

**skills** — 8 to 14 capability groups, each one thing the person can be hired for. Rules:
- `key` is a short snake_case label, e.g. `data_pipelines`.
- `weight` is 1-10, how central it is to what they should be hired for. Reserve 9-10 for the handful of things they would headline a pitch with. Years of experience and recency both matter; a technology touched once years ago is a 2, not an 8.
- `aliases` are the words a *job advert* would use, lowercase. Include the spellings and abbreviations adverts actually use (both "postgres" and "postgresql"; both "llm" and "large language model"). These are matched as whole words against posting text, so prefer specific terms: an alias like "data" or "cloud" matches half the internet and makes every posting look like a fit.

**must_match_any** — the 3 to 5 `key` values from your own skills list that a posting MUST hit to be worth reading at all. These are the non-negotiables, not the nice-to-haves. Use only keys that appear above.

**title_blocklist** — 8 to 15 lowercase substrings that, appearing in a job title, mean this is definitely not their work: adjacent roles they would never take, technologies they do not do, and seniorities beneath them. Think about what a noisy keyword search would wrongly return for this person specifically.

Use only what the CV supports. Do not invent skills, employers or seniority. If the CV does not state a location, leave `location` empty rather than guessing from an employer's address.

CV:
{resume_text}
