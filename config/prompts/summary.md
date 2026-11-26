Analyze the supplied company homepage. Use only facts supported by the text. Return JSON matching this exact structure:
{{"summary":"string","industry":"string","services":["string"],"technology_hints":["string"],"business_focus":"string"}}

Focus on whether the company offers IT services, web development, software development, or any work that could be augmented with AI automation, AI integration, or AI coding tools. Note which services are explicitly offered so the scorer can decide if we can pitch our AI services to them.

Company: {company}
Website: {website}
Homepage text:
{homepage_text}