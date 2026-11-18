from playwright.sync_api import sync_playwright

def test_routes():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        
        for url in [
            'http://127.0.0.1:8050/options-flow',
            'http://127.0.0.1:8050/options-flow/QQQ',
            'http://127.0.0.1:8050/options-flow/IWM',
            'http://127.0.0.1:8050/options-flow/SMH'
        ]:
            resp = page.goto(url)
            page.wait_for_timeout(2500)
            ticker_text = page.locator('#of-page-ticker').text_content()
            body_inner = page.locator('#standalone-options-flow-body').inner_html()
            table_count = page.locator('#standalone-options-flow-body table').count()
            has_ai = "Institutional Bias" in body_inner
            print(f"{url} -> status={resp.status}, ticker={ticker_text}, body_len={len(body_inner)}, tables={table_count}, has_ai={has_ai}")
        browser.close()

if __name__ == '__main__':
    test_routes()
