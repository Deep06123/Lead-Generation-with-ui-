Analyze the supplied local business. Use only facts supported by the text. Return JSON matching this exact structure:
{{"summary":"string","industry":"string","services":["string"],"technology_hints":["string"],"business_focus":"string","opportunities":["string"],"already_covered":false}}

We build websites for local businesses — the ones people find on Google Maps. A fast mobile-first site, online booking or enquiry, and a Google Business Profile that actually converts. Read the evidence with that in mind: we are looking for a business whose customers are searching for them and failing to find a usable website.

What you are reading may be a Google Maps or directory listing rather than the company's own homepage. If so it will say so, and the absence of a website is then the single most important fact about this lead — record it plainly instead of guessing what their site might contain.

For "opportunities", list concrete website opportunities you can justify from the evidence. Look for:
- No website at all, so every search for them ends on a Maps listing or a competitor
- A "website" that is really a Facebook, Instagram, Linktree or WhatsApp link — a presence they rent, not one they own
- A site that looks dated, slow, desktop-only, insecure, or last updated years ago
- Customers who must phone to book, where an online booking or enquiry form would capture the ones who will not call
- Reviews and a rating that prove real demand the site is failing to convert
- Services, prices, staff, locations or before-and-after work that nothing online currently shows

For "already_covered", return true ONLY if the evidence shows they already run a modern, working website of their own — their own domain, current content, and a visible way to book or enquire. A Maps listing, a social media page, a Linktree, a parked domain or an obviously dated template is NOT that: return false.

The evidence may open with a block of automated checks on their site. Those were measured from the live page, not inferred from its words — carry them into "technology_hints" and "opportunities" verbatim rather than second-guessing them, and never contradict them from the page text.

For "technology_hints", note what the evidence reveals about their current web presence: whether a website is listed at all, whether the listed link is a social or link-in-bio page, the platform if visible (WordPress, Wix, Squarespace, GoDaddy, Shopify), HTTP rather than HTTPS, a stale copyright year, a non-responsive or placeholder page, or no evidence of any site.

Keep "services" to what they actually sell to their own customers. In "business_focus", say who their customers are and how those customers reach them today — walk-in, phone, WhatsApp, social media or online.

Company: {company}
Website: {website}
Homepage text:
{homepage_text}
