"""Public pricing page and account navigation."""
import re
from urllib.parse import unquote

import app


def test_pricing_is_public_and_uses_existing_assets(monkeypatch):
    monkeypatch.setattr(app, "engine", None)
    client = app.app.test_client()
    page = client.get("/pricing")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'href="/login"' in html and html.count('href="/register"') == 2
    assert html.count('class="product ') == 5
    assert html.count('<th scope="row">') == 22
    assert html.count("<td>No</td>") == 14
    assert "30-day Pro trial" in html
    for price in ("$24.99", "$19.99", "$39.99", "$49.99", "$4.99/month", "$49.99/year"):
        assert price in html
    for asset in set(re.findall(r'(?:src|href)="(/static/[^"]+)"', html)):
        assert client.get(unquote(asset)).status_code == 200, asset
    assert app._is_buttn_url_taken("pricing")
    home = client.get("/").data
    assert b"Products + Pricing" not in home
    assert b'href="/pricing">Products &amp; Pricing</a>' in home
    assert client.get("/generate").location == "/login"


def test_homepage_kit_destinations_and_assets(monkeypatch):
    monkeypatch.setattr(app, "engine", None)
    client = app.app.test_client()
    home = client.get("/").get_data(as_text=True)
    pricing = client.get("/pricing").get_data(as_text=True)
    for path in ("/register", "/login", "/generate", "/pricing"):
        assert f'href="{path}"' in home
    for target in ("product-classic", "product-custom", "products"):
        assert f'href="/pricing#{target}"' in home
        assert f'id="{target}"' in pricing
    for target in re.findall(r'href="#([^"]+)"', home):
        assert f'id="{target}"' in home
    assert home.count("$39.99") == home.count("$49.99") == 1
    assert home.count("Introductory price") == 2
    hero = home.split('<section class="hero tint">')[1].split('</section>')[0]
    assert "$" not in hero
    assert hero.index("hero-red-v3.webp") < hero.index("hero.webp")
    for path in re.findall(r'(?:src|href)="(/static/[^"]+)"', home):
        assert client.get(unquote(path)).status_code == 200, path


def test_home_uses_original_campaign_files(monkeypatch):
    monkeypatch.setattr(app, "engine", None)
    home = app.app.test_client().get("/").get_data(as_text=True)
    assert '/static/landing/black_button_logo.svg' in home
    for path in ("landing/hero.webp", "landing/profile.jpg", "landing/streetwear.webp", "landing/kits.webp"):
        assert f'src="/static/{path}"' in home
