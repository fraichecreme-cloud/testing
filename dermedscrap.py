import asyncio
import json
import csv
import re
import argparse
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright


class FilorgaDetailScraper:
    def __init__(self, urls, output_file="filorga_products.json"):
        self.urls = urls
        self.output_file = output_file
        self.results = []

    async def init_browser(self, p):
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/119.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1920, "height": 1080},
        )
        return browser, context

    # ── Helpers ───────────────────────────────────────────────────────────────

    def clean(self, text):
        return " ".join(text.split()).strip() if text else ""

    # ── Shopify product JSON API ──────────────────────────────────────────────

    async def fetch_shopify_product_json(self, context, url):
        """
        Fetch /products/<handle>.json — Shopify's always-available product API.
        This is the most reliable source for vendor, product_type, tags, and
        barcode (from the first variant). Works even on headless storefronts.
        """
        json_url = re.sub(r'\?.*$', '', url.rstrip('/')) + '.json'
        try:
            resp = await context.request.get(json_url, timeout=15000)
            if resp.ok:
                data = await resp.json()
                product = data.get('product', {})
                barcode = ''
                if product.get('variants'):
                    barcode = product['variants'][0].get('barcode', '') or ''
                return {
                    'vendor':       product.get('vendor', ''),
                    'product_type': product.get('product_type', ''),
                    'tags':         product.get('tags', []),
                    'barcode':      barcode,
                }
        except Exception as e:
            print(f"  ⚠ Shopify JSON API unavailable for {url}: {e}")
        return {}

    # ── JSON-LD / Shopify meta ────────────────────────────────────────────────

    def extract_json_ld(self, soup):
        """
        Parse schema.org Product JSON-LD for price, SKU, currency,
        availability, and the plain-text description block that carries
        Skin type / Texture / Size / Packaging attribute lines.
        """
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
                if data.get("@type") == "Product":
                    offers = data.get("offers", [{}])
                    offer  = offers[0] if isinstance(offers, list) else offers
                    return {
                        "sku":          offer.get("sku", ""),
                        "price":        str(offer.get("price", "")),
                        "currency":     offer.get("priceCurrency", ""),
                        "availability": (
                            "InStock"
                            if "InStock" in str(offer.get("availability", ""))
                            else "OutOfStock"
                        ),
                        "_description": data.get("description", ""),
                    }
            except (json.JSONDecodeError, TypeError):
                continue
        return {}

    def extract_shopify_meta_images(self, soup):
        """
        Pull the images array from any inline script that contains
        Shopify CDN image URLs (fallback when JSON API is unavailable).
        Also tries both bare-key JS (vendor: "…") and JSON-style ("vendor":"…").
        """
        out = {"barcode": "", "vendor": "", "product_type": "", "images": []}
        patterns = {
            "barcode":      [r'"barcode"\s*:\s*"([^"]+)"', r'barcode\s*:\s*"([^"]+)"'],
            "vendor":       [r'"vendor"\s*:\s*"([^"]+)"',  r'vendor\s*:\s*"([^"]+)"'],
            "product_type": [r'"product_type"\s*:\s*"([^"]+)"', r'type\s*:\s*"([^"]+)"'],
        }
        for script in soup.find_all("script"):
            txt = script.string or ""
            if not txt:
                continue
            # images block (only from theme.product-style scripts)
            if "theme.product" in txt or "cdn/shop/files" in txt:
                imgs_match = re.search(r'\bimages\s*:\s*\[([^\]]+)\]', txt, re.DOTALL)
                if imgs_match and not out["images"]:
                    raw_block = imgs_match.group(1)
                    raw_urls  = re.findall(r'"((?:\\/\\/|//)[^"]+)"', raw_block)
                    seen = set()
                    for raw in raw_urls:
                        url  = raw.replace("\\/", "/").split("?")[0]
                        full = "https:" + url if url.startswith("//") else url
                        if full not in seen:
                            seen.add(full)
                            out["images"].append(full)

            # vendor / product_type / barcode — try both quote styles
            for key, pats in patterns.items():
                if not out[key]:
                    for pat in pats:
                        m = re.search(pat, txt)
                        if m:
                            out[key] = m.group(1)
                            break
        return out

    # ── Header (name, subtitle, description attributes) ───────────────────────

    def extract_header(self, soup, ld_description=""):
        """
        Extracts product name (h1), subtitle/type (h2), and the
        structured attribute lines from the JSON-LD description field
        (Skin type, Texture, Size, Packaging).
        """
        out = {
            "name":      "",
            "subtitle":  "",
            "skin_type": "",
            "texture":   "",
            "size":      "",
            "packaging": "",
        }

        h1 = soup.find("h1")
        h2 = soup.find("h2")
        if h1: out["name"]     = self.clean(h1.get_text())
        if h2: out["subtitle"] = self.clean(h2.get_text())

        # Parse attribute lines from JSON-LD description (server-side rendered)
        for line in ld_description.split("\n"):
            line = self.clean(line)
            ll   = line.lower()
            if ll.startswith("skin type:"):
                out["skin_type"] = line.split(":", 1)[1].strip()
            elif ll.startswith("texture:"):
                out["texture"] = line.split(":", 1)[1].strip()
            elif ll.startswith("size:"):
                out["size"] = line.split(":", 1)[1].strip()
            elif ll.startswith("packaging:"):
                out["packaging"] = line.split(":", 1)[1].strip()

        return out

    # ── Tab panels ────────────────────────────────────────────────────────────

    def extract_tab_text(self, soup, panel_id):
        """Return cleaned text from a tab panel by its id attribute."""
        panel = soup.find("div", id=panel_id)
        if not panel:
            return ""
        return self.clean(panel.get_text(separator=" "))

    def extract_description_tab(self, soup):
        """
        tabpanel-0 contains labelled paragraph sections:
          /Formula …
          /Skin Type …
          /Texture …
          /+ product …
        The first unlabelled paragraph is the overview.
        """
        out = {
            "overview":   "",
            "formula":    "",
            "skin_type":  "",
            "texture":    "",
            "extra_info": "",
        }
        panel = soup.find("div", id="tabpanel-0")
        if not panel:
            return out

        SECTION_MAP = {
            "/formula":   "formula",
            "/skin type": "skin_type",
            "/texture":   "texture",
            "/+ product": "extra_info",
        }

        for p in panel.find_all("p"):
            # Use separator so <br> becomes a space rather than joining words
            raw = p.get_text(separator=" ")
            txt = self.clean(raw)
            if not txt:
                continue
            matched = False
            for prefix, key in SECTION_MAP.items():
                if txt.lower().startswith(prefix):
                    out[key] = self.clean(txt[len(prefix):].lstrip(": "))
                    matched = True
                    break
            if not matched and not out["overview"]:
                out["overview"] = txt

        return out

    def extract_how_to_use_tab(self, soup):
        """tabpanel-1: application instructions."""
        panel = soup.find("div", id="tabpanel-1")
        if not panel:
            return ""
        return self.clean(panel.get_text(separator=" "))

    def extract_results_tab(self, soup):
        """tabpanel-2: a heading + bullet benefit lines."""
        panel = soup.find("div", id="tabpanel-2")
        if not panel:
            return {"header": "", "benefits": []}
        ps = [
            self.clean(p.get_text(separator=" "))
            for p in panel.find_all("p")
            if p.get_text(strip=True)
        ]
        header   = ps[0] if ps else ""
        benefits = ps[1:] if len(ps) > 1 else []
        return {"header": header, "benefits": benefits}

    # ── Active ingredients ────────────────────────────────────────────────────

    def extract_active_ingredients(self, soup):
        """
        tabpanel-3 holds a swiper-container with one swiper-slide per ingredient.
        Each slide has an img, h5 name and p description.
        Returns [{"name","description","image"}, …]
        """
        panel = soup.find("div", id="tabpanel-3")
        if not panel:
            return []

        items = []
        seen_names = set()

        # Primary: look for swiper-slide custom elements
        slides = panel.find_all("swiper-slide")

        # Fallback: if parser collapsed custom elements, look for the inner div pattern
        if not slides:
            slides = panel.find_all(
                "div",
                class_=lambda c: c and "max-w-" in " ".join(c if isinstance(c, list) else [c])
            )

        for slide in slides:
            h5  = slide.find("h5")
            p   = slide.find("p")
            img = slide.find("img")
            name = self.clean(h5.get_text()) if h5 else ""
            desc = self.clean(p.get_text(separator=" ")) if p else ""
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            src = img.get("src", "") if img else ""
            if src.startswith("//"):
                src = "https:" + src
            items.append({"name": name, "description": desc, "image": src})
        return items

    # ── INCI ──────────────────────────────────────────────────────────────────

    def extract_inci(self, soup):
        """
        The full INCI list lives in a div[data-v-a1bdf0ab] inside tabpanel-3.
        It starts hidden (display:none) and is revealed by 'See all ingredients'.
        After Playwright clicks the button the content is present in the DOM.
        Returns {"note": "…disclaimer…", "inci": "AQUA (WATER)…"}
        """
        # Primary: Vue-scoped attribute
        inci_div = soup.find("div", attrs={"data-v-a1bdf0ab": True})

        # Fallback: find the div that contains the INCI keyword
        if not inci_div:
            for div in soup.find_all("div"):
                txt = div.get_text()
                if "AQUA" in txt and "INGREDIENTS" in txt:
                    inci_div = div
                    break

        if not inci_div:
            return {"note": "", "inci": ""}

        ps = [
            self.clean(p.get_text(separator=" "))
            for p in inci_div.find_all("p")
            if p.get_text(strip=True)
        ]

        # The first <p> is the disclaimer note; the second is the INCI string
        note = ps[0] if ps else ""
        inci = " ".join(ps[1:]) if len(ps) > 1 else ""

        # Strip the "INGREDIENTS :" prefix if present
        inci = re.sub(r'^INGREDIENTS\s*:\s*', '', inci).strip()
        return {"note": note, "inci": inci}

    # ── Gallery images ────────────────────────────────────────────────────────

    def extract_gallery(self, soup):
        """
        Collect unique PDP product images from Filorga's CDN.
        PDP shots always contain '-pdp-' in the filename.
        """
        seen   = set()
        images = []
        for img in soup.find_all("img"):
            src = img.get("src", "")
            if not src:
                continue
            if src.startswith("//"):
                src = "https:" + src
            base = src.split("?")[0]
            if (
                ("filorga.com" in base or "cdn/shop/files" in base)
                and "-pdp-" in base
                and base not in seen
            ):
                seen.add(base)
                images.append(base)
        return images

    # ── Related products ──────────────────────────────────────────────────────

    def extract_related_products(self, soup):
        """
        'Vous aimerez aussi' / 'You may also like' section.
        Each swiper-slide has an img, h3 name, and anchor link.
        """
        # Look for the section heading
        also_heading = None
        for tag in soup.find_all(["h2", "h3"]):
            txt = tag.get_text(strip=True).lower()
            if "aimerez" in txt or "also like" in txt or "you may" in txt:
                also_heading = tag
                break
        if not also_heading:
            return []

        # Walk up to find the parent section containing swiper-slides
        container = also_heading
        slides = []
        for _ in range(10):
            container = container.find_parent()
            if container is None:
                break
            slides = container.find_all("swiper-slide")
            if slides:
                break

        items = []
        seen  = set()
        for slide in slides:
            h3  = slide.find("h3")
            img = slide.find("img")
            a   = slide.find("a", href=lambda h: h and h not in ("#", None))
            if not h3:
                continue
            name = self.clean(h3.get_text())
            if not name or name in seen:
                continue
            seen.add(name)
            src = img.get("src", "") if img else ""
            if src.startswith("//"):
                src = "https:" + src
            items.append({
                "name":  name,
                "url":   a["href"] if a else "",
                "image": src,
            })
        return items

    # ── Main scrape ───────────────────────────────────────────────────────────

    async def scrape_page(self, context, url):
        page = await context.new_page()
        print(f"Scraping: {url}")
        try:
            # ── 1. Navigate and wait for full network quiet ────────────────
            # Vue.js hydration happens after DOMContentLoaded, so we need
            # 'load' + networkidle to ensure all tab panels are populated.
            await page.goto(url, wait_until="load", timeout=60000)
            try:
                await page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass  # proceed even if networkidle times out

            # ── 2. Dismiss cookie / consent banner ────────────────────────
            try:
                btn = page.locator(
                    "button:has-text('Accept'), button:has-text('Accepter'), "
                    "#onetrust-accept-btn-handler, .cookie-accept"
                )
                if await btn.count() > 0:
                    await btn.first.click()
                    await asyncio.sleep(0.8)
            except Exception:
                pass

            # ── 3. Ensure page root is rendered ───────────────────────────
            try:
                await page.wait_for_selector("h1", state="visible", timeout=20000)
            except Exception:
                pass

            # ── 4. Click every tab so Vue renders hidden panels ───────────
            # Vue lazy-renders tab content on first activation; clicking each
            # tab ensures tabpanel-0 through tabpanel-3 are fully populated.
            for tab_name in ["Description", "How to use", "Results", "Ingredients"]:
                try:
                    tab_btn = page.locator(f'button[role="tab"]:has-text("{tab_name}")')
                    if await tab_btn.count() > 0:
                        await tab_btn.first.click()
                        await asyncio.sleep(0.4)
                except Exception:
                    pass

            # ── 5. Expand the INCI accordion ──────────────────────────────
            # 'See all ingredients' reveals the hidden INCI div
            try:
                see_all = page.locator(
                    'button:has-text("See all ingredients"), '
                    'button:has-text("Voir tous les ingrédients")'
                )
                if await see_all.count() > 0:
                    await see_all.first.click()
                    await asyncio.sleep(0.5)
            except Exception:
                pass

            # Allow any post-click rendering to settle
            await asyncio.sleep(1)

            # ── 6. Snapshot the fully hydrated DOM ────────────────────────
            content = await page.content()
            # lxml handles custom elements (swiper-slide, swiper-container)
            # more robustly than the default html.parser
            try:
                soup = BeautifulSoup(content, "lxml")
            except Exception:
                soup = BeautifulSoup(content, "html.parser")

            # ── 7. Fetch Shopify product JSON API (vendor, product_type) ──
            # /products/<handle>.json is always available on Shopify stores
            # and is the only reliable source for vendor & product_type.
            shopify_json = await self.fetch_shopify_product_json(context, url)

            # ── 8. Parse all fields ───────────────────────────────────────
            ld = self.extract_json_ld(soup)
            ld_description = ld.pop("_description", "")

            header = self.extract_header(soup, ld_description)
            desc   = self.extract_description_tab(soup)
            how    = self.extract_how_to_use_tab(soup)
            res    = self.extract_results_tab(soup)
            ingr   = self.extract_active_ingredients(soup)
            inci   = self.extract_inci(soup)
            meta   = self.extract_shopify_meta_images(soup)
            related = self.extract_related_products(soup)
            gallery = self.extract_gallery(soup)

            og_img = soup.find("meta", property="og:image")
            primary_image = og_img["content"].split("?")[0] if og_img and og_img.get("content") else ""

            product_data = {
                # ── Identity ───────────────────────────────────────────────
                "url":          url,
                "name":         header["name"],
                "subtitle":     header["subtitle"],
                "sku":          ld.get("sku", ""),
                "barcode":      shopify_json.get("barcode") or meta["barcode"],
                "vendor":       shopify_json.get("vendor")  or meta["vendor"],
                "product_type": shopify_json.get("product_type") or meta["product_type"],
                "tags":         shopify_json.get("tags", []),

                # ── Attributes ─────────────────────────────────────────────
                # Prefer the richer tab text; fall back to JSON-LD description values
                "skin_type": desc["skin_type"]  or header["skin_type"],
                "texture":   desc["texture"]    or header["texture"],
                "size":      header["size"],
                "packaging": header["packaging"],

                # ── Pricing ────────────────────────────────────────────────
                "price":        ld.get("price", ""),
                "currency":     ld.get("currency", ""),
                "availability": ld.get("availability", ""),

                # ── Description tab ────────────────────────────────────────
                "overview":   desc["overview"],
                "formula":    desc["formula"],
                "extra_info": desc["extra_info"],   # e.g. "91% natural origin"

                # ── How to use tab ─────────────────────────────────────────
                "how_to_use": how,

                # ── Results tab ────────────────────────────────────────────
                "results_header":   res["header"],
                "results_benefits": res["benefits"],

                # ── Ingredients tab ────────────────────────────────────────
                "active_ingredients": ingr,          # [{"name","description","image"}]
                "inci":               inci["inci"],
                "inci_note":          inci["note"],

                # ── Media ──────────────────────────────────────────────────
                "image_url":      primary_image,
                "gallery_images": gallery,

                # ── Related products ───────────────────────────────────────
                "related_products": related,         # [{"name","url","image"}]
            }

            return product_data

        except Exception as e:
            print(f"  ✗ Failed to scrape {url}: {e}")
            return None
        finally:
            await page.close()

    # ── Run ───────────────────────────────────────────────────────────────────

    async def run(self):
        async with async_playwright() as p:
            browser, context = await self.init_browser(p)
            for url in self.urls:
                url = url.strip()
                if not url:
                    continue
                data = await self.scrape_page(context, url)
                if data:
                    self.results.append(data)
                    print(f"  ✓ Scraped: {data['name'] or url}")
                await asyncio.sleep(2)
            await browser.close()
        self.save_data()

    # ── Save ──────────────────────────────────────────────────────────────────

    def save_data(self):
        if not self.results:
            print("No data collected.")
            return

        with open(self.output_file, "w", encoding="utf-8") as f:
            json.dump(self.results, f, ensure_ascii=False, indent=4)
        print(f"\nJSON saved → {self.output_file}")

        csv_file = self.output_file.replace(".json", ".csv")

        def flatten(row):
            r = {}
            for k, v in row.items():
                if k == "active_ingredients":
                    r[k] = " | ".join(f"{i['name']}: {i['description']}" for i in v)
                elif k == "related_products":
                    r[k] = " | ".join(i["name"] for i in v)
                elif k in ("results_benefits", "gallery_images", "tags"):
                    r[k] = " | ".join(v) if isinstance(v, list) else v
                else:
                    r[k] = v
            return r

        flat_rows = [flatten(row) for row in self.results]
        with open(csv_file, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=flat_rows[0].keys())
            writer.writeheader()
            writer.writerows(flat_rows)
        print(f"CSV  saved → {csv_file}")


# ── URL file loader ────────────────────────────────────────────────────────────

def load_urls_from_file(file_path):
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        return [u.strip() for u in content.replace(",", "\n").splitlines() if u.strip()]
    except Exception as e:
        print(f"Error reading file {file_path}: {e}")
        return []


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Filorga Product Detail Scraper (Shopify / Vue.js)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Single URL
  python dermedscrap.py --urls https://int.filorga.com/products/skin-unify

  # Multiple URLs
  python dermedscrap.py --urls https://int.filorga.com/products/skin-unify https://int.filorga.com/products/time-filler

  # From a file (one per line or comma-separated)
  python dermedscrap.py --file urls.txt

  # Custom output file
  python dermedscrap.py --urls https://int.filorga.com/products/... --output results.json
        """,
    )
    parser.add_argument("--urls",   nargs="+", metavar="URL",  help="One or more product page URLs")
    parser.add_argument("--file",   metavar="FILE", help="File with URLs (one per line or comma-separated)")
    parser.add_argument("--output", default="filorga_products.json", metavar="FILE",
                        help="Output JSON filename (default: filorga_products.json)")
    args = parser.parse_args()

    urls = []
    if args.file:
        urls = load_urls_from_file(args.file)
        print(f"Loaded {len(urls)} URL(s) from {args.file}")
    elif args.urls:
        urls = args.urls
    else:
        urls = ["https://int.filorga.com/products/skin-unify"]
        print("No URLs provided — running with built-in demo URL.")

    if not urls:
        print("No URLs to scrape. Exiting.")
    else:
        scraper = FilorgaDetailScraper(urls, output_file=args.output)
        asyncio.run(scraper.run())