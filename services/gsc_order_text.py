"""Recognise the short lines used in pasted shop orders."""

import re


FAMILIES = {
    "gummies": "gummies", "gummy": "gummies", "мармелад": "gummies",
    "brownie": "brownie", "brownies": "brownie", "browbie": "brownie", "browbies": "brownie",
    "cookie": "cookies", "cookies": "cookies",
    "breakfast cookie": "breakfast cookies", "breakfast cookies": "breakfast cookies",
}
DEFAULT_SKUS = {
    ("gummies", 100): "ultimate-gummies-mango-100mg",
    ("gummies", 250): "ultimate-gummies-green-apple-250mg",
    ("gummies", 500): "ultimate-gummies-strawberry-500mg",
    ("brownie", None): "brownie-100mg", ("brownie", 100): "brownie-100mg",
    ("cookies", None): "cookies-100mg", ("cookies", 100): "cookies-100mg",
    ("breakfast cookies", None): "breakfast-cookies-100mg",
    ("breakfast cookies", 100): "breakfast-cookies-100mg",
}
DOSE = re.compile(r"(?<!\w)(\d{1,6})\s*(?:mg|мг)\b", re.IGNORECASE)
UNIT_COUNT = re.compile(r"(?<![\w.])(\d{1,10})\s*(?:pcs?|pieces?|packs?|шт|пач(?:ка|ки|ек))\b", re.IGNORECASE)
BARE_COUNT = re.compile(r"(?<![\w.])(\d{1,10})(?![\w.])")
GIFT = re.compile(r"\s+(?:gift|free|подарок)\s*$", re.IGNORECASE)
GREETING = re.compile(r"(?:hey(?: yo)?|hi(?: there)?|hello|good (?:morning|afternoon|evening))[!., ]*", re.IGNORECASE)
FILLER = re.compile(r"\b(?:pls|please|send|me|i|order|can|could|you|would|like|want|to|x|х)\b", re.IGNORECASE)


def parse_short_line(line, previous_family, products_by_sku):
    text = " ".join(line.casefold().split())
    gift = GIFT.search(text)
    if gift:
        text = text[:gift.start()]
    if re.search(r"(?<!\S)-\d", text):
        return None
    doses = list(DOSE.finditer(text))
    if len(doses) > 1:
        return None
    dosage = None
    if doses:
        strength = doses[0]
        dosage = int(strength[1])
        text = text[:strength.start()] + " " + text[strength.end():]

    quantities = list(UNIT_COUNT.finditer(text)) or list(BARE_COUNT.finditer(text))
    if len(quantities) != 1:
        return None
    count = quantities[0]
    quantity = int(count[1])
    if not 0 < quantity < 2**31:
        return None
    words = FILLER.sub(" ", text[:count.start()] + " " + text[count.end():])
    label = " ".join(re.sub(r"[*×,.:!–—-]", " ", words).split())
    family = FAMILIES.get(label)
    if not label and dosage is not None:
        family = previous_family or ("gummies" if dosage == 500 else None)
        if family is None:
            return {"productId": None, "quantity": quantity, "gift": bool(gift), "label": line}, None
    if family is None:
        return None

    sku = DEFAULT_SKUS.get((family, dosage))
    product = products_by_sku.get(sku) if sku else None
    if product is None and sku is None and family == "gummies" and dosage is not None:
        matching = [item for item in products_by_sku.values()
                    if item.dosage == dosage and re.search(r"\bgumm(?:y|ies)\b", item.name, re.IGNORECASE)]
        if len(matching) == 1:
            product = matching[0]
    return {"productId": str(product.id) if product else None, "quantity": quantity,
            "gift": bool(gift), "label": line}, family
