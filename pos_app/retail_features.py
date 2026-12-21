"""Optional features are stored per business. Core POS remains available to all."""
from django.utils.translation import gettext_lazy as _

FEATURES = {
    'variants': (_('Product variants'), _('Track colour, size and material for each SKU.')),
    'packs': (_('Unit conversion'), _('Sell cartons, packs and pieces from the same stock.')),
    'batches': (_('Batch and expiry'), _('Track lots and expiry dates.')),
    'devices': (_('Serial and IMEI'), _('Track each device and its sales history.')),
    'warranty': (_('Warranty'), _('Record warranty periods for sold devices.')),
    'wholesale': (_('Wholesale pricing'), _('Set prices based on quantity.')),
    'quick_keys': (_('Quick keys'), _('Select frequently sold products quickly at the till.')),
    'hold': (_('Hold and resume'), _('Save and resume a sales cart across sessions.')),
    'shift': (_('Blind cash count'), _('Count cash before closing a shift.')),
    'parts': (_('Part numbers and shelves'), _('Search by part number and shelf location.')),
    'damage': (_('Damage tracking'), _('Record damaged goods and the reason.')),
}
SUGGESTED = {
    "FASHION": ["variants", "wholesale", "hold"],
    "COMPUTERS": ["devices", "warranty", "wholesale", "hold"],
    "PHONES": ["devices", "warranty", "variants", "hold"],
    "COSMETICS": ["variants", "batches", "wholesale"],
    "STATIONERY": ["packs", "wholesale", "quick_keys"],
    "FURNITURE": ["variants", "damage", "hold"],
    "HARDWARE": ["packs", "wholesale", "parts", "hold"],
    "AUTOPARTS": ["parts", "wholesale", "devices", "warranty"],
    "PAINT": ["variants", "packs", "batches", "wholesale"],
    "SUPERMARKET": ["packs", "batches", "quick_keys", "hold", "shift"],
    "GENERAL": [],
}

def enabled(duka, key):
    return bool(duka and (duka.business_features or {}).get(key, False))

def selected_features(values, business_type):
    """Accept only choices offered for this business type."""
    allowed = SUGGESTED.get(business_type, ())
    return {key: True for key in allowed if key in FEATURES and values.get(key) == "on"}
