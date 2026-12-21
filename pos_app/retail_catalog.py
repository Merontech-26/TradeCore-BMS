"""Retail options for existing products. Stock remains in the existing base SKU."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django import forms
from django.utils.translation import gettext_lazy as _
from .models import ProductProfile

class ProductProfileForm(forms.ModelForm):
    class Meta:
        model = ProductProfile
        fields = ["variant_group", "colour", "size", "material", "part_number", "shelf",
                  "specifications", "condition", "warranty_months", "base_unit",
                  "quick_key", "track_batches", "track_devices"]
        labels = {
            "variant_group": _("Variant group"), "colour": _("Colour"), "size": _("Size"),
            "material": _("Material"), "part_number": _("Part number"), "shelf": _("Shelf location"),
            "specifications": _("Specifications"), "condition": _("Condition"),
            "warranty_months": _("Warranty months"), "base_unit": _("Base unit"),
            "quick_key": _("Show in quick keys"), "track_batches": _("Track batches"),
            "track_devices": _("Track serial or IMEI"),
        }

    def __init__(self, *args, duka=None, **kwargs):
        super().__init__(*args, **kwargs)
        from .retail_features import enabled
        self.pack_enabled = enabled(duka, "packs")
        self.tier_enabled = enabled(duka, "wholesale")
        for feature, fields in {
            "variants": ("variant_group", "colour", "size", "material", "condition", "specifications"),
            "parts": ("part_number", "shelf"), "warranty": ("warranty_months",),
            "quick_keys": ("quick_key",), "packs": ("base_unit",),
        }.items():
            if not enabled(duka, feature):
                for field in fields: self.fields.pop(field, None)
        for i in range(1, 4):
            self.fields[f"pack_name_{i}"] = forms.CharField(required=False, max_length=30, label=_("Pack %(number)s name") % {"number": i})
            self.fields[f"pack_factor_{i}"] = forms.IntegerField(required=False, min_value=2, max_value=100000, label=_("Pack %(number)s units") % {"number": i})
            self.fields[f"pack_price_{i}"] = forms.DecimalField(required=False, min_value=Decimal("0"), max_digits=12, decimal_places=2, label=_("Pack %(number)s price") % {"number": i})
            self.fields[f"tier_qty_{i}"] = forms.IntegerField(required=False, min_value=2, max_value=100000, label=_("Tier %(number)s minimum units") % {"number": i})
            self.fields[f"tier_price_{i}"] = forms.DecimalField(required=False, min_value=Decimal("0"), max_digits=12, decimal_places=2, label=_("Tier %(number)s unit price") % {"number": i})
        if not self.is_bound:
            for i, pack in enumerate(self.instance.packs or [], 1):
                if i > 3: break
                for field in ("name", "factor", "price"):
                    self.initial[f"pack_{field}_{i}"] = pack.get(field)
            for i, tier in enumerate(self.instance.wholesale_tiers or [], 1):
                if i > 3: break
                self.initial[f"tier_qty_{i}"] = tier.get("qty")
                self.initial[f"tier_price_{i}"] = tier.get("price")

    def clean(self):
        data = super().clean()
        packs, tiers = [], []
        for i in range(1, 4):
            name, factor, price = (data.get(f"pack_{k}_{i}") for k in ("name", "factor", "price"))
            if any(x is not None and x != "" for x in (name, factor, price)):
                if not name or factor is None or price is None:
                    self.add_error(None, "Jaza jina, idadi na bei ya kila kifungashio.")
                else:
                    packs.append({"name": name, "factor": factor, "price": str(price)})
            qty, price = data.get(f"tier_qty_{i}"), data.get(f"tier_price_{i}")
            if qty is not None or price is not None:
                if qty is None or price is None:
                    self.add_error(None, "Jaza kiasi na bei ya kila kiwango.")
                else:
                    tiers.append({"qty": qty, "price": str(price)})
        if len({p["name"].casefold() for p in packs}) != len(packs):
            self.add_error(None, "Majina ya vifungashio yasijirudie.")
        if len({t["qty"] for t in tiers}) != len(tiers):
            self.add_error(None, "Viwango vya kiasi visijirudie.")
        self.packs = packs if self.pack_enabled else self.instance.packs
        self.tiers = sorted(tiers, key=lambda t:t["qty"]) if self.tier_enabled else self.instance.wholesale_tiers
        return data

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.packs, obj.wholesale_tiers = self.packs, self.tiers
        if commit: obj.save()
        return obj

def sale_quantity(raw, pack_name=""):
    """Fractional packs must resolve to whole units of the product's base stock."""
    try:
        qty = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(_("Kiasi si sahihi."))
    if not qty.is_finite() or qty <= 0 or qty > 100000:
        raise ValueError(_("Kiasi si sahihi."))
    if qty != qty.quantize(Decimal(".001")) or (not pack_name and qty != qty.to_integral_value()):
        raise ValueError(_("Kiasi si sahihi kwa kipimo hiki."))
    return qty if pack_name else int(qty)


def sale_units(product, quantity, pack_name, duka):
    """Return base quantity and authoritative line total / base unit price."""
    from .retail_features import enabled
    try:
        profile = product.retail_profile
    except ProductProfile.DoesNotExist:
        profile = None
    price = product.bei_ya_kuuzia
    factor = 1
    if pack_name:
        if not enabled(duka, "packs") or not profile:
            raise ValueError(_("Kifungashio hakipatikani."))
        pack = next((p for p in profile.packs if p["name"] == pack_name), None)
        if not pack: raise ValueError(_("Kifungashio hakipatikani."))
        factor = int(pack["factor"])
        line_total = (Decimal(pack["price"]) * Decimal(quantity)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    else:
        if enabled(duka, "wholesale") and profile:
            for tier in profile.wholesale_tiers:
                if quantity >= int(tier["qty"]): price = Decimal(tier["price"])
        line_total = price * quantity
    base_qty = Decimal(quantity) * factor
    if base_qty != base_qty.to_integral_value():
        raise ValueError(_("Kiasi hiki hakiwezi kubadilishwa kuwa vipimo kamili vya stoo."))
    base_qty = int(base_qty)
    if base_qty > 2147483647: raise ValueError(_("Idadi imezidi kiwango."))
    return base_qty, line_total, (line_total / base_qty).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
