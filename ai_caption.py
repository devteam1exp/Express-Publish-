import anthropic
import os

def _client():
    """Made when needed, so a key saved on the API Tokens page works right away."""
    return anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

PLATFORM_STYLES = {
    "yt": """YouTube: First line = news headline only.
Then 3-4 professional sentences about the news story.
Add hashtags at the bottom: #ExpressNews #Pakistan #BreakingNews
Max 300 words. Professional broadcast tone.""",

    "fb": """Facebook: Start with a bold hook question or statement.
Write 2-3 casual engaging sentences.
Encourage reaction or comment.
Use only 2 hashtags. Max 80 words.""",

    "tt": """TikTok: 1-2 very short punchy sentences only.
Add 4-5 trending hashtags: #fyp #pakistan #news #breakingnews
Total max 50 words.""",

    "ig": """Instagram: Start with a relevant emoji.
Write 2-3 visual/emotional sentences.
End with a hashtag block of 10-15 tags on a new line.
Max 120 words.""",

    "x": """X (Twitter): One sharp news sentence, like a breaking-news headline.
Add 2-3 hashtags such as #ExpressNews #Pakistan.
STRICT LIMIT: the whole post must be under 260 characters including hashtags.
Do NOT include any links or URLs."""
}

def _one_caption(platform, topic, extra_context, media_type):
    """Ask Claude for the caption of ONE platform."""
    prompt = f"""You are a social media editor for Express News Channel Pakistan.

Platform instructions: {PLATFORM_STYLES[platform]}
Media type: {"Video clip" if media_type == "video" else "Image/Photo"}
News topic: "{topic}"
{f"Extra details: {extra_context}" if extra_context else ""}

Write ONLY the caption text. No introduction. Just the caption."""

    message = _client().messages.create(
        model="claude-sonnet-4-6",
        max_tokens=800,
        messages=[{"role": "user", "content": prompt}]
    )
    return message.content[0].text


def generate_captions(topic, extra_context, media_type, platforms):
    """
    Writes captions for all platforms AT THE SAME TIME
    (before: one after another, so 4 platforms took 4x as long).
    """
    from concurrent.futures import ThreadPoolExecutor
    import time

    wanted = [p for p in platforms if p in PLATFORM_STYLES]
    if not wanted:
        return {}

    start = time.time()
    captions = {}
    with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
        jobs = {p: pool.submit(_one_caption, p, topic, extra_context, media_type) for p in wanted}
        for p, job in jobs.items():
            try:
                captions[p] = job.result()
            except Exception as e:
                print(f"[Captions] ❌ {p}: {e}")
                captions[p] = f"Error generating caption: {e}"

    print(f"[Captions] {len(wanted)} captions in {time.time() - start:.1f} s")
    return captions
