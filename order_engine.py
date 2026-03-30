import threading
import time
import uuid
import random
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple, Any


def _now_ts() -> float:
    return time.time()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def money(amount: Decimal) -> Decimal:
    # Keep currency stable at 2 decimals.
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Product:
    product_id: str
    name: str
    price: Decimal
    total_stock: int


@dataclass
class Reservation:
    qty: int
    expires_at: float


@dataclass
class ProductInventory:
    product: Product
    available_stock: int
    reservations: Dict[Tuple[str, str], Reservation] = field(default_factory=dict)  # (user_id, product_id)->Reservation
    lock: threading.RLock = field(default_factory=threading.RLock)


@dataclass
class Cart:
    user_id: str
    items: Dict[str, int] = field(default_factory=dict)  # product_id -> qty (reserved)
    coupon_code: Optional[str] = None


@dataclass
class OrderItem:
    product_id: str
    qty: int
    unit_price: Decimal
    # Refund/return accounting.
    returned_qty: int = 0


class OrderStatus:
    CREATED = "CREATED"
    PENDING_PAYMENT = "PENDING_PAYMENT"
    PAID = "PAID"
    SHIPPED = "SHIPPED"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


@dataclass
class Order:
    order_id: str
    user_id: str
    items: List[OrderItem]
    coupon_code: Optional[str]
    discount_total: Decimal
    subtotal_total: Decimal
    total_after_discount: Decimal
    status: str = OrderStatus.CREATED
    created_at: datetime = field(default_factory=_utc_now)
    updated_at: datetime = field(default_factory=_utc_now)
    payment_attempts: int = 0
    refunded_total: Decimal = Decimal("0.00")
    # Fraud meta.
    fraud_flagged: bool = False


@dataclass(frozen=True)
class Event:
    name: str
    payload: Dict[str, Any] = field(default_factory=dict)


@dataclass
class FailureConfig:
    enabled: bool = False
    fail_order_creation_prob: float = 0.0
    fail_payment_prob: float = 0.0
    fail_inventory_update_prob: float = 0.0
    # Reservation expiry can be tested faster in failure mode.
    reservation_ttl_seconds: int = 30


@dataclass(frozen=True)
class AuditLogEntry:
    ts: datetime
    message: str


class IdempotencyManager:
    """
    Prevents duplicate orders when the same cart is "placed" multiple times.
    We index by (user_id, cart_signature) -> order_id.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._index: Dict[Tuple[str, str], str] = {}

    def signature(self, items: Dict[str, int], coupon_code: Optional[str]) -> str:
        parts = [f"{pid}:{qty}" for pid, qty in sorted(items.items(), key=lambda x: x[0])]
        return "|".join(parts) + f"|coupon={coupon_code or ''}"

    def get_order_id(self, user_id: str, cart_sig: str) -> Optional[str]:
        with self._lock:
            return self._index.get((user_id, cart_sig))

    def put(self, user_id: str, cart_sig: str, order_id: str) -> None:
        with self._lock:
            self._index[(user_id, cart_sig)] = order_id


class OrderEngine:
    def __init__(
        self,
        *,
        low_stock_threshold: int = 2,
        reservation_ttl_seconds: int = 30,
        payment_base_success_prob: float = 0.7,
        seed: Optional[int] = None,
        fraud_order_window_seconds: int = 60,
        fraud_high_value_threshold: Decimal = Decimal("5000.00"),
        fraud_avoid_payment_extra_fail_prob: float = 0.25,
    ) -> None:
        self._rng = random.Random(seed)

        self.low_stock_threshold = low_stock_threshold
        self._reservation_ttl_seconds = reservation_ttl_seconds
        self._payment_base_success_prob = payment_base_success_prob
        self._fraud_order_window_seconds = fraud_order_window_seconds
        self._fraud_high_value_threshold = fraud_high_value_threshold
        self._fraud_extra_fail_prob = fraud_avoid_payment_extra_fail_prob

        self._products: Dict[str, ProductInventory] = {}
        self._carts: Dict[str, Cart] = {}
        self._orders: Dict[str, Order] = {}

        self._user_locks: Dict[str, threading.RLock] = {}
        self._global_lock = threading.RLock()

        self._idempotency = IdempotencyManager()
        self._audit_lock = threading.RLock()
        self._logs: List[AuditLogEntry] = []

        self._event_lock = threading.RLock()
        self._events_processed: List[Event] = []

        self._failure = FailureConfig()
        self._fail_lock = threading.RLock()

        # Fraud detection: store creation timestamps of recent orders per user.
        self._user_order_times: Dict[str, List[datetime]] = {}
        self._fraud_lock = threading.RLock()

        # For idempotency: if cart is cleared after a successful/failed placement,
        # allow subsequent "Place Order" clicks to return the same order.
        self._last_cart_signature_per_user: Dict[str, str] = {}

        # Background reservation expiry.
        self._stop_expiry = threading.Event()
        self._expiry_thread = threading.Thread(target=self._reservation_expiry_loop, daemon=True)
        self._expiry_thread.start()

    # ----------------------------
    # Logging / audit
    # ----------------------------
    def _log(self, message: str) -> None:
        entry = AuditLogEntry(ts=_utc_now(), message=message)
        with self._audit_lock:
            self._logs.append(entry)

    def view_logs(self) -> List[str]:
        with self._audit_lock:
            return [f"[{e.ts.strftime('%Y-%m-%d %H:%M:%S')}] {e.message}" for e in self._logs]

    # ----------------------------
    # Concurrency / locking helpers
    # ----------------------------
    def _get_user_lock(self, user_id: str) -> threading.RLock:
        with self._global_lock:
            lock = self._user_locks.get(user_id)
            if lock is None:
                lock = threading.RLock()
                self._user_locks[user_id] = lock
            return lock

    def _get_inventory(self, product_id: str) -> ProductInventory:
        inv = self._products.get(product_id)
        if inv is None:
            raise ValueError(f"Unknown product_id '{product_id}'")
        return inv

    def _product_lock(self, product_id: str) -> threading.RLock:
        return self._get_inventory(product_id).lock

    # ----------------------------
    # Inventory / Product Service
    # ----------------------------
    def add_product(self, product_id: str, name: str, price: Decimal, stock: int) -> None:
        if stock < 0:
            raise ValueError("Stock cannot be negative")
        if price < 0:
            raise ValueError("Price cannot be negative")
        if product_id in self._products:
            raise ValueError("Duplicate product_id is not allowed")

        prod = Product(product_id=product_id, name=name, price=money(price), total_stock=stock)
        inv = ProductInventory(product=prod, available_stock=stock)
        with self._global_lock:
            self._products[product_id] = inv

        self._log(f"PRODUCT_{product_id} created stock={stock} price={prod.price}")

    def view_products(self) -> List[Dict[str, Any]]:
        with self._global_lock:
            products = []
            for pid, inv in sorted(self._products.items(), key=lambda x: x[0]):
                products.append(
                    {
                        "product_id": pid,
                        "name": inv.product.name,
                        "price": str(inv.product.price),
                        "available_stock": inv.available_stock,
                    }
                )
            return products

    def low_stock_alert(self) -> List[Dict[str, Any]]:
        with self._global_lock:
            low = []
            for pid, inv in sorted(self._products.items(), key=lambda x: x[0]):
                if inv.available_stock == 0:
                    continue
                if inv.available_stock <= self.low_stock_threshold:
                    low.append(
                        {
                            "product_id": pid,
                            "name": inv.product.name,
                            "available_stock": inv.available_stock,
                        }
                    )
            return low

    # ----------------------------
    # Cart Service / Real-time reservation
    # ----------------------------
    def _ensure_cart(self, user_id: str) -> Cart:
        with self._global_lock:
            cart = self._carts.get(user_id)
            if cart is None:
                cart = Cart(user_id=user_id)
                self._carts[user_id] = cart
            return cart

    def apply_coupon_to_cart(self, user_id: str, coupon_code: Optional[str]) -> None:
        cart = self._ensure_cart(user_id)
        coupon = (coupon_code or "").strip().upper() or None
        supported = {None, "SAVE10", "FLAT200"}
        if coupon not in supported:
            raise ValueError("Unsupported coupon code. Supported: SAVE10, FLAT200")
        cart.coupon_code = coupon
        self._log(f"USER_{user_id} applied coupon={coupon or 'None'}")

    def add_to_cart(self, user_id: str, product_id: str, qty: int) -> None:
        if qty <= 0:
            raise ValueError("Quantity must be > 0")

        user_lock = self._get_user_lock(user_id)
        with user_lock:
            cart = self._ensure_cart(user_id)
            inv = self._get_inventory(product_id)
            with inv.lock:
                if inv.available_stock < qty:
                    raise ValueError("Cannot add more than available stock (oversell prevented)")
                # Reserve stock for cart.
                inv.available_stock -= qty
                key = (user_id, product_id)
                res = inv.reservations.get(key)
                expires_at = _now_ts() + self._reservation_ttl_seconds
                if res is None:
                    inv.reservations[key] = Reservation(qty=qty, expires_at=expires_at)
                else:
                    res.qty += qty
                    # Sliding expiration: refresh TTL on successful cart mutation.
                    res.expires_at = expires_at
                cart.items[product_id] = cart.items.get(product_id, 0) + qty

            self._log(f"USER_{user_id} added PRODUCT_{product_id} qty={qty}")

    def remove_from_cart(self, user_id: str, product_id: str, qty: int) -> None:
        if qty <= 0:
            raise ValueError("Quantity must be > 0")

        user_lock = self._get_user_lock(user_id)
        with user_lock:
            cart = self._ensure_cart(user_id)
            current_qty = cart.items.get(product_id, 0)
            if current_qty <= 0:
                raise ValueError("Item not found in cart")
            remove_qty = min(qty, current_qty)

            inv = self._get_inventory(product_id)
            with inv.lock:
                key = (user_id, product_id)
                res = inv.reservations.get(key)
                if res is None or res.qty < remove_qty:
                    # Sync safety: if reservation drift exists, treat as insufficient.
                    raise ValueError("Cart inventory sync failed (reservation missing)")
                # Release reserved stock back to availability.
                inv.available_stock += remove_qty
                res.qty -= remove_qty
                if res.qty == 0:
                    del inv.reservations[key]
                cart.items[product_id] = current_qty - remove_qty
                if cart.items[product_id] == 0:
                    del cart.items[product_id]

            self._log(f"USER_{user_id} removed PRODUCT_{product_id} qty={remove_qty}")

    def view_cart(self, user_id: str) -> Dict[str, Any]:
        with self._get_user_lock(user_id):
            cart = self._ensure_cart(user_id)
            items = []
            for pid, qty in sorted(cart.items.items(), key=lambda x: x[0]):
                inv = self._get_inventory(pid)
                items.append(
                    {
                        "product_id": pid,
                        "name": inv.product.name,
                        "qty": qty,
                        "unit_price": str(inv.product.price),
                    }
                )
            return {"user_id": user_id, "coupon_code": cart.coupon_code, "items": items}

    def _cart_signature(self, user_id: str, cart: Cart) -> str:
        return self._idempotency.signature(cart.items, cart.coupon_code)

    # ----------------------------
    # Discount / Coupon Engine
    # ----------------------------
    def _compute_discounts(self, cart: Cart) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
        """
        Returns: (subtotal_raw, discount_total, discount_applied_total, total_after_discount)
        """
        subtotal_raw = Decimal("0.00")
        product_extra_qty_discount_total = Decimal("0.00")
        per_product_totals: Dict[str, Tuple[Decimal, Decimal]] = {}  # pid -> (raw, discounted)

        for pid, qty in cart.items.items():
            inv = self._get_inventory(pid)
            raw = inv.product.price * qty
            subtotal_raw += raw

            discounted_raw = raw
            # Quantity > 3 (same product) => extra 5% discount for that product line.
            if qty > 3:
                discounted_raw = money(raw * Decimal("0.95"))
                product_extra_qty_discount_total += money(raw - discounted_raw)
            per_product_totals[pid] = (raw, discounted_raw)

        subtotal_after_qty_discount = money(sum(v[1] for v in per_product_totals.values()))

        # Total > 1000 => 10% discount on total.
        order_level_discount = Decimal("0.00")
        if subtotal_after_qty_discount > Decimal("1000.00"):
            discounted_total = money(subtotal_after_qty_discount * Decimal("0.90"))
            order_level_discount = money(subtotal_after_qty_discount - discounted_total)
        else:
            discounted_total = subtotal_after_qty_discount

        total_after_discount = discounted_total

        # Coupons: applied on the current total.
        coupon_discount = Decimal("0.00")
        code = (cart.coupon_code or "").upper()
        if code == "SAVE10":
            discounted2 = money(total_after_discount * Decimal("0.90"))
            coupon_discount = money(total_after_discount - discounted2)
            total_after_discount = discounted2
        elif code == "FLAT200":
            discounted2 = total_after_discount - Decimal("200.00")
            if discounted2 < Decimal("0.00"):
                discounted2 = Decimal("0.00")
            coupon_discount = money(total_after_discount - discounted2)
            total_after_discount = money(discounted2)

        discount_total = money(product_extra_qty_discount_total + order_level_discount + coupon_discount)
        total_after_discount = money(total_after_discount)

        return money(subtotal_raw), discount_total, money(subtotal_raw - total_after_discount), total_after_discount

    # ----------------------------
    # Fraud Detection System
    # ----------------------------
    def _fraud_check_and_flag(self, user_id: str, order_total: Decimal) -> bool:
        now = _utc_now()
        with self._fraud_lock:
            times = self._user_order_times.setdefault(user_id, [])
            # Keep sliding window.
            cutoff = now - timedelta(seconds=self._fraud_order_window_seconds)
            times[:] = [t for t in times if t >= cutoff]
            times.append(now)
            # Rules:
            # 1) 3 orders in 1 minute -> flag user
            flagged_by_rate = len(times) >= 3
            flagged_by_value = order_total >= self._fraud_high_value_threshold
            return flagged_by_rate or flagged_by_value

    # ----------------------------
    # Payment Simulation
    # ----------------------------
    def _simulate_payment_success(self, fraud_flagged: bool) -> bool:
        with self._fail_lock:
            cfg = self._failure
            fail_payment_prob = cfg.fail_payment_prob if cfg.enabled else 0.0

        # Base payment failure random + injected failure mode.
        p_success = self._payment_base_success_prob
        # Fraud increases failure probability.
        if fraud_flagged:
            p_success = max(Decimal("0.00"), Decimal(str(float(p_success))) - Decimal(str(self._fraud_extra_fail_prob)))

        # Injected failure chance overrides.
        if self._rng.random() < float(fail_payment_prob):
            return False

        return self._rng.random() < float(p_success)

    # ----------------------------
    # Order State Machine + transitions
    # ----------------------------
    def _transition_allowed(self, from_status: str, to_status: str) -> bool:
        transitions = {
            OrderStatus.CREATED: {OrderStatus.PENDING_PAYMENT, OrderStatus.FAILED, OrderStatus.CANCELLED},
            OrderStatus.PENDING_PAYMENT: {OrderStatus.PAID, OrderStatus.FAILED, OrderStatus.CANCELLED},
            OrderStatus.PAID: {OrderStatus.SHIPPED, OrderStatus.FAILED, OrderStatus.CANCELLED},
            OrderStatus.SHIPPED: {OrderStatus.DELIVERED, OrderStatus.FAILED, OrderStatus.CANCELLED},
            OrderStatus.DELIVERED: set(),
            OrderStatus.FAILED: set(),
            OrderStatus.CANCELLED: set(),
        }
        return to_status in transitions.get(from_status, set())

    def _transition_order(self, order: Order, to_status: str) -> None:
        if not self._transition_allowed(order.status, to_status):
            raise ValueError(f"Invalid order transition: {order.status} -> {to_status}")
        order.status = to_status
        order.updated_at = _utc_now()

    # ----------------------------
    # Event Driven System
    # ----------------------------
    def _process_events(self, events: List[Event], handlers: Dict[str, Any]) -> None:
        """
        Execute events in order. If a handler raises, stop next events.
        """
        for ev in events:
            self._events_processed.append(ev)
            handler = handlers.get(ev.name)
            if handler is None:
                continue
            handler(ev)

    # ----------------------------
    # Order Placement Engine + rollback
    # ----------------------------
    def place_order(self, user_id: str) -> str:
        user_lock = self._get_user_lock(user_id)
        with user_lock:
            cart = self._ensure_cart(user_id)
            if not cart.items:
                last_sig = self._last_cart_signature_per_user.get(user_id)
                if last_sig is not None:
                    existing_order_id = self._idempotency.get_order_id(user_id, last_sig)
                    if existing_order_id is not None:
                        existing = self._orders.get(existing_order_id)
                        if existing is not None:
                            self._log(
                                f"USER_{user_id} idempotent place_order returned ORDER_{existing_order_id} status={existing.status} (cart cleared)"
                            )
                            return existing_order_id
                raise ValueError("Cart is empty")

            # Idempotency: same cart snapshot should not create duplicates.
            cart_sig = self._cart_signature(user_id, cart)
            self._last_cart_signature_per_user[user_id] = cart_sig
            existing_order_id = self._idempotency.get_order_id(user_id, cart_sig)
            if existing_order_id is not None:
                existing = self._orders.get(existing_order_id)
                if existing is None:
                    # Defensive: index drift. Continue to create new order.
                    pass
                else:
                    self._log(f"USER_{user_id} idempotent place_order returned ORDER_{existing_order_id} status={existing.status}")
                    return existing_order_id

            # Lock all involved products in stable order (prevents deadlocks).
            product_ids = sorted(cart.items.keys())
            locks = [self._product_lock(pid) for pid in product_ids]
            for lk in locks:
                lk.acquire()
            try:
                # Final sync/validation against reservations + expiry.
                snapshot_items = dict(cart.items)
                for pid, qty in snapshot_items.items():
                    inv = self._get_inventory(pid)
                    key = (user_id, pid)
                    res = inv.reservations.get(key)
                    if res is None or res.qty < qty:
                        # Cart must sync with inventory.
                        self._clear_cart_with_release_under_locks(user_id, snapshot_items)
                        raise ValueError("Cart inventory sync failed (missing/insufficient reserved stock)")
                    if res.expires_at <= _now_ts():
                        self._clear_cart_with_release_under_locks(user_id, snapshot_items)
                        raise ValueError("Inventory reservation expired. Please add items to cart again.")

                # Fraud check uses the final order total (after discounts).
                subtotal_raw, discount_total, _, total_after_discount = self._compute_discounts(cart)

                fraud_flagged = self._fraud_check_and_flag(user_id, total_after_discount)

                # Failure injection: order creation failure.
                with self._fail_lock:
                    cfg = self._failure
                    fail_order_creation_prob = cfg.fail_order_creation_prob if cfg.enabled else 0.0

                if self._rng.random() < float(fail_order_creation_prob):
                    raise RuntimeError("Injected failure: order creation failed")

                order_id = str(uuid.uuid4())[:8].upper()
                items = [
                    OrderItem(product_id=pid, qty=qty, unit_price=self._get_inventory(pid).product.price)
                    for pid, qty in snapshot_items.items()
                ]
                order = Order(
                    order_id=order_id,
                    user_id=user_id,
                    items=items,
                    coupon_code=cart.coupon_code,
                    subtotal_total=money(subtotal_raw),
                    discount_total=money(discount_total),
                    total_after_discount=money(total_after_discount),
                    status=OrderStatus.CREATED,
                    fraud_flagged=fraud_flagged,
                )
                self._orders[order_id] = order
                self._idempotency.put(user_id, cart_sig, order_id)
                self._log(f"ORDER_{order_id} created user={user_id} total={order.total_after_discount} fraud={fraud_flagged}")

                # Transaction rollback actions: restore stock + clear cart and mark order cancelled/failed.
                # We treat any failure after order creation as rollback of the order attempt.
                rollback_cart_items = dict(snapshot_items)

                def rollback() -> None:
                    # Undo reservations back to available and clear cart.
                    self._clear_cart_with_release_under_locks(user_id, rollback_cart_items)
                    # Transition to cancelled/failed (if not already in terminal state).
                    try:
                        if order.status not in (OrderStatus.CANCELLED, OrderStatus.FAILED):
                            self._transition_order(order, OrderStatus.CANCELLED)
                    except Exception:
                        order.status = OrderStatus.CANCELLED
                    self._log(f"ORDER_{order_id} rollback executed (stock restored; cart cleared)")

                # Event-driven execution.
                # Rule: failure stops next events.
                handlers: Dict[str, Any] = {}

                # Handlers capture variables by closure.
                def handle_order_created(ev: Event) -> None:
                    self._transition_order(order, OrderStatus.PENDING_PAYMENT)
                    self._log(f"ORDER_{order_id} pending_payment")

                def handle_payment_success(ev: Event) -> None:
                    self._transition_order(order, OrderStatus.PAID)
                    self._log(f"ORDER_{order_id} paid")

                def handle_inventory_updated(ev: Event) -> None:
                    # Inventory update could fail (failure injection).
                    with self._fail_lock:
                        cfg2 = self._failure
                        fail_inventory_prob = cfg2.fail_inventory_update_prob if cfg2.enabled else 0.0

                    if self._rng.random() < float(fail_inventory_prob):
                        raise RuntimeError("Injected failure: inventory update failed")

                    # Commit: consume cart reservations into the order (available_stock stays decreased).
                    for pid, qty in rollback_cart_items.items():
                        inv = self._get_inventory(pid)
                        key = (user_id, pid)
                        res = inv.reservations.get(key)
                        if res is None or res.qty < qty:
                            raise RuntimeError("Inventory commit failed: reservation missing")
                        res.qty -= qty
                        if res.qty == 0:
                            del inv.reservations[key]
                        # Cart cleared as part of commit.
                        if pid in cart.items:
                            del cart.items[pid]
                    self._log(f"ORDER_{order_id} inventory committed")

                    # Clear cart coupon too (cart emptied after successful placement).
                    cart.coupon_code = None

                    # State transitions: PAID -> SHIPPED -> DELIVERED.
                    # For simplicity, simulate instant shipping/delivery if paid.
                    self._transition_order(order, OrderStatus.SHIPPED)
                    self._log(f"ORDER_{order_id} shipped")
                    self._transition_order(order, OrderStatus.DELIVERED)
                    self._log(f"ORDER_{order_id} delivered")

                class _StopProcessing(Exception):
                    pass

                # Decide payment outcome before events to keep queue semantics clear.
                order.payment_attempts += 1
                payment_success = self._simulate_payment_success(fraud_flagged=fraud_flagged)
                events: List[Event] = [Event(name="ORDER_CREATED")]
                if payment_success:
                    events.append(Event(name="PAYMENT_SUCCESS"))
                    events.append(Event(name="INVENTORY_UPDATED"))
                else:
                    events.append(Event(name="PAYMENT_FAILED", payload={"reason": "payment_simulated_failure"}))

                handlers["ORDER_CREATED"] = handle_order_created
                handlers["PAYMENT_SUCCESS"] = handle_payment_success
                def handle_payment_failed(ev: Event) -> None:
                    # ORDER_CREATED handler already transitioned to PENDING_PAYMENT.
                    self._transition_order(order, OrderStatus.FAILED)
                    self._log(f"ORDER_{order_id} payment_failed")
                    rollback()
                    raise _StopProcessing()

                handlers["PAYMENT_FAILED"] = handle_payment_failed
                handlers["INVENTORY_UPDATED"] = handle_inventory_updated

                # Execute events in order. If payment failed, stop before inventory update.
                try:
                    self._process_events(events, handlers)

                    # Transaction committed; after success clear cart fully.
                    cart.items.clear()

                    self._log(f"ORDER_{order_id} completed total={order.total_after_discount}")
                    return order_id
                except _StopProcessing:
                    return order_id
                except Exception as e:
                    self._log(f"ORDER_{order_id} failed with error={e}")
                    rollback()
                    return order_id
            finally:
                for lk in reversed(locks):
                    lk.release()

    def _clear_cart_with_release_under_locks(self, user_id: str, snapshot_items: Dict[str, int]) -> None:
        # Assumes product locks for snapshot_items are already held.
        cart = self._ensure_cart(user_id)
        for pid, qty in snapshot_items.items():
            inv = self._get_inventory(pid)
            key = (user_id, pid)
            res = inv.reservations.get(key)
            if res is None or res.qty <= 0:
                continue
            release_qty = min(qty, res.qty)
            if release_qty > 0:
                inv.available_stock += release_qty
                res.qty -= release_qty
                if res.qty == 0:
                    del inv.reservations[key]
            if pid in cart.items:
                del cart.items[pid]
        cart.coupon_code = None

    # ----------------------------
    # Order Management
    # ----------------------------
    def view_orders(self, user_id: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._global_lock:
            orders = list(self._orders.values())
            if user_id is not None:
                orders = [o for o in orders if o.user_id == user_id]
            if status is not None:
                orders = [o for o in orders if o.status == status]
            orders.sort(key=lambda o: o.created_at, reverse=True)
            out = []
            for o in orders:
                out.append(
                    {
                        "order_id": o.order_id,
                        "user_id": o.user_id,
                        "status": o.status,
                        "total": str(o.total_after_discount),
                        "items": [{"product_id": it.product_id, "qty": it.qty, "returned_qty": it.returned_qty} for it in o.items],
                        "fraud_flagged": o.fraud_flagged,
                    }
                )
            return out

    def get_order(self, order_id: str) -> Order:
        order = self._orders.get(order_id)
        if order is None:
            raise ValueError("Order not found")
        return order

    # ----------------------------
    # Order Cancellation Engine
    # ----------------------------
    def cancel_order(self, user_id: str, order_id: str) -> None:
        user_lock = self._get_user_lock(user_id)
        with user_lock:
            order = self._orders.get(order_id)
            if order is None:
                raise ValueError("Order not found")
            if order.user_id != user_id:
                raise ValueError("Order does not belong to this user")

            if order.status == OrderStatus.CANCELLED:
                raise ValueError("Cannot cancel already cancelled order")
            if order.status in (OrderStatus.DELIVERED, OrderStatus.FAILED):
                raise ValueError(f"Cannot cancel order in status {order.status}")

            product_ids = sorted({it.product_id for it in order.items})
            locks = [self._product_lock(pid) for pid in product_ids]
            for lk in locks:
                lk.acquire()
            try:
                # Roll back inventory reservation back to availability and clear cart lines.
                snapshot_items = {it.product_id: it.qty - it.returned_qty for it in order.items}
                self._clear_cart_with_release_under_locks(user_id, snapshot_items)
                self._transition_order(order, OrderStatus.CANCELLED)
                self._log(f"ORDER_{order_id} cancelled stock_restored")
            finally:
                for lk in reversed(locks):
                    lk.release()

    # ----------------------------
    # Return & Refund System (partial returns)
    # ----------------------------
    def return_product(self, user_id: str, order_id: str, product_id: str, qty: int) -> None:
        if qty <= 0:
            raise ValueError("Return quantity must be > 0")
        user_lock = self._get_user_lock(user_id)
        with user_lock:
            order = self._orders.get(order_id)
            if order is None:
                raise ValueError("Order not found")
            if order.user_id != user_id:
                raise ValueError("Order does not belong to this user")
            if order.status not in (OrderStatus.DELIVERED, OrderStatus.SHIPPED):
                raise ValueError("Returns are allowed only after shipping/delivery")

            line = None
            for it in order.items:
                if it.product_id == product_id:
                    line = it
                    break
            if line is None:
                raise ValueError("Product not found in the order")

            available_to_return = line.qty - line.returned_qty
            if available_to_return <= 0:
                raise ValueError("Nothing left to return for this product line")
            return_qty = min(qty, available_to_return)

            # Lock the product before updating inventory.
            inv = self._get_inventory(product_id)
            with inv.lock:
                inv.available_stock += return_qty
                line.returned_qty += return_qty

            # Refund accounting: proportional to unit_price (discount proportionally ignored for simplicity).
            if order.subtotal_total <= 0:
                refund_amount = money(line.unit_price * return_qty)
            else:
                # Distribute discounts proportionally across returns so "order total" reflects refunds.
                paid_ratio = order.total_after_discount / order.subtotal_total
                refund_amount = money(line.unit_price * Decimal(return_qty) * paid_ratio)

            order.refunded_total = money(order.refunded_total + refund_amount)
            order.total_after_discount = money(order.total_after_discount - refund_amount)
            self._log(f"ORDER_{order_id} return PRODUCT_{product_id} qty={return_qty} refund={refund_amount}")

    # ----------------------------
    # Inventory Reservation Expiry task
    # ----------------------------
    def _reservation_expiry_loop(self) -> None:
        while not self._stop_expiry.is_set():
            try:
                self._release_expired_reservations()
            except Exception:
                # Never crash background thread.
                pass
            time.sleep(1.0)

    def _release_expired_reservations(self) -> None:
        # Iterate through all reservations. We avoid holding all locks at once.
        with self._global_lock:
            product_inventories = list(self._products.values())

        now = _now_ts()
        for inv in product_inventories:
            with inv.lock:
                expired: List[Tuple[str, str, int]] = []
                for (user_id, pid), res in list(inv.reservations.items()):
                    if res.expires_at <= now and res.qty > 0:
                        expired.append((user_id, pid, res.qty))

                if not expired:
                    continue

                # Apply releases for expired reservations.
                for user_id, pid, qty in expired:
                    inv.available_stock += qty
                    del inv.reservations[(user_id, pid)]
                    # Keep cart in sync: clear that cart line.
                    with self._get_user_lock(user_id):
                        cart = self._carts.get(user_id)
                        if cart is not None and pid in cart.items:
                            del cart.items[pid]
                        if cart is not None and not cart.items:
                            cart.coupon_code = None

                    self._log(f"RESERVATION_EXPIRED USER_{user_id} PRODUCT_{pid} released_qty={qty}")

    def set_reservation_ttl_seconds(self, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            raise ValueError("Reservation TTL must be > 0")
        with self._fail_lock:
            self._reservation_ttl_seconds = ttl_seconds
        self._log(f"reservation_ttl_seconds set to {ttl_seconds}")

    # ----------------------------
    # Failure Injection System
    # ----------------------------
    def trigger_failure_mode(
        self,
        *,
        enabled: bool,
        fail_order_creation_prob: float = 0.2,
        fail_payment_prob: float = 0.3,
        fail_inventory_update_prob: float = 0.2,
        reservation_ttl_seconds: Optional[int] = None,
    ) -> None:
        if not enabled and reservation_ttl_seconds is not None:
            # Allow disabling without changing TTL.
            pass
        if any(p < 0 or p > 1 for p in (fail_order_creation_prob, fail_payment_prob, fail_inventory_update_prob)):
            raise ValueError("Failure probabilities must be in [0,1]")
        with self._fail_lock:
            self._failure = FailureConfig(
                enabled=enabled,
                fail_order_creation_prob=fail_order_creation_prob,
                fail_payment_prob=fail_payment_prob,
                fail_inventory_update_prob=fail_inventory_update_prob,
                reservation_ttl_seconds=reservation_ttl_seconds or self._reservation_ttl_seconds,
            )
            if enabled and reservation_ttl_seconds is not None:
                self._reservation_ttl_seconds = reservation_ttl_seconds

        self._log(
            "failure_mode "
            + ("ENABLED" if enabled else "DISABLED")
            + f" fail_order_creation={fail_order_creation_prob} fail_payment={fail_payment_prob} fail_inventory_update={fail_inventory_update_prob}"
        )

    # ----------------------------
    # Concurrent Users Simulation task
    # ----------------------------
    def simulate_concurrent_users(
        self,
        *,
        product_id: str,
        initial_stock: int,
        per_user_qty: int,
        users: List[str],
        place_after_add: bool = True,
        add_delay_ms: int = 0,
        place_delay_ms: int = 0,
    ) -> Dict[str, Any]:
        """
        Demonstrates that overselling is prevented under concurrent cart updates.
        """
        # Reset product stock for simulation.
        with self._global_lock:
            if product_id not in self._products:
                # Create a default product if absent.
                self.add_product(product_id=product_id, name=f"Product-{product_id}", price=Decimal("1000.00"), stock=initial_stock)
            inv = self._products[product_id]
        with inv.lock:
            inv.available_stock = initial_stock
            inv.reservations.clear()
        # Clear carts for involved users to keep cart<->reservation sync.
        for uid in users:
            ulock = self._get_user_lock(uid)
            with ulock:
                c = self._carts.get(uid)
                if c is not None:
                    c.items.clear()
                    c.coupon_code = None

        results: Dict[str, Any] = {"add_results": {}, "place_results": {}}
        barrier = threading.Barrier(len(users))

        def user_flow(uid: str) -> None:
            try:
                barrier.wait()
                if add_delay_ms:
                    time.sleep(add_delay_ms / 1000.0)
                self.add_to_cart(uid, product_id, per_user_qty)
                results["add_results"][uid] = {"success": True, "reserved_qty": per_user_qty}
            except Exception as e:
                results["add_results"][uid] = {"success": False, "error": str(e)}
                return

            if not place_after_add:
                return

            try:
                if place_delay_ms:
                    time.sleep(place_delay_ms / 1000.0)
                oid = self.place_order(uid)
                results["place_results"][uid] = {"success": True, "order_id": oid}
            except Exception as e:
                results["place_results"][uid] = {"success": False, "error": str(e)}

        threads = [threading.Thread(target=user_flow, args=(u,), daemon=True) for u in users]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        low = self.low_stock_alert()
        results["low_stock_alert"] = low
        return results

    # ----------------------------
    # Update Stock
    # ----------------------------
    def update_stock(
        self,
        product_id: str,
        *,
        delta: Optional[int] = None,
        set_stock: Optional[int] = None,
    ) -> None:
        """
        Updates inventory total stock.
        Keeps reservations consistent: reserved stock must remain <= total stock.
        """
        if (delta is None and set_stock is None) or (delta is not None and set_stock is not None):
            raise ValueError("Provide exactly one of: delta or set_stock")

        if set_stock is not None and set_stock < 0:
            raise ValueError("Stock cannot be negative")
        if delta is not None and delta == 0:
            return

        inv = self._get_inventory(product_id)
        with inv.lock:
            reserved_total = sum(res.qty for res in inv.reservations.values())
            if delta is not None:
                new_total = inv.product.total_stock + delta
                if new_total < reserved_total:
                    raise ValueError("Cannot reduce stock below reserved quantity")
                new_available = new_total - reserved_total
                if new_available < 0:
                    new_available = 0
            else:
                assert set_stock is not None
                if set_stock < reserved_total:
                    raise ValueError("Cannot set stock below reserved quantity")
                new_total = set_stock
                new_available = new_total - reserved_total

            inv.product = Product(
                product_id=inv.product.product_id,
                name=inv.product.name,
                price=inv.product.price,
                total_stock=new_total,
            )
            inv.available_stock = new_available

        self._log(f"PRODUCT_{product_id} stock updated total_stock={inv.product.total_stock} available_stock={inv.available_stock}")

    # ----------------------------
    # Shutdown / cleanup
    # ----------------------------
    def shutdown(self) -> None:
        self._stop_expiry.set()
        try:
            self._expiry_thread.join(timeout=2.0)
        except Exception:
            pass


# ----------------------------
# Microservice simulation (Task 20)
# ----------------------------
class ProductService:
    def __init__(self, engine: OrderEngine) -> None:
        self.engine = engine

    def add_product(self, product_id: str, name: str, price: Decimal, stock: int) -> None:
        self.engine.add_product(product_id=product_id, name=name, price=price, stock=stock)

    def update_stock(self, product_id: str, *, delta: Optional[int] = None, set_stock: Optional[int] = None) -> None:
        self.engine.update_stock(product_id, delta=delta, set_stock=set_stock)

    def list_products(self) -> List[Dict[str, Any]]:
        return self.engine.view_products()

    def low_stock_alert(self) -> List[Dict[str, Any]]:
        return self.engine.low_stock_alert()


class CartService:
    def __init__(self, engine: OrderEngine) -> None:
        self.engine = engine

    def add_to_cart(self, user_id: str, product_id: str, qty: int) -> None:
        self.engine.add_to_cart(user_id=user_id, product_id=product_id, qty=qty)

    def remove_from_cart(self, user_id: str, product_id: str, qty: int) -> None:
        self.engine.remove_from_cart(user_id=user_id, product_id=product_id, qty=qty)

    def view_cart(self, user_id: str) -> Dict[str, Any]:
        return self.engine.view_cart(user_id=user_id)

    def apply_coupon(self, user_id: str, coupon_code: Optional[str]) -> None:
        self.engine.apply_coupon_to_cart(user_id=user_id, coupon_code=coupon_code)


class DiscountService:
    def __init__(self, engine: OrderEngine) -> None:
        self.engine = engine

    def compute_discounts(self, cart: Cart) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
        return self.engine._compute_discounts(cart)


class PaymentService:
    def __init__(self, engine: OrderEngine) -> None:
        self.engine = engine

    def simulate_payment_success(self, fraud_flagged: bool) -> bool:
        return self.engine._simulate_payment_success(fraud_flagged=fraud_flagged)


class OrderService:
    def __init__(self, engine: OrderEngine) -> None:
        self.engine = engine

    def place_order(self, user_id: str) -> str:
        return self.engine.place_order(user_id=user_id)

    def cancel_order(self, user_id: str, order_id: str) -> None:
        self.engine.cancel_order(user_id=user_id, order_id=order_id)

    def return_product(self, user_id: str, order_id: str, product_id: str, qty: int) -> None:
        self.engine.return_product(user_id=user_id, order_id=order_id, product_id=product_id, qty=qty)

    def view_orders(self, user_id: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.engine.view_orders(user_id=user_id, status=status)

