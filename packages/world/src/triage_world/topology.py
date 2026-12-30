"""NovaCart: the simulated B2C checkout platform."""

from dataclasses import dataclass

SERVICES = (
    "edge-gateway",
    "checkout-api",
    "payments-svc",
    "inventory-svc",
    "catalog-api",
    "flag-service",
)
INFRASTRUCTURE = ("orders-db", "redis-cache", "psp-gateway")

DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "edge-gateway": ("checkout-api", "catalog-api"),
    "checkout-api": ("payments-svc", "inventory-svc", "flag-service", "orders-db"),
    "payments-svc": ("psp-gateway", "orders-db"),
    "inventory-svc": ("orders-db", "redis-cache"),
    "catalog-api": ("redis-cache", "orders-db"),
    "flag-service": (),
}


@dataclass(frozen=True)
class Call:
    """One node of a request tree. timeout_ms and retries belong to the caller's side."""

    service: str
    name: str
    base_ms: float
    children: tuple["Call", ...] = ()
    timeout_ms: float = 5000.0
    retries: int = 0


CHECKOUT = Call(
    "edge-gateway",
    "POST /checkout",
    3,
    (
        Call(
            "checkout-api",
            "place_order",
            18,
            (
                Call("flag-service", "evaluate_flags", 2, timeout_ms=500),
                Call(
                    "inventory-svc",
                    "reserve_stock",
                    9,
                    (
                        Call("redis-cache", "acquire_lock", 1, timeout_ms=500),
                        Call("orders-db", "update_stock", 7, timeout_ms=2000),
                    ),
                    timeout_ms=3000,
                ),
                Call(
                    "payments-svc",
                    "charge_intent",
                    12,
                    (
                        Call("psp-gateway", "authorize", 140, timeout_ms=2000, retries=2),
                        Call("orders-db", "insert_payment", 6, timeout_ms=2000),
                    ),
                    timeout_ms=8000,
                ),
                Call("orders-db", "select_orders_by_customer", 11, timeout_ms=3000),
            ),
            timeout_ms=5000,
        ),
    ),
)

CATALOG = Call(
    "edge-gateway",
    "GET /products",
    2,
    (
        Call(
            "catalog-api",
            "get_product",
            6,
            (
                Call("redis-cache", "get", 1, timeout_ms=500),
                Call("orders-db", "select_product", 5, timeout_ms=2000),
            ),
            timeout_ms=3000,
        ),
    ),
)
