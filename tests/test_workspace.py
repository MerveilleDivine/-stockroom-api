import os
import socket
import threading
import time

import pytest
import uvicorn

from stockroom.api import create_app
from stockroom.auth import create_user


def test_workspace_assets_and_csp(anonymous):
    page = anonymous.get('/')
    assert page.status_code == 200
    assert "script-src 'self'" in page.headers['Content-Security-Policy']
    assert "frame-ancestors 'none'" in page.headers['Content-Security-Policy']
    assert page.headers['Cache-Control'] == 'no-store'
    for path in ['/assets/style.css', '/assets/app.js', '/assets/requests.js']:
        assert anonymous.get(path).status_code == 200
    assert anonymous.get('/assets/index.html').status_code == 404
    assert anonymous.get('/products').status_code == 401
    assert anonymous.get('/orders').status_code == 401


def test_catalog_cursor_and_order_isolation(client, database):
    for sku in ['A', 'B', 'C']:
        assert client.post('/products', json={'sku':sku,'name':sku,'stock':10}).status_code == 201
    assert [p['sku'] for p in client.get('/products?limit=2').json()] == ['A','B']
    assert [p['sku'] for p in client.get('/products?after=B&limit=2').json()] == ['C']
    assert client.get('/products?limit=51').status_code == 422
    order = client.post('/orders', json={'sku':'A','quantity':1}, headers={'Idempotency-Key':'admin-order'}).json()
    assert [o['id'] for o in client.get('/orders').json()] == [order['id']]
    with database() as db:
        create_user(db, 'customer@example.com', 'test-password-long')
    token = client.post('/auth/login', json={'email':'customer@example.com','password':'test-password-long'}).json()['access_token']
    headers = {'Authorization':f'Bearer {token}'}
    assert client.get('/orders', headers=headers).json() == []
    assert client.get('/orders/'+order['id'], headers=headers).status_code == 404
    assert client.get('/orders?limit=21', headers=headers).status_code == 422


@pytest.fixture
def browser_server(database_url, database):
    with database() as db:
        create_user(db, 'customer@example.com', 'test-password-long')
        create_user(db, 'other@example.com', 'test-password-long')
    sock = socket.socket(); sock.bind(('127.0.0.1',0)); sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(database_url, demo_enabled=True), log_level='error', access_log=False))
    thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.025)
        assert server.started
        yield f'http://127.0.0.1:{port}'
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive()


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('STOCKROOM_BROWSER_TESTS') != '1', reason='opt-in browser suite')
def test_browser_admin_customer_workflow(browser_server):
    from playwright.sync_api import sync_playwright, expect
    with sync_playwright() as pw:
        path = os.getenv('STOCKROOM_CHROMIUM_PATH')
        browser = pw.chromium.launch(**({'executable_path':path} if path else {}))
        try:
            page = browser.new_page(viewport={'width':390,'height':844})
            page_errors = []
            page.on('pageerror', lambda error: page_errors.append(str(error)))
            page.goto(browser_server)

            def sign_in(email):
                page.locator('#login [name=email]').fill(email)
                page.locator('#login [name=password]').fill('test-password-long')
                page.locator('#login button').click()
                expect(page.locator('#workspace')).to_be_visible()
                expect(page.locator('#catalog-count')).to_contain_text('products')
                expect(page.locator('body')).not_to_have_attribute('aria-busy','true')

            def sign_out():
                page.locator('#logout').click()
                expect(page.locator('#signin')).to_be_visible()
                expect(page.locator('body')).not_to_have_attribute('aria-busy','true')

            sign_in('admin@example.com')
            expect(page.locator('#admin-nav')).to_be_visible()
            page.locator('#new-product').click()
            expect(page.locator('#create [name=sku]')).to_be_focused()
            expect(page.locator('#admin')).to_be_visible()
            for sku, name in [('A','Cable'),('B','<img src=x onerror=alert(1)>')]:
                page.locator('#create [name=sku]').fill(sku)
                page.locator('#create [name=name]').fill(name)
                page.locator('#create [name=stock]').fill('5')
                page.locator('#create button').click()
                expect(page.locator('body')).not_to_have_attribute('aria-busy','true')
                expect(page.locator('#notice')).to_have_text('Product created.')
                page.locator('[data-view="inventory"]').click()
                expect(page.locator('#catalog')).to_contain_text(name)
                page.locator('#admin-nav').click()
            assert page.locator('#catalog img').count() == 0
            page.locator('#restock [name=sku]').fill('A')
            page.locator('#restock [name=quantity]').fill('2')
            page.locator('#restock button').click()
            expect(page.locator('#notice')).to_have_text('Stock replenished.')
            expect(page.locator('body')).not_to_have_attribute('aria-busy','true')
            page.locator('#history [name=sku]').fill('A')
            page.locator('#history button').click()
            expect(page.locator('#movements')).to_contain_text('restock')
            expect(page.locator('body')).not_to_have_attribute('aria-busy','true')
            sign_out()
            sign_in('customer@example.com')
            expect(page.locator('#admin')).to_be_hidden()
            expect(page.locator('#admin-nav')).to_be_hidden()
            expect(page.locator('#new-product')).to_be_hidden()
            for sku in ['A','B']:
                qty = page.get_by_role('spinbutton', name=f'Quantity for {sku}')
                qty.fill('2')
                qty.locator('xpath=../..').get_by_role('button',name='Add').click()
                expect(page.locator('#cart')).to_contain_text(f'{sku} × 2')
            expect(page.locator('#cart-units')).to_have_text('4')
            # Lose a committed response, then verify the UI retries with the same key.
            keys = []
            def lose_response(route):
                if route.request.method != 'POST':
                    route.continue_(); return
                keys.append(route.request.headers['idempotency-key'])
                if len(keys) == 1:
                    response = route.fetch()
                    assert response.status == 201
                    route.abort()
                else:
                    route.continue_()
            page.route('**/orders', lose_response)
            page.locator('#reserve').click()
            expect(page.locator('#reserve')).to_have_text('Retry reservation')
            expect(page.locator('body')).not_to_have_attribute('aria-busy','true')
            page.reload()
            sign_in('customer@example.com')
            expect(page.locator('#reserve')).to_have_text('Retry reservation')
            page.locator('#reserve').click()
            expect(page.locator('#order-detail')).to_contain_text('Reserved')
            expect(page.locator('body')).not_to_have_attribute('aria-busy','true')
            assert len(keys) == 2 and keys[0] == keys[1]
            order_id = page.locator('#order-detail article p').first.inner_text()
            assert page.locator('#orders article').count() == 1
            page.locator('#order-detail').get_by_role('button',name='Cancel reservation').click()
            expect(page.locator('#order-detail')).to_contain_text('Cancelled')
            expect(page.locator('body')).not_to_have_attribute('aria-busy','true')
            sign_out()
            sign_in('other@example.com')
            page.locator('[data-view="reservations"]').click()
            page.locator('#lookup [name=id]').fill(order_id)
            page.locator('#lookup button').click()
            expect(page.locator('#notice')).to_have_text('Reservation not found.')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert page.evaluate('localStorage.length + sessionStorage.length') == 0
            assert not page_errors
        finally:
            browser.close()


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('STOCKROOM_BROWSER_TESTS') != '1', reason='opt-in browser suite')
def test_demo_workspace_theme_and_responsive_layout(browser_server):
    from playwright.sync_api import sync_playwright, expect
    with sync_playwright() as pw:
        path = os.getenv('STOCKROOM_CHROMIUM_PATH')
        browser = pw.chromium.launch(**({'executable_path':path} if path else {}))
        try:
            page = browser.new_page(viewport={'width':1280,'height':800}, color_scheme='light')
            page_errors = []
            page.on('pageerror', lambda error: page_errors.append(str(error)))
            page.goto(browser_server + '/demo')
            expect(page.locator('#review-start')).to_have_text('Launch demo')
            page.locator('#review-start').click()
            expect(page.locator('#catalog')).to_contain_text('USB-C cable')
            expect(page.locator('body')).not_to_have_attribute('aria-busy','true')
            assert page.evaluate('getComputedStyle(document.documentElement).getPropertyValue("--canvas").trim()') == '#ffffff'
            page.emulate_media(color_scheme='dark')
            assert page.evaluate('getComputedStyle(document.documentElement).getPropertyValue("--canvas").trim()') == '#0d1117'
            for width in [1280, 390, 320]:
                page.set_viewport_size({'width':width,'height':844})
                for view in ['inventory', 'reservations', 'administration']:
                    page.locator(f'[data-view="{view}"]').click()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width, view)
            page.locator('#logout').click()
            expect(page.locator('#review-start')).to_be_visible()
            assert not page_errors
        finally:
            browser.close()
