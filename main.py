from __future__ import annotations

import sys
from decimal import Decimal, InvalidOperation

from services.order_service import OrderEngine, OrderStatus


def _read_int(prompt: str) -> int:
    while True:
        s = input(prompt).strip()
        try:
            v = int(s)
            if v < 0:
                raise ValueError()
            return v
        except Exception:
            print("Please enter a valid non-negative integer.")


def _read_decimal(prompt: str) -> Decimal:
    while True:
        s = input(prompt).strip()
        try:
            return Decimal(s)
        except InvalidOperation:
            print("Please enter a valid decimal number (e.g., 199.99).")


def _read_choice(prompt: str, choices: set[str]) -> str:
    while True:
        s = input(prompt).strip().upper()
        if s in choices:
            return s
        print(f"Invalid choice. Allowed: {', '.join(sorted(choices))}")


def print_products(engine: OrderEngine) -> None:
    products = engine.view_products()
    if not products:
        print("No products found.")
        return
    print("\nProducts:")
    for p in products:
        print(f"- {p['product_id']}: {p['name']} | price={p['price']} | available_stock={p['available_stock']}")


def print_cart(engine: OrderEngine, user_id: str) -> None:
    cart = engine.view_cart(user_id)
    items = cart["items"]
    print(f"\nCart for USER_{user_id} (coupon={cart['coupon_code'] or 'None'}):")
    if not items:
        print("- Cart is empty")
        return
    total_qty = 0
    for it in items:
        total_qty += it["qty"]
        print(f"- PRODUCT_{it['product_id']} ({it['name']}): qty={it['qty']} @ {it['unit_price']}")
    print(f"Total quantity: {total_qty}")


def print_orders(engine: OrderEngine, user_id: str | None = None, status: str | None = None) -> None:
    orders = engine.view_orders(user_id=user_id, status=status)
    if not orders:
        print("\nNo orders found.")
        return
    label = "Orders"
    if user_id is not None:
        label += f" for USER_{user_id}"
    if status is not None:
        label += f" (status={status})"
    print(f"\n{label}:")
    for o in orders:
        items_str = ", ".join([f"PRODUCT_{it['product_id']} x{it['qty']}" for it in o["items"]])
        print(f"- ORDER_{o['order_id']} [{o['status']}] total={o['total']} fraud={o['fraud_flagged']} | {items_str}")


def main() -> int:
    engine = OrderEngine()
    print("Distributed E-Commerce Order Engine (CLI)")

    while True:
        print(
            "\nMenu:\n"
            "1. Add Product\n"
            "2. View Products\n"
            "3. Add to Cart\n"
            "4. Remove from Cart\n"
            "5. View Cart\n"
            "6. Apply Coupon\n"
            "7. Place Order\n"
            "8. Cancel Order\n"
            "9. View Orders\n"
            "10. Low Stock Alert\n"
            "11. Return Product\n"
            "12. Simulate Concurrent Users\n"
            "13. View Logs\n"
            "14. Trigger Failure Mode\n"
            "0. Exit"
        )
        choice = input("Choose option: ").strip()

        try:
            if choice == "0":
                engine.shutdown()
                return 0

            if choice == "1":
                product_id = input("Enter product_id (unique): ").strip()
                name = input("Enter product name: ").strip()
                price = _read_decimal("Enter price: ")
                stock = _read_int("Enter initial stock: ")
                try:
                    engine.add_product(product_id=product_id, name=name, price=price, stock=stock)
                    print(f"Product PRODUCT_{product_id} added.")
                except Exception as e:
                    print(f"Add failed: {e}")
                    # Support "update stock" task without a separate menu.
                    upd = _read_choice("Update stock instead? (Y/N): ", {"Y", "N"})
                    if upd == "Y":
                        upd_mode = _read_choice("Stock update mode: (1) increase (2) set absolute => ", {"1", "2"})
                        if upd_mode == "1":
                            engine.update_stock(product_id=product_id, delta=stock)
                            print("Stock increased.")
                        else:
                            engine.update_stock(product_id=product_id, set_stock=stock)
                            print("Stock set.")

            elif choice == "2":
                print_products(engine)

            elif choice == "3":
                user_id = input("Enter user_id: ").strip()
                product_id = input("Enter product_id: ").strip()
                qty = _read_int("Enter quantity to add: ")
                engine.add_to_cart(user_id=user_id, product_id=product_id, qty=qty)
                print("Reserved stock and updated cart.")

            elif choice == "4":
                user_id = input("Enter user_id: ").strip()
                product_id = input("Enter product_id: ").strip()
                qty = _read_int("Enter quantity to remove: ")
                engine.remove_from_cart(user_id=user_id, product_id=product_id, qty=qty)
                print("Released stock and updated cart.")

            elif choice == "5":
                user_id = input("Enter user_id: ").strip()
                print_cart(engine, user_id)

            elif choice == "6":
                user_id = input("Enter user_id: ").strip()
                code = input("Enter coupon code (SAVE10 / FLAT200 / blank to clear): ").strip()
                engine.apply_coupon_to_cart(user_id=user_id, coupon_code=code or None)
                print("Coupon applied.")

            elif choice == "7":
                user_id = input("Enter user_id: ").strip()
                order_id = engine.place_order(user_id=user_id)
                order = engine.get_order(order_id)
                print(f"Place order result: ORDER_{order_id} status={order.status}")

            elif choice == "8":
                user_id = input("Enter user_id: ").strip()
                order_id = input("Enter order_id: ").strip().upper()
                engine.cancel_order(user_id=user_id, order_id=order_id)
                print("Order cancelled and stock restored.")

            elif choice == "9":
                sub = _read_choice(
                    "View Orders: (1) all (2) by user (3) by status (4) search by order_id => ",
                    {"1", "2", "3", "4"},
                )
                if sub == "1":
                    print_orders(engine)
                elif sub == "2":
                    user_id = input("Enter user_id: ").strip()
                    print_orders(engine, user_id=user_id)
                elif sub == "3":
                    status = _read_choice(
                        f"Choose status: {OrderStatus.CREATED},{OrderStatus.PENDING_PAYMENT},{OrderStatus.PAID},{OrderStatus.SHIPPED},{OrderStatus.DELIVERED},{OrderStatus.FAILED},{OrderStatus.CANCELLED} => ",
                        {
                            OrderStatus.CREATED,
                            OrderStatus.PENDING_PAYMENT,
                            OrderStatus.PAID,
                            OrderStatus.SHIPPED,
                            OrderStatus.DELIVERED,
                            OrderStatus.FAILED,
                            OrderStatus.CANCELLED,
                        },
                    )
                    print_orders(engine, status=status)
                else:
                    order_id = input("Enter order_id: ").strip().upper()
                    order = engine.get_order(order_id)
                    print_orders(engine, user_id=order.user_id, status=order.status)

            elif choice == "10":
                low = engine.low_stock_alert()
                if not low:
                    print("No low stock products.")
                else:
                    print("Low stock products:")
                    for p in low:
                        print(f"- {p['product_id']}: {p['name']} | available_stock={p['available_stock']}")

            elif choice == "11":
                user_id = input("Enter user_id: ").strip()
                order_id = input("Enter order_id: ").strip().upper()
                product_id = input("Enter product_id to return: ").strip()
                qty = _read_int("Enter return quantity: ")
                engine.return_product(user_id=user_id, order_id=order_id, product_id=product_id, qty=qty)
                print("Return processed and stock updated.")

            elif choice == "12":
                product_id = input("Enter product_id for simulation: ").strip()
                initial_stock = _read_int("Enter initial stock: ")
                per_user_qty = _read_int("Enter qty each user tries to add: ")
                n = _read_int("Enter number of concurrent users: ")
                users: list[str] = []
                for i in range(n):
                    users.append(input(f"Enter user_id for user_{i+1}: ").strip())
                results = engine.simulate_concurrent_users(
                    product_id=product_id,
                    initial_stock=initial_stock,
                    per_user_qty=per_user_qty,
                    users=users,
                    place_after_add=True,
                )
                print("\nConcurrent simulation results (add):")
                for uid, r in results["add_results"].items():
                    print(f"- USER_{uid}: {r}")
                print("\nConcurrent simulation results (place):")
                for uid, r in results["place_results"].items():
                    print(f"- USER_{uid}: {r}")

            elif choice == "13":
                logs = engine.view_logs()
                if not logs:
                    print("No logs yet.")
                else:
                    print("\nLogs:")
                    for line in logs[-200:]:
                        print(line)

            elif choice == "14":
                enabled = _read_choice("Enable failure mode? (Y/N): ", {"Y", "N"}) == "Y"
                if enabled:
                    fail_order_creation_prob = float(input("Fail order creation probability (0-1, default 0.2): ").strip() or "0.2")
                    fail_payment_prob = float(input("Fail payment probability (0-1, default 0.3): ").strip() or "0.3")
                    fail_inventory_update_prob = float(input("Fail inventory update probability (0-1, default 0.2): ").strip() or "0.2")
                    ttl_in = input("Set reservation TTL seconds for testing expiry (blank keeps current): ").strip()
                    ttl = int(ttl_in) if ttl_in else None
                    engine.trigger_failure_mode(
                        enabled=True,
                        fail_order_creation_prob=fail_order_creation_prob,
                        fail_payment_prob=fail_payment_prob,
                        fail_inventory_update_prob=fail_inventory_update_prob,
                        reservation_ttl_seconds=ttl,
                    )
                    print("Failure mode enabled.")
                else:
                    engine.trigger_failure_mode(enabled=False)
                    print("Failure mode disabled.")

            else:
                print("Invalid menu option.")

        except Exception as e:
            print(f"Error: {e}")


if __name__ == "__main__":
    raise SystemExit(main())

