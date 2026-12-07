"""Tiny stock ledger used by the Tier-1 eval (synthetic)."""


class OutOfStock(Exception):
    pass


class Inventory:
    def __init__(self, low_stock_threshold=5):
        self.low_stock_threshold = low_stock_threshold
        self._stock = {}

    def restock(self, sku, qty):
        if qty <= 0:
            raise ValueError("qty must be positive")
        self._stock[sku] = self._stock.get(sku, 0) + qty

    def remove(self, sku, qty):
        if qty <= 0:
            raise ValueError("qty must be positive")
        have = self._stock.get(sku, 0)
        if qty > have:
            raise OutOfStock(f"{sku}: have {have}, need {qty}")
        self._stock[sku] = have - qty

    def count(self, sku):
        return self._stock.get(sku, 0)

    def low_stock(self):
        return sorted(sku for sku, n in self._stock.items() if n <= self.low_stock_threshold)
