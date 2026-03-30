# Ecommerce Order Engine Hackathon (CLI)

## Project Overview
This is a menu-driven **CLI** backend simulation for a distributed e-commerce order system. It focuses on correctness under concurrency by simulating **inventory reservations**, **atomic order placement**, **payment/inventory failures**, **idempotency**, **event ordering**, and **audit logging**.

## Features Implemented
1. **Product Management**: add products with unique IDs, view products, and update stock.
2. **Inventory Rules**: stock cannot go negative; prevents overselling via real-time reservations.
3. **Multi-user Cart System**: each user has a separate cart.
4. **Real-Time Stock Reservation**: when items are added to cart, stock is reserved; removing releases it.
5. **Reservation Expiry**: reserved stock automatically expires after a TTL and is released back to inventory.
6. **Concurrency Simulation**: spawns multiple users concurrently to demonstrate overselling prevention.
7. **Coupon & Discount Engine**:
   - Order total > 1000 => 10% off
   - Quantity > 3 for a product line => extra 5% off on that line
   - Coupons: `SAVE10` (10% off), `FLAT200` (flat ₹200 off)
8. **Order Placement Engine**:
   - Validate cart & reservations
   - Lock required product inventories
   - Create order, run payment simulation, then commit inventory
   - Transaction rollback on failures
9. **Payment Simulation**: random success/failure, with optional failure injection mode.
10. **Order State Machine**: valid transitions enforced; invalid transitions are blocked.
11. **Order Management**: view all orders, filter by status, and search by order id.
12. **Order Cancellation Engine**: cancels non-final orders and restores stock (edge case enforced).
13. **Return & Partial Refunds**: supports partial returns and updates order totals/refunds.
14. **Event-Driven System**: processes a simple event queue in order; failures stop further events.
15. **Audit Logging (Immutable)**: keeps an append-only log of system actions and outcomes.
16. **Fraud Detection**: flags users for burst activity or high-value orders (used to influence payment failure).
17. **Idempotency Handling**: repeated `Place Order` with the same cart snapshot returns the same order id.
18. **Failure Injection Mode**: can inject failures for order creation, payment, and inventory update.
19. **Microservice Simulation**: thin service-layer classes (Product/Cart/Order/Payment/Discount) delegate to the engine.

## Design Approach
- **Locks**: per-product locks prevent race conditions during reservation and order commit.
- **Reservation Model**: inventory uses `available_stock` + per-user reservations. Cart quantities are kept in sync with reservations.
- **Transaction/Rollback**: order placement is treated as an atomic attempt; if any step fails, stock is restored and cart is cleared.
- **State Machine**: `CREATED -> PENDING_PAYMENT -> PAID -> SHIPPED -> DELIVERED` plus terminal `FAILED/CANCELLED` states.
- **Event Queue**: order placement simulates an ordered sequence of events and stops processing on failure.

## Assumptions
- Pricing uses `Decimal` with 2-decimal currency rounding.
- Shipping and delivery are simulated as instant state transitions after successful payment and inventory commit.
- Refunds for returns are computed proportionally based on the current paid ratio.
- This is a single-process simulation; "distributed" behavior is modeled through concurrency and locking.

## How to Run
1. Ensure Python 3.12+ is installed.
2. From the project folder, run:
   - `python main.py`
3. Use the CLI menu to add products, manipulate carts, place/cancel orders, and run concurrency tests.

## Project Structure
- `main.py`: CLI menu entrypoint.
- `services/`: microservice-style wrappers (`product_service.py`, `cart_service.py`, `order_service.py`, `payment_service.py`, `event_service.py`).
- `models/`: model/type wrappers.
- `utils/`: utilities wrappers (logger, idempotency, lock manager placeholder).
- `data/`: storage wrapper placeholder (in-memory).

## Notes for Submission
- Upload `main.py`, `order_engine.py`, the `services/`, `models/`, `utils/`, `data/` folders, and this `README.md` to your GitHub repository.

