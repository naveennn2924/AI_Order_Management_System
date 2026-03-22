"""
Menu RAG Engine — Rooh Gastronomy
-----------------------------------
Embeds the real menu into ChromaDB for AI-powered Q&A
in the Telegram bot and menu assistant.
"""

import os, re
import chromadb
from chromadb.utils import embedding_functions

_client = None
_collection = None

# ── REAL ROOH GASTRONOMY MENU (from menu_card_rooh.pdf) ──────────────────────
REAL_MENU = """
ROOH GASTRONOMY — Modern Indian Dining
Prager Strasse 16, 91217 Hersbruck, Germany
Phone: +49 9151 8166770 | +49 15208731834
Email: info@rooh-gastronomy.com | samraggnee@rooh-gastronomy.com
Website: www.rooh-gastronomy.com
Established 2025

At Rooh, we celebrate the harmony of cultures and cuisines. Our menu blends the vibrant spices
and traditions of India with the refined techniques and ingredients of Europe, creating a culinary
experience that is both familiar and surprising. Every dish is crafted with care, using seasonal
produce, sustainable ingredients, and a passion for storytelling through flavor.

Allergen codes: S=Soy, D=Dairy, G=Gluten, N=Nuts, SF=Shellfish/Fish

=== SALADS ===

Tandoori Chicken Burrata Salad (D, N) — €12
Tandoori chicken with Burrata, basil oil, baby spinach, cherry tomatoes, toasted seeds and lemon kasundi.
Allergens: Dairy, Nuts

Tandoori Prawn Cheese Cake (SF, D, N) — €13
Tandoori-spiced prawn mousse on a crisp spinach arugula crust.
Allergens: Shellfish, Dairy, Nuts

The Indian Caprese (D, N) — €13
Tropical Caprese with mango, avocado, mozzarella, and a curry leaf infused basil dressing.
Allergens: Dairy, Nuts. Vegetarian.

The Maharaja Caesar (D, G, N) — €12
Indian-style Caesar with malai tikka chicken, spiced yogurt Parmesan dressing, and masala crumbs.
Allergens: Dairy, Gluten, Nuts

=== APPETIZERS / STARTERS ===

Tandoori Chicken (D, S) — €10
Smoky tandoori chicken served with a zesty garlic-herb aioli.
Allergens: Dairy, Soy

Amritsari Ale (SF, G, S) — €11
Crispy Amritsari-style fish in a local beer batter, served with lemon dill mayo.
Allergens: Shellfish/Fish, Gluten, Soy

Soul Sphere (D, N, G) — €13
Masala khichdi arancini stuffed with paneer, served with smoky romesco and basil oil.
Allergens: Dairy, Nuts, Gluten. Vegetarian.

Tikka Verde (D, N) — €12
Creamy chicken malai tikka served with a fresh herb sauce.
Allergens: Dairy, Nuts

Nawabi Ember (D, G, N) — €10
Soft mushroom galouti kebabs with mint chutney and tangy pickled lachaa onions.
Allergens: Dairy, Gluten, Nuts. Vegetarian.

Silk & Crunch (D, G, N) — €11
Crunchy-on-the-outside, silky-on-the-inside yoghurt kebabs served with Indian green pesto and finished with a sweet glaze.
Allergens: Dairy, Gluten, Nuts. Vegetarian.

Herbivore Shrimp (SF, D) — €11
Herb-marinated shrimp with zesty lemon-dill emulsion and saffron chili oil.
Allergens: Shellfish, Dairy

Tang & Tender (G) — €11
Spiced lamb cutlet with pineapple kasundi and pickled lachaa onions.
Allergens: Gluten

=== MODERN INDIAN MAINS ===

Sea & Spice (SF, D) — €22
Curry leaf-cured seabass with coconut sauce, sautéed spinach, and herring caviar.
Allergens: Shellfish/Fish, Dairy

Schnitzel à la Makhani (D, N, G) — €20
Crispy chicken schnitzel with makhani sauce, basil pesto, mozzarella, and mustard potatoes.
Allergens: Dairy, Nuts, Gluten

Ivory Paneer with Spinach Rice (D) — €18
Soft paneer infused with subtle Indian spices, finished in a smooth ivory cream sauce and served with spinach rice.
Allergens: Dairy. Vegetarian.

Caulifleur (N) — €25
Achari-spiced cauliflower steak with tofu bhurji, creamy mashed potatoes, and fennel-dill oil.
Allergens: Nuts. Vegan.

The Velvet Rack (D, N) — €23
Herb-crusted lamb rack with creamy korma sauce and creamy mashed potatoes.
Allergens: Dairy, Nuts

Kofta al Dente (D, N, G) — €23
Malai kofta-inspired ravioli filled with paneer, nuts and khoya, served in a rich saffron cashew cream sauce.
Allergens: Dairy, Nuts, Gluten. Vegetarian.

Kashmiri Goulash (D, G) — €23
Slow-cooked Kashmiri-spiced lamb goulash served with buttery potato knödel.
Allergens: Dairy, Gluten

Chicken Ghee Roast Pie (D, G) — €22
Golden pastry wrapped around bold Mangalore chicken ghee roast.
Allergens: Dairy, Gluten

=== INDIAN TRADITIONAL MAINS ===

Butter Chicken (D) — €15
Tender tandoori chicken simmered in a rich, spiced tomato and cream sauce with a hint of kasuri methi.
Allergens: Dairy

Mutton Rezala (D, N) — €17
Slow-cooked mutton in a fragrant, spiced gravy with aromatic Indian whole spices, finished with a touch of cream.
Allergens: Dairy, Nuts

Prawn Gassi (SF, D) — €16
Succulent prawns cooked in a rich, spiced coconut-tomato gravy with aromatic Indian spices.
Allergens: Shellfish, Dairy

Vegetable Poriyal — €13
A lightly sautéed medley of seasonal green vegetables tempered with mustard seeds, curry leaves, and coconut for a fragrant South Indian flavour.
Vegan. Gluten-free.

Dal Makhani (D) — €12
Slow-cooked black lentils and kidney beans in a rich, spiced tomato, butter, and cream gravy.
Allergens: Dairy. Vegetarian.

Paneer Butter Masala (D, N) — €14
Soft paneer cubes simmered in a creamy, spiced tomato and butter sauce.
Allergens: Dairy, Nuts. Vegetarian.

Palak Paneer (D, N) — €14
Tender paneer simmered in a smooth, mildly spiced spinach sauce.
Allergens: Dairy, Nuts. Vegetarian.

=== ROOH SIGNATURE BIRYANIS === (All served with a portion of Raita)

Biryani 1856 (D, N, G) — €22
A fragrant dum biryani blending Awadhi elegance with Kolkata's signature charm.
Allergens: Dairy, Nuts, Gluten

Coastal Spiced Dum Biryani (D, N, G, SF) — €25
A vibrant dum biryani marrying Chettinad heat with Mangalorean coastal flavours.
Allergens: Dairy, Nuts, Gluten, Shellfish

Nizam-e-Awadh Dum Biryani (D, N, G) — €24
Hyderabadi spice meets Awadhi grace in this slow-cooked lamb dum biryani.
Allergens: Dairy, Nuts, Gluten

Malai Dum Kofta Biryani (D, N, G) — €22
Hyderabadi dum biryani infused with the richness of creamy malai koftas.
Allergens: Dairy, Nuts, Gluten. Vegetarian.

=== KIDS MENU === (All items come with a scoop of Vanilla or Chocolate ice cream)

Chicken Nuggets and Chips (G) — €9
Crispy chicken bites served with fries.
Allergens: Gluten

Cheese Naan Bites (D, G) — €10
Warm, soft naan filled with melted cheese and served with a mild dip.
Allergens: Dairy, Gluten. Vegetarian.

Butter Chicken with Steamed Basmati Rice (D, N) — €14
Tender chicken in creamy spiced tomato sauce with steamed rice.
Allergens: Dairy, Nuts

Lamb Korma with Steamed Basmati Rice — €14
Rich and creamy lamb curry served with steamed rice.

=== BREADS & RICE ===

Garlic Naan (D, G) — €3
Soft leavened bread brushed with garlic butter.
Allergens: Dairy, Gluten. Vegetarian.

Butter Naan (D, G) — €3
Classic tandoor-baked naan glazed with butter.
Allergens: Dairy, Gluten. Vegetarian.

Tandoori Roti (G) — €3
Whole wheat flatbread cooked in the tandoor.
Allergens: Gluten. Vegetarian.

Lemon Rice — €5
Zesty basmati rice tempered with mustard seeds, curry leaves, lemon.
Vegan. Gluten-free.

Coconut Rice (D) — €5
Fragrant basmati rice tossed with coconut, curry leaves and ghee.
Allergens: Dairy. Vegetarian.

Steamed Basmati Rice — €3.50
Simple, fluffy steamed basmati rice.
Vegan. Gluten-free.

=== DESSERTS ===

Madras Brûlée (D, N, G) — €12
South Indian filter coffee crème brûlée with orange-almond tuile and spiced rum gel.
Allergens: Dairy, Nuts, Gluten

Kesar Tiramisu (D, N, G) — €12
Rasmalai-inspired tiramisu with saffron, rose, mascarpone cream, and chopped pistachios and almonds.
Allergens: Dairy, Nuts, Gluten

Malai and Cardamom Kulfi (D, N) — €7
Slow-set Indian malai ice cream with cardamom warmth, saffron honey drizzle, and pistachio crumble.
Allergens: Dairy, Nuts. Vegetarian.

Phirni Tart (D, N, G) — €12
Rose and pistachio phirni in a delicate tart shell, garnished with nuts and rose petals.
Allergens: Dairy, Nuts, Gluten. Vegetarian.

Chocolate Samosa (D, G) — €10
Crispy pastry filled with rich chocolate ganache, served warm with a berry compote and a Malibu-infused crème.
Allergens: Dairy, Gluten. Vegetarian.

=== DIETARY SUMMARY ===
Vegetarian options: The Indian Caprese, Soul Sphere, Nawabi Ember, Silk & Crunch, Ivory Paneer,
Caulifleur, Kofta al Dente, Dal Makhani, Paneer Butter Masala, Palak Paneer, Malai Dum Kofta Biryani,
Cheese Naan Bites, all breads, all rice dishes, Madras Brûlée, Kesar Tiramisu, Malai and Cardamom Kulfi,
Phirni Tart, Chocolate Samosa.

Vegan options: Caulifleur (Nuts), Vegetable Poriyal, Lemon Rice, Steamed Basmati Rice.

Gluten-free options available: Butter Chicken, Prawn Gassi, Dal Makhani, Paneer Butter Masala,
Palak Paneer, Vegetable Poriyal, Steamed Basmati Rice, Lemon Rice, Malai and Cardamom Kulfi.
(Always inform staff of allergies — cross-contamination possible in kitchen.)

=== PRICING SUMMARY ===
Salads: €12–€13
Appetizers/Starters: €10–€13
Modern Mains: €18–€25
Traditional Mains: €12–€17
Biryanis: €22–€25
Kids Menu: €9–€14
Breads: €3
Rice: €3–€5
Desserts: €7–€12

=== RESTAURANT INFO ===
Address: Prager Strasse 16, 91217 Hersbruck, Germany
Phone: +49 9151 8166770
Mobile: +49 15208731834
Email: info@rooh-gastronomy.com
Website: www.rooh-gastronomy.com
Instagram: available on website
Established: 2025
Cuisine: Modern Indian Dining — Indian traditions meets European techniques
"""


def get_collection():
    global _client, _collection
    if _collection is not None:
        return _collection

    _client = chromadb.Client()

    try:
        from chromadb.utils import embedding_functions
        ef = embedding_functions.OpenAIEmbeddingFunction(
            api_key=os.getenv("OPENAI_API_KEY"),
            model_name="text-embedding-3-small"
        )
        _collection = _client.get_or_create_collection(
            name="rooh_menu", embedding_function=ef
        )
    except Exception:
        # Fallback: no embeddings (keyword search only)
        _collection = _client.get_or_create_collection(name="rooh_menu")

    if _collection.count() == 0:
        _ingest_text("rooh_real_menu_2025", REAL_MENU)
        print(f"[RAG] Rooh menu ingested: {_collection.count()} chunks")

    return _collection


def _ingest_text(doc_id: str, text: str):
    """Split text into chunks and embed into ChromaDB."""
    col = _collection if _collection is not None else get_collection()

    sentences = re.split(r'\n+', text)
    chunks, current = [], ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if len(current) + len(s) > 400:
            if current:
                chunks.append(current.strip())
            current = s
        else:
            current += "\n" + s
    if current.strip():
        chunks.append(current.strip())

    if not chunks:
        return 0

    # Remove old chunks for this doc
    try:
        existing = col.get(where={"doc_id": doc_id})
        if existing["ids"]:
            col.delete(ids=existing["ids"])
    except Exception:
        pass

    col.add(
        documents=chunks,
        ids=[f"{doc_id}_{i}" for i in range(len(chunks))],
        metadatas=[{"doc_id": doc_id} for _ in chunks]
    )
    return len(chunks)


def ingest_menu_text(doc_id: str, text: str) -> int:
    get_collection()
    return _ingest_text(doc_id, text)


def retrieve_menu_context(query: str, n: int = 5) -> str:
    try:
        col = get_collection()
        count = col.count()
        if count == 0:
            return REAL_MENU[:2000]
        results = col.query(query_texts=[query], n_results=min(n, count))
        docs = results.get("documents", [[]])[0]
        return "\n".join(f"• {d}" for d in docs)
    except Exception:
        return REAL_MENU[:2000]


def reset_and_reingest(doc_id: str, text: str) -> int:
    get_collection()
    return _ingest_text(doc_id, text)


def get_full_menu() -> str:
    return REAL_MENU
