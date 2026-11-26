from src.extractor import extract_homepage_text


def test_extract_homepage_text_ignores_navigation_and_scripts() -> None:
    html = """
    <html><head><title>Acme AI</title><script>ignore()</script></head>
    <body><nav>Menu</nav><main><h1>Automate operations</h1><p>We build useful tools.</p></main>
    <footer>Copyright</footer></body></html>
    """

    text = extract_homepage_text(html)

    assert "Acme AI" in text
    assert "Automate operations" in text
    assert "We build useful tools." in text
    assert "Menu" not in text
    assert "ignore" not in text
