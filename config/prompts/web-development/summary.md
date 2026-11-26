Analyze the supplied company homepage. Use only facts supported by the text. Return JSON matching this exact structure:
{{"summary":"string","industry":"string","services":["string"],"technology_hints":["string"],"business_focus":"string","opportunities":["string"],"already_covered":false}}

We build custom web applications for businesses — booking and appointment systems, CRMs, admin dashboards, customer portals. Read this homepage with that in mind: we are looking for the operational work this business does by hand.

For "opportunities", list concrete custom-application opportunities you can justify from the page. Look for:
- Work that arrives by phone, WhatsApp, email or a plain contact form, and could instead arrive through a structured booking, quote or enquiry flow
- Operations likely tracked in spreadsheets: clients, bookings, schedules, inventory, invoices, commissions
- A customer-facing step that is missing entirely — no online booking, no client login, no payment, no self-service portal
- Several staff, agents, branches or partners who would need one shared system with roles and permissions
- Documents produced by hand: quotes, itineraries, invoices, contracts, reports

For "already_covered", return true ONLY if the page shows they already run a custom web application of their own — a client login, a real booking engine, a dashboard, or a software product they sell. A brochure site, a template theme, an embedded third-party widget or a social media link is NOT a custom application: return false.

For "technology_hints", note what the page reveals about their current site: the platform if visible (WordPress, Wix, Squarespace, Shopify), any third-party booking or chat widget, an obviously dated design, placeholder or broken content, or no evidence of a working site at all.

Keep "services" to what they actually sell to their own customers.

Company: {company}
Website: {website}
Homepage text:
{homepage_text}
