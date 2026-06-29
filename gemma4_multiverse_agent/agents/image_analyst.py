"""
ImageAnalystAgent implementation.
Captures a page screenshot via Playwright, encodes it to base64,
and performs multimodal analysis via Cerebras.
"""

import os
import base64
import logging
from typing import Optional, Callable

from .base import BaseAgent

logger = logging.getLogger(__name__)


async def screenshot_to_base64(url_or_path: str) -> tuple[str, str]:
    """Capture a page screenshot using Playwright or read a local file and return it as a tuple of (base64_data, mime_type)."""
    import os
    
    # If the target is a local file path that exists, load it directly
    if os.path.exists(url_or_path) and os.path.isfile(url_or_path):
        logger.info(f"Loading local image file: {url_or_path}")
        with open(url_or_path, "rb") as f:
            data = f.read()
            
        # Detect MIME type based on magic bytes
        if len(data) >= 12:
            head = data[:12]
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                mime = "image/png"
            elif head[:3] == b"\xff\xd8\xff":
                mime = "image/jpeg"
            elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                mime = "image/webp"
            elif head[:3] == b"GIF":
                mime = "image/gif"
            else:
                mime = "image/png"
        else:
            mime = "image/png"
            
        return base64.b64encode(data).decode(), mime

    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        # Launch headless browser
        browser = await p.chromium.launch(headless=True)
        try:
            # Create a page context with standard viewport and user agent
            context = await browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            )
            page = await context.new_page()
            
            logger.info(f"Playwright navigating to: {url_or_path}")
            await page.goto(url_or_path, wait_until="networkidle", timeout=30000)
            
            # Wait briefly to let lazy loading charts or elements stabilize
            await page.wait_for_timeout(2000)
            
            # Take screenshot and save it
            temp_path = "temp_screenshot.png"
            screenshot = await page.screenshot(path=temp_path, full_page=False)
            logger.info(f"Successfully captured screenshot for: {url_or_path} (saved to {temp_path})")
            return base64.b64encode(screenshot).decode(), "image/png"
        finally:
            await browser.close()


class ImageAnalystAgent(BaseAgent):
    """
    Multimodal visual analyst agent using Playwright and Cerebras Gemma 4 vision.
    """

    def __init__(self, api_key: str, model_name: Optional[str] = None):
        super().__init__(api_key, model_name)
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.latest_tps = 0.0

    async def analyse(
        self,
        url: str,
        question: str,
        subtask_id: str = "task",
        progress_callback: Optional[Callable] = None
    ) -> str:
        """
        Takes a URL, captures a screenshot, and poses a question about it.
        """
        logger.info(f"ImageAnalystAgent starting analysis on: {url}")
        
        # If url is a local file, notify callback immediately
        if progress_callback:
            img_path = url if os.path.exists(url) else "temp_screenshot.png"
            progress_callback(subtask_id, "image_path", img_path)

        try:
            b64_data, mime_type = await screenshot_to_base64(url)
            # If screenshot was taken, notify callback with temp_screenshot.png
            if progress_callback and not os.path.exists(url):
                progress_callback(subtask_id, "image_path", "temp_screenshot.png")
        except Exception as e:
            logger.error(f"Playwright screenshot failed for {url}: {e}")
            return f"Error: Failed to capture screenshot of {url} due to: {e}"

        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime_type};base64,{b64_data}"
                        }
                    },
                    {
                        "type": "text",
                        "text": (
                            f"You are a multimodal research specialist. Analyse the attached screenshot of the web page {url} "
                            f"and answer this question: {question}\n"
                            f"Extract any details from charts, graphs, tables, or infographics visible in the screenshot. "
                            f"Focus only on factual findings and cite this URL: {url}"
                        )
                    }
                ]
            }
        ]

        logger.info("Sending vision completion request to Cerebras...")
        response = await self.complete(messages)
        self.total_prompt_tokens += response.prompt_tokens
        self.total_completion_tokens += response.completion_tokens
        self.latest_tps = response.tokens_per_sec

        return (
            f"### [Visual Analysis Report: {url}]\n"
            f"**Question:** {question}\n\n"
            f"{response.text}\n"
            f"*(Source: Screenshot analysis of {url} | Speed: {response.tokens_per_sec:.1f} t/s)*"
        )
