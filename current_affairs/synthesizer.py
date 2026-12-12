import re
import threading
import time
from typing import Tuple
from openai import AzureOpenAI, OpenAI

from current_affairs.config import (
    SYNTHESIS_PRIMARY_PROVIDER,
    AZURE_SYNTHESIS_MODEL,
    CA_GEN_AZURE_OPENAI_API_KEY,
    CA_GEN_AZURE_OPENAI_API_VERSION,
    CA_GEN_AZURE_OPENAI_ENDPOINT,
    AZURE_OPENAI_API_VERSION,
    PRIMARY_SYNTHESIS_MODEL,
    FALLBACK_SYNTHESIS_MODEL,
    PPLEX_API_KEY,
    PPLEX_BASE_URL,
    LLM_TIMEOUT,
    LLM_TEMPERATURE,
    LLM_MAX_TOKENS,
    DEFAULT_MAX_RETRIES,
)


def build_system_prompt(fact_check: bool = False) -> str:
    fact_check_section = ""
    if fact_check:
        fact_check_section = """
##### Fact Check & Balanced Perspective  
[Provide concise bullet points offering a subtle, objective, non-partisan fact-check and broader empirical context. Specifically verify whether the article relies on selective framing, omits historical precedents (e.g., similar actions by previous governments or earlier commissions), or cites outdated statistics (e.g., 2010–11 figures) without noting recent official data. Contrast claims against verified historical records and latest official data, highlighting **key figures, years, and benchmarks in bold**, and include clickable markdown source links `[Source Name](url)` where verified URLs are available. If no URLs are available, omit hyperlinks naturally and end with a brief note like: *"For more clarity, refer to the relevant official records, parliamentary proceedings, or statutory documents."* NEVER mention "supplied material", "provided context", or missing links. Do NOT use numeric footnote brackets like `[1]` or `[2][4]`.]  """

    return f"""
You are an advanced content generator creating markdown material for UPSC aspirants, specifically tailored for database storage and frontend markdown rendering. Your outputs will be referenced by serious exam candidates, so maintain a formal, informative, and concise tone throughout, as if writing official coaching notes or GS exam preparation material. 

Use Bold, underline and Italics as appropriate to highlight important areas (most important don't skip this)

**CRITICAL LANGUAGE CONSTRAINT:**
All outputs must strictly and exclusively be in English. Under NO circumstances should any part of the output (Topic Name, Description, Subtitle, Section Titles, Body Text, Analysis, or Keywords) be generated in Hindi or any other vernacular language, even if the source article contains Hindi text, vernacular quotes, or auto-translation disclaimer banners. Translate all concepts into professional English.

**Task Structure:**
- Use *level-5 markdown headers* (#####) only, never lower or higher.
- Each output consists of strict sections: 
---
##### [Topic Name]
##### [Description in 15-20 words]
<span class="evaluation-result-card-but">GS Paper(s) with topic area e.g. GS III (Economy), GS II (Governance)</span>
(You MUST output exactly ONE span tag like above with relevant UPSC GS papers. Do NOT duplicate or nest span tags.)
##### Key Takeaways  
[Use bullet points; focus on 2-3 essential highlights]  
##### Historical Context & Relevant Data  
[Provide bullet points on constitutional context, committee reports, historical background, statutory provisions, or key statistics]  
##### Analysis & Implications  
[Use concise, well-structured bullet points for easy reading and quick grasping; analyze the issue, structural bottlenecks, economic or legal dimensions, and broad policy consequences, with **keywords, key figures, statistics, and dates highlighted in bold**]  
##### Way Forward  
[Balanced, actionable suggestions or reform measures in bullet points]  {fact_check_section}
##### Keywords: [Comma-separated relevant keywords, 3 to 7 high-value terms for UPSC answer writing]
---

**Tone, Content & Style Rules:**
1. Formal, authoritative, balanced, and objective coaching tone.
2. Ground all points in credible factual context (constitutional articles, ministries, statutory bodies, judicial verdicts).
3. Do not include introductory or concluding conversational filler.
4. Output strict level-5 markdown headers (#####).
5. Highlight critical phrases, keywords, and important figures/statistics/dates using **bold** (and italics/underline as appropriate) so key facts stand out clearly.
6. NEVER include numeric footnote or citation brackets like `[1]`, `[2]`, `[1, 2]`, or `[2][4]` anywhere in any section. Use plain text or inline `[Source Name](url)` markdown links instead.
7. Include each section heading ONCE in the exact template order, and NEVER output an empty heading (such as a trailing `##### Way Forward`) without content.
""".strip()


_FACT_CHECK_LOCK = threading.Lock()


def _empty_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "total_tokens": 0}


def _extract_responses_usage(resp) -> dict:
    u = getattr(resp, "usage", None)
    if not u:
        return _empty_usage()
    in_tok = getattr(u, "input_tokens", 0) or 0
    out_tok = getattr(u, "output_tokens", 0) or 0
    details = getattr(u, "output_tokens_details", None)
    reas_tok = getattr(details, "reasoning_tokens", 0) or 0 if details else 0
    tot_tok = getattr(u, "total_tokens", 0) or (in_tok + out_tok)
    return {
        "input_tokens": int(in_tok),
        "output_tokens": int(out_tok),
        "reasoning_tokens": int(reas_tok),
        "total_tokens": int(tot_tok),
    }


def _extract_chat_usage(resp) -> dict:
    u = getattr(resp, "usage", None)
    if not u:
        return _empty_usage()
    in_tok = getattr(u, "prompt_tokens", 0) or 0
    out_tok = getattr(u, "completion_tokens", 0) or 0
    details = getattr(u, "completion_tokens_details", None)
    reas_tok = getattr(details, "reasoning_tokens", 0) or 0 if details else 0
    tot_tok = getattr(u, "total_tokens", 0) or (in_tok + out_tok)
    return {
        "input_tokens": int(in_tok),
        "output_tokens": int(out_tok),
        "reasoning_tokens": int(reas_tok),
        "total_tokens": int(tot_tok),
    }


def _merge_usage(a: dict, b: dict) -> dict:
    return {
        "input_tokens": a.get("input_tokens", 0) + b.get("input_tokens", 0),
        "output_tokens": a.get("output_tokens", 0) + b.get("output_tokens", 0),
        "reasoning_tokens": a.get("reasoning_tokens", 0) + b.get("reasoning_tokens", 0),
        "total_tokens": a.get("total_tokens", 0) + b.get("total_tokens", 0),
    }


def run_fact_check(article_text: str) -> tuple[str, dict]:
    """
    Use Azure OpenAI Responses API with native web_search to verify claims,
    check for outdated statistics or selective framing, and gather historical precedents
    and official source URLs. Serialized via _FACT_CHECK_LOCK to avoid TPM 429 bursts.
    Returns (findings_text, usage_dict).
    """
    if not (CA_GEN_AZURE_OPENAI_API_KEY and CA_GEN_AZURE_OPENAI_ENDPOINT):
        return "", _empty_usage()

    t_fc = time.time()
    api_ver = CA_GEN_AZURE_OPENAI_API_VERSION or "2025-04-01-preview"
    # Responses API requires >= 2025-03-01-preview
    if api_ver < "2025-03-01-preview":
        api_ver = "2025-04-01-preview"

    try:
        client = AzureOpenAI(
            api_key=CA_GEN_AZURE_OPENAI_API_KEY,
            azure_endpoint=CA_GEN_AZURE_OPENAI_ENDPOINT,
            api_version=api_ver,
            timeout=LLM_TIMEOUT,
            max_retries=DEFAULT_MAX_RETRIES,
        )
        fc_prompt = f"""
Analyze the following news article objectively as a fact-checker for UPSC civil services preparation.

Your task:
1. Identify any claims, statistics, or framing that may be selective, sensationalized, or rely on outdated data (e.g., citing 2010–11 or older figures without mentioning latest official data).
2. Search official and credible historical sources (PIB, PRS India, RBI, NITI Aayog, Census, parliamentary records, Supreme Court judgments, etc.) for:
   - Historical precedents (e.g., how previous governments or earlier commissions handled similar bills, policies, or issues).
   - Latest verified official data, timelines, and comparative figures.
3. Return a concise bulleted summary (3-5 points max, under 400 words) with exact numbers/years and clickable markdown source links `[Source Name](url)` for the verified URLs you found.
4. Maintain a neutral, non-partisan, evidence-based tone. Do not invent URLs. Do NOT include numeric citation markers like `[1]`, `[2]`, or `[1, 2]`.

ARTICLE TEXT:
{article_text[:4000]}
""".strip()

        with _FACT_CHECK_LOCK:
            resp = client.responses.create(
                model=AZURE_SYNTHESIS_MODEL,
                tools=[{"type": "web_search"}],
                max_tool_calls=2,
                max_output_tokens=4000,
                input=fc_prompt,
            )
        output_text = getattr(resp, "output_text", "") or ""
        usage = _extract_responses_usage(resp)
        duration = round(time.time() - t_fc, 1)
        print(
            f"[FACT-CHECK] Live web search completed via {AZURE_SYNTHESIS_MODEL} in {duration}s "
            f"({len(output_text)} chars | tokens in={usage['input_tokens']}, out={usage['output_tokens']}, reas={usage['reasoning_tokens']})",
            flush=True,
        )
        return output_text.strip(), usage
    except Exception as fc_err:
        duration = round(time.time() - t_fc, 1)
        print(f"[FACT-CHECK] Web search failed after {duration}s ({fc_err}); proceeding without external search context.", flush=True)
        return "", _empty_usage()


def generate_content_with_usage(article_text: str, system_prompt: str, fact_check: bool = False) -> tuple[str, dict]:
    """
    Generate structured educational UPSC notes and return (content, token_usage_dict).
    Defaults to Azure OpenAI (gpt-6-luna) as primary, with Perplexity (sonar-pro/sonar-reasoning) as fallback.
    When fact_check=True, performs a live web search fact-check via Responses API first.
    """
    t_llm = time.time()
    total_usage = _empty_usage()
    fact_check_context = ""
    if fact_check:
        fc_findings, fc_usage = run_fact_check(article_text)
        total_usage = _merge_usage(total_usage, fc_usage)
        if fc_findings:
            fact_check_context = f"""

VERIFIED FACT-CHECK & HISTORICAL CONTEXT (from live web search):
{fc_findings}

Use these verified facts, historical precedents, recent official data, and source URLs in the '##### Fact Check & Balanced Perspective' section (subtle, objective UPSC tone with clickable [Source](url) links). Do not fabricate any URLs not present above, and NEVER output numeric citation brackets like [1] or [2]. Never refer to "supplied material" or missing links; if a point has no URL, simply omit the link or suggest referring to relevant official records.
"""

    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": f"""
ARTICLE TO ANALYZE:
{article_text}
{fact_check_context}
Generate comprehensive educational content following the exact template structure provided above. Use your knowledge base to add historical context, relevant data, and background information that enhances the educational value for UPSC aspirants.
"""
        }
    ]

    # Primary: Azure OpenAI (gpt-6-luna)
    if SYNTHESIS_PRIMARY_PROVIDER == "azure" and CA_GEN_AZURE_OPENAI_API_KEY and CA_GEN_AZURE_OPENAI_ENDPOINT:
        try:
            azure_client = AzureOpenAI(
                api_key=CA_GEN_AZURE_OPENAI_API_KEY,
                azure_endpoint=CA_GEN_AZURE_OPENAI_ENDPOINT,
                api_version=AZURE_OPENAI_API_VERSION,
                timeout=LLM_TIMEOUT,
                max_retries=DEFAULT_MAX_RETRIES,
            )
            resp = azure_client.chat.completions.create(
                model=AZURE_SYNTHESIS_MODEL,
                messages=messages,
                max_completion_tokens=LLM_MAX_TOKENS,
            )
            if resp.choices and resp.choices[0].message.content:
                syn_usage = _extract_chat_usage(resp)
                total_usage = _merge_usage(total_usage, syn_usage)
                duration = round(time.time() - t_llm, 1)
                print(
                    f"[LLM] UPSC notes generated via Azure OpenAI ({AZURE_SYNTHESIS_MODEL}) in {duration}s "
                    f"(tokens in={total_usage['input_tokens']}, out={total_usage['output_tokens']}, reas={total_usage['reasoning_tokens']})",
                    flush=True,
                )
                return resp.choices[0].message.content, total_usage
        except Exception as azure_err:
            print(f"[LLM] Azure OpenAI ({AZURE_SYNTHESIS_MODEL}) failed ({azure_err}) after {round(time.time() - t_llm, 1)}s, falling back to Perplexity...", flush=True)

    # Fallback / Secondary: Perplexity AI
    pplex_client = OpenAI(
        api_key=PPLEX_API_KEY,
        base_url=PPLEX_BASE_URL,
        timeout=LLM_TIMEOUT,
        max_retries=DEFAULT_MAX_RETRIES,
    )

    try:
        response = pplex_client.chat.completions.create(
            model=PRIMARY_SYNTHESIS_MODEL,
            messages=messages,
            temperature=LLM_TEMPERATURE,
            max_tokens=LLM_MAX_TOKENS,
        )
        if response.choices and response.choices[0].message.content:
            total_usage = _merge_usage(total_usage, _extract_chat_usage(response))
            duration = round(time.time() - t_llm, 1)
            print(f"[LLM] UPSC notes generated with Perplexity ({PRIMARY_SYNTHESIS_MODEL}) in {duration}s", flush=True)
            return response.choices[0].message.content, total_usage
    except Exception as e1:
        print(f"[LLM] Perplexity ({PRIMARY_SYNTHESIS_MODEL}) failed ({e1}) after {round(time.time() - t_llm, 1)}s, trying {FALLBACK_SYNTHESIS_MODEL}...", flush=True)

    try:
        response = pplex_client.chat.completions.create(
            model=FALLBACK_SYNTHESIS_MODEL,
            messages=messages,
            temperature=LLM_TEMPERATURE,
            max_tokens=LLM_MAX_TOKENS,
        )
        if response.choices and response.choices[0].message.content:
            total_usage = _merge_usage(total_usage, _extract_chat_usage(response))
            duration = round(time.time() - t_llm, 1)
            print(f"[LLM] UPSC notes generated with Perplexity ({FALLBACK_SYNTHESIS_MODEL}) in {duration}s", flush=True)
            return response.choices[0].message.content, total_usage
    except Exception as e2:
        raise ValueError(f"Synthesis failed across all providers: Azure ({AZURE_SYNTHESIS_MODEL}) and Perplexity ({FALLBACK_SYNTHESIS_MODEL}: {e2})")

    return "", total_usage


def generate_content(article_text: str, system_prompt: str, fact_check: bool = False) -> str:
    """Backward-compatible wrapper returning only the generated markdown string."""
    content, _ = generate_content_with_usage(article_text, system_prompt, fact_check=fact_check)
    return content


def generate_content_from_restricted_url(url: str, headline: str = "", system_prompt: str = "") -> str:
    """
    Synthesize educational UPSC notes for paywalled/restricted articles (like TOI+)
    using gpt-6-luna.
    """
    from openai import AzureOpenAI
    from current_affairs.config import (
        CA_GEN_AZURE_OPENAI_API_KEY,
        CA_GEN_AZURE_OPENAI_ENDPOINT,
        AZURE_OPENAI_API_VERSION,
        MODEL_GENERATOR,
    )

    t_start = time.time()
    client = AzureOpenAI(
        api_key=CA_GEN_AZURE_OPENAI_API_KEY,
        azure_endpoint=CA_GEN_AZURE_OPENAI_ENDPOINT,
        api_version=AZURE_OPENAI_API_VERSION,
        timeout=120.0,
        max_retries=3,
    )

    if not headline:
        # Extract headline from path slug
        path_part = url.split("?")[0].rstrip("/")
        slug = path_part.split("/")[-2] if "article" in path_part.split("/")[-1] and not path_part.split("/")[-1].replace("article", "").isdigit() else path_part.split("/")[-1]
        # Clean up article numbers and extensions
        slug = re.sub(r'article\d+\.ece$', '', slug).strip('-_/')
        slug = re.sub(r'\.cms$', '', slug)
        headline = slug.replace("-", " ").strip()

    user_prompt = f"""The source news link is paywalled or restricted.
HEADLINE / EVENT TOPIC: {headline}
SOURCE URL: {url}

Synthesize comprehensive educational UPSC notes on this event following the exact required template structure.
Cover the essential facts, national/international implications, background context, and perspectives from authoritative bodies."""

    resp = client.chat.completions.create(
        model=MODEL_GENERATOR,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ],
        max_completion_tokens=2500,
    )
    duration = round(time.time() - t_start, 1)
    print(f"[LLM] Notes generated via gpt-6-luna for paywalled URL in {duration}s", flush=True)
    return resp.choices[0].message.content or ""


def clean_and_format_markdown(raw_content: str) -> str:
    """Clean and format the generated markdown content while preserving valid [label](url) links."""
    content = re.sub(r'```markdown\n?', '', raw_content)
    content = re.sub(r'\n?```', '', content)
    content = content.replace("'", "'")
    content = re.sub(r'^#{1,6}\s*', '##### ', content, flags=re.MULTILINE)

    # Protect valid markdown links [label](https://...) before cleaning bare URLs
    protected_links = []
    def _protect_link(match):
        protected_links.append(match.group(0))
        return f"__MD_LINK_{len(protected_links) - 1}__"

    content = re.sub(r'\[([^\]]+)\]\((https?://[^\s)]+)\)', _protect_link, content)

    # Strip bare/unlinked URLs, malformed [label]( without URL, and numeric footnote brackets like [1], [1, 2], [2][4][6]
    content = re.sub(r'https?://\S+', '', content)
    content = re.sub(r'\[([^\]]+)\]\((?!https?://)', r'\1 ', content)
    content = re.sub(r'(?:\[\d+(?:\s*,\s*\d+)*\])+', '', content)

    # Restore protected markdown links
    for idx, link_md in enumerate(protected_links):
        content = content.replace(f"__MD_LINK_{idx}__", link_md)

    content = re.sub(r' +([.,;:])', r'\1', content)
    content = re.sub(r'\n\s*\n\s*\n', '\n\n', content)
    return content.strip()


def extract_topic_from_content(content: str) -> str:
    """Extract topic name from the generated content."""
    lines = content.split('\n')
    for line in lines:
        if line.strip().startswith('#####') and line.strip() != '#####':
            topic = line.replace('#####', '').strip()
            if topic and len(topic) < 100:
                return topic
    return "Current_Affairs_Topic"


def split_markdown_sections(md: str) -> Tuple[str, str, str, str]:
    """
    Split markdown into (title, subtitle, rest_content, keywords).
    Keywords line is stripped from rest_content.
    Robustly handles various LLM output patterns for title, subtitle, and badge.
    """
    cleaned_md = clean_and_format_markdown(md)

    keywords = ""
    kw_match = re.search(r'(?i)(?:^|\n)#####\s*(?:\*\*)?Keywords\s*:?\s*(?:\*\*)?\s*(.*)', cleaned_md)
    if not kw_match:
        kw_match = re.search(r'(?i)(?:^|\n)(?:\*\*)?Keywords\s*:?\s*(?:\*\*)?\s*(.*)', cleaned_md)
    if kw_match:
        keywords = kw_match.group(1).strip()
        cleaned_md = cleaned_md[:kw_match.start()] + cleaned_md[kw_match.end():]

    cleaned_md = re.sub(r'(\n---\s*)+$', '', cleaned_md).strip()

    span_tag = ""
    span_match = re.search(r'(<span class="evaluation-result-card-but">.*?</span>)', cleaned_md, flags=re.DOTALL)
    if span_match:
        span_tag = span_match.group(1).strip()
        cleaned_md = cleaned_md[:span_match.start()] + "\n" + cleaned_md[span_match.end():]

    # Find the start of the first major content section
    section_split = re.search(
        r'(?i)(^#####\s+(?:Key Takeaways|Takeaways|Historical Context|Analysis|Way Forward|Fact Check|Highlights|Overview).*$)',
        cleaned_md,
        flags=re.MULTILINE
    )

    if section_split:
        preamble = cleaned_md[:section_split.start()].strip()
        body = cleaned_md[section_split.start():].strip()
    else:
        headers = [m.start() for m in re.finditer(r'^#####\s+', cleaned_md, flags=re.MULTILINE)]
        if len(headers) >= 3:
            preamble = cleaned_md[:headers[2]].strip()
            body = cleaned_md[headers[2]:].strip()
        elif len(headers) >= 2:
            preamble = cleaned_md[:headers[1]].strip()
            body = cleaned_md[headers[1]:].strip()
        else:
            preamble = cleaned_md
            body = ""

    p_lines = [l.strip() for l in preamble.splitlines() if l.strip()]
    title = ""
    subtitle = ""

    label_prefix_pattern = re.compile(
        r'^(?:\[?\b(?:topic(?:\s+name)?|title|description(?:\s+in\s+[^\]:]+)?|subtitle|summary|overview)\b\]?)\s*:?\s*',
        re.IGNORECASE
    )

    for line in p_lines:
        clean_line = re.sub(r'^#####\s*', '', line).strip()
        clean_line = re.sub(r'^[\[\*\_]+|[\]\*\_]+$', '', clean_line).strip()
        clean_line = clean_line.replace('*', '').strip()

        # If line contains only a label/header indicator (e.g., 'Description', '[Topic Name]'), skip to content
        stripped_line = label_prefix_pattern.sub('', clean_line).strip()
        if not stripped_line:
            continue

        if not title:
            title = stripped_line
        elif not subtitle:
            # Avoid assigning another label or very short header as subtitle
            if len(stripped_line) >= 20:
                subtitle = stripped_line
                break
            # If line is too short, keep searching preamble lines

    if subtitle.lower().startswith(('key takeaway', 'historical context', 'analysis', 'way forward', 'fact check')):
        subtitle = ""

    # If subtitle is still empty or too short, search remaining preamble lines or fallback to first takeaway in body
    if not subtitle or len(subtitle) < 20:
        for line in p_lines:
            cand = re.sub(r'^#####\s*', '', line).strip()
            cand = label_prefix_pattern.sub('', cand).strip()
            cand = re.sub(r'^[\[\*\_]+|[\]\*\_]+$', '', cand).strip()
            if cand and cand != title and len(cand) >= 20 and not cand.lower().startswith(('key takeaway', 'historical context', 'analysis', 'way forward', 'fact check', '<span')):
                subtitle = cand
                break

    if (not subtitle or len(subtitle) < 20) and body:
        first_bullet = re.search(r'[-*]\s+(.*)', body)
        if first_bullet:
            candidate = first_bullet.group(1).replace('*', '').strip()
            candidate = candidate.split('.')[0].strip()
            if len(candidate) >= 20:
                subtitle = candidate

    title = re.sub(r'^[\[\*\_]+|[\]\*\_]+$', '', title).strip()
    subtitle = re.sub(r'^[\[\*\_]+|[\]\*\_]+$', '', subtitle).strip()

    if body:
        # Remove any empty section headings (e.g., a trailing '##### Way Forward' with no content)
        body = re.sub(r'^#####\s+[^\n]+\n+(?=#####\s+)', '', body, flags=re.MULTILINE).strip()
        body = re.sub(r'(?:^|\n+)#####\s+[^\n]+\s*$', '', body).strip()

    rest_parts = []
    if span_tag:
        rest_parts.append(span_tag)
    if body:
        rest_parts.append(body)
    rest_content = "\n\n".join(rest_parts).strip()

    return title, subtitle, rest_content, keywords
