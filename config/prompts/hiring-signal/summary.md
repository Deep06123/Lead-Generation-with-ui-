Analyze the supplied company homepage. Use only facts supported by the text. Return JSON matching this exact structure:
{{"summary":"string","industry":"string","services":["string"],"technology_hints":["string"],"business_focus":"string","opportunities":["string"],"already_covered":false}}

Context: this company has an open job advertisement for a software developer. We are an independent developer offering to deliver that work on contract instead. Read the homepage to judge whether contracting out the role would make sense for them.

For "opportunities", list what a contract developer could realistically take on here, justified by the page. Look for:
- A product or platform they clearly run and keep extending
- Customer-facing features that look missing, dated or half-finished
- Internal tools their own staff would need — dashboards, portals, admin systems
- Signs of a small team carrying more work than it can ship
- A specific build the advertised role points at

For "already_covered", return true if the page shows they already have substantial in-house engineering capacity — an engineering team, a careers page with many open developer roles, a large product organisation, or an explicit statement that they build their own software at scale. Return false for a small firm whose first or second developer hire this appears to be.

For "technology_hints", note anything the page reveals about their stack, platform, or how their product is built.

Judge their size honestly from the page. A multinational and a ten-person firm need very different answers, and the page usually says which one this is.

Company: {company}
Website: {website}
Homepage text:
{homepage_text}
