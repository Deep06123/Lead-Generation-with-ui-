import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.extractor import _clean_html_with_beautifulsoup
from src.models import HomepageContent


class WebsiteClient:
    def __init__(self, timeout: float, user_agent: str) -> None:
        self.client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent},
        )

    def close(self) -> None:
        self.client.close()

    @retry(
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        reraise=True,
    )
    def fetch(self, url: str) -> HomepageContent:
        response = self.client.get(url)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if "html" not in content_type.lower():
            raise ValueError(f"Homepage returned unsupported content type: {content_type}")

        from src.extractor import extract_homepage_text

        text = extract_homepage_text(response.text)
        if not text:
            text = _clean_html_with_beautifulsoup(response.text)
        if not text:
            raise ValueError("Homepage contained no meaningful text")
        return HomepageContent(url=str(response.url), text=text)

    def __enter__(self) -> "WebsiteClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()