from shtrih_print_sync.application.profile_draft import retarget_existing


def test_switch_source_discards_product_ids_and_filters_but_keeps_policies():
    current = {
        "selected_products": ["id"],
        "excluded_products": ["old"],
        "product_groups": ["group"],
        "include_subgroups": False,
        "multiple_sku": "assigned",
        "missing_price": "skip",
        "filter": "Weighted",
        "prices": {"filter": "Retail", "wrong_unit_price": "skip"},
    }
    mapping = {
        "entity": "Goods",
        "exchange_rule": "rule",
        "prices": {"entity": "Prices"},
    }
    assert retarget_existing(current, None, mapping) == {
        "missing_price": "skip",
        "prices": {"wrong_unit_price": "skip"},
    }
    same = retarget_existing(current, mapping, mapping)
    assert same == current
    assert same["product_groups"] is not current["product_groups"]
    changed = retarget_existing(current, mapping, {"entity": "Goods"})
    assert changed["include_subgroups"] is False
    assert "multiple_sku" not in changed
    assert changed["prices"] == {"wrong_unit_price": "skip"}
