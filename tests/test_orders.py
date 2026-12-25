"""Prices, order rules, approvals and seasonal batches."""

import sqlite3
from datetime import date

import pytest

from app import db
from app.actors import Actor, NotAllowed, NotFound, Problem
from app.services import catalog, orders, reports, rules, stores


def total(world, order_id):
    return orders.total(world.conn, orders.get(world.conn, world.owner, order_id))


def status(world, order_id):
    return orders.get(world.conn, world.owner, order_id)["status"]


def test_each_store_gets_its_own_price(world):
    assert total(world, world.order("Marigold Market")) == 2 * 4100
    assert total(world, world.order("Foxglove Hotel")) == 2 * 3900
    size = db.value(world.conn, "SELECT id FROM sizes WHERE code = 'SMALL'")
    stores.set_own_price(world.conn, world.owner, world.id("Marigold Market"), size, "own", 3550)
    assert total(world, world.order("Marigold Market")) == 2 * 3550
    assert total(world, world.order("Poppy Lane Deli")) == 2 * 4100


def test_a_price_change_leaves_placed_orders_alone(world):
    order_id = world.order()
    size = db.value(world.conn, "SELECT id FROM sizes WHERE code = 'SMALL'")
    catalog.set_list_price(world.conn, world.owner, 1, size, 9900)
    assert total(world, order_id) == 8200
    assert total(world, world.order()) == 19800


def test_sizes_not_on_the_list_cannot_be_ordered(world):
    with pytest.raises(Problem, match="Not available"):
        world.order("Marigold Market", {"MAPLE-BULK": 2})
    assert world.order("Foxglove Hotel", {"MAPLE-BULK": 2})


def test_hidden_sizes_and_flavors(world):
    size = db.value(world.conn, "SELECT id FROM sizes WHERE code = 'SMALL'")
    stores.set_own_price(world.conn, world.owner, world.id("Marigold Market"), size, "hidden", None)
    with pytest.raises(Problem, match="Not available"):
        world.order()
    maple = db.value(world.conn, "SELECT id FROM flavors WHERE code = 'MAPLE'")
    catalog.switch_flavor(world.conn, world.owner, maple, False)
    with pytest.raises(Problem, match="Maple Crunch"):
        world.order("Poppy Lane Deli")


@pytest.mark.parametrize("cart", [{"MAPLE-SMALL": 1}, {"MAPLE-SMALL": -3}, {"MAPLE-SMALL": 501}])
def test_order_sizes_are_checked(world, cart):
    with pytest.raises(Problem):
        world.order(cart=cart)


def test_the_office_may_go_under_the_minimum(world):
    assert world.order(cart={"MAPLE-SMALL": 1}, actor=world.staff)


def test_sending_a_form_twice_makes_one_order(world):
    request = world.request()
    first = orders.place(world.conn, world.buyer(), request)
    assert orders.place(world.conn, world.buyer(), request) == first
    assert db.value(world.conn, "SELECT COUNT(*) FROM orders") == 1


def test_someone_elses_form_key_reveals_nothing(world):
    request = world.request()
    orders.place(world.conn, world.buyer(), request)
    theirs = world.request("Poppy Lane Deli", submit_key=request.submit_key)
    with pytest.raises(NotFound):
        orders.place(world.conn, world.buyer("Poppy Lane Deli"), theirs)


def test_a_store_cannot_use_another_stores_location_or_account(world):
    other = stores.locations(world.conn, world.owner, world.id("Poppy Lane Deli"))[0]["id"]
    with pytest.raises(Problem, match="locations"):
        world.order(location_id=other)
    with pytest.raises(NotFound):
        world.order("Poppy Lane Deli", actor=world.buyer("Marigold Market"))


def test_a_store_cannot_set_shipping(world):
    with pytest.raises(Problem, match="office"):
        world.order(shipping_cents=1)


def test_paused_stores_cannot_order(world):
    stores.change(world.conn, world.owner, world.id("Marigold Market"), active=0)
    with pytest.raises(Problem, match="paused"):
        world.order()


def test_trusted_stores_under_their_limit_are_approved(world):
    assert status(world, world.order("Marigold Market")) == "approved"
    assert status(world, world.order("Marigold Market", {"MAPLE-SMALL": 8})) == "submitted"
    assert status(world, world.order("Poppy Lane Deli")) == "submitted"


def test_why_an_order_waits(world):
    def reason(order_id):
        return orders.get(world.conn, world.owner, order_id)["wait_reason"]

    assert "trusted" in reason(world.order("Poppy Lane Deli"))
    assert "limit" in reason(world.order("Marigold Market", {"MAPLE-SMALL": 8}))
    assert "Shipping" in reason(world.order("Sunflower Pantry"))
    rules.save(world.conn, world.owner, {"auto_approve": "ask"})
    assert "Every order" in reason(world.order("Marigold Market"))


def test_long_overdue_stores_wait(world):
    world.order("Marigold Market")
    world.work()
    world.clock.forward(days=45)
    late = world.order("Marigold Market", deliver_on=date(2027, 4, 16))
    assert "overdue" in orders.get(world.conn, world.owner, late)["wait_reason"]


@pytest.mark.parametrize("kind", ["staff", "operator", "store", "assistant"])
def test_only_the_owner_approves(world, kind):
    order_id = world.order("Poppy Lane Deli")
    actor = Actor(kind, "Someone", 9, world.id("Poppy Lane Deli") if kind == "store" else None)
    order = orders.get(world.conn, world.owner, order_id)
    with pytest.raises(NotAllowed):
        orders.approve(world.conn, actor, order_id, orders.content_hash(world.conn, order))
    assert status(world, order_id) == "submitted"
    assert db.value(world.conn, "SELECT COUNT(*) FROM invoices") == 0


def test_approval_covers_only_what_was_seen(world):
    order_id = world.order("Poppy Lane Deli")
    seen = orders.content_hash(world.conn, orders.get(world.conn, world.owner, order_id))
    changed = world.request("Poppy Lane Deli", {"MAPLE-SMALL": 3})
    orders.edit(world.conn, world.staff, order_id, changed)
    with pytest.raises(Problem, match="changed"):
        orders.approve(world.conn, world.owner, order_id, seen)


def test_approving_twice_makes_one_invoice(world):
    order_id = world.order("Poppy Lane Deli")
    world.approve(order_id)
    world.approve(order_id)
    assert db.value(world.conn, "SELECT COUNT(*) FROM invoices") == 1
    with pytest.raises(sqlite3.IntegrityError):
        db.insert(
            world.conn, "invoices", order_id=order_id, company_id=1, issued_on="x", due_on="x",
            total_cents=1, balance_cents=1, created_at="x",
        )  # fmt: skip


def test_approved_orders_are_locked(world):
    order_id = world.order()
    with pytest.raises(Problem, match="already approved"):
        orders.edit(world.conn, world.owner, order_id, world.request())
    with pytest.raises(Problem, match="call"):
        orders.cancel(world.conn, world.buyer(), order_id)


def test_store_can_cancel_while_it_waits(world):
    order_id = world.order("Poppy Lane Deli")
    with pytest.raises(NotFound):
        orders.cancel(world.conn, world.buyer("Marigold Market"), order_id)
    orders.cancel(world.conn, world.buyer("Poppy Lane Deli"), order_id)
    assert status(world, order_id) == "canceled"


def test_seasonal_flavors_need_a_batch(world):
    with pytest.raises(Problem, match="Harvest Spice"):
        world.order(cart={"SPICE-SMALL": 2})
    batch = world.post_spice()
    order_id = world.order(cart={"SPICE-SMALL": 2})
    assert orders.lines(world.conn, order_id)[0]["batch_id"] == batch
    catalog.close_batch(world.conn, world.owner, batch)
    with pytest.raises(Problem):
        world.order(cart={"SPICE-SMALL": 2})


def test_a_batch_cannot_be_oversold(world):
    world.post_spice(pounds=20)  # four small cases at 5 lb each
    world.order(cart={"SPICE-SMALL": 3})
    with pytest.raises(Problem, match="Only 5 lb"):
        world.order(cart={"SPICE-SMALL": 2})
    world.order(cart={"SPICE-SMALL": 1, "MAPLE-SMALL": 1})
    with pytest.raises(Problem, match="Not available"):
        world.order(cart={"SPICE-SMALL": 1, "MAPLE-SMALL": 1})


def test_a_batch_that_is_not_ready_needs_a_later_delivery(world):
    world.post_spice(ready_on=date(2027, 3, 12))
    with pytest.raises(Problem, match="March 12"):
        world.order(cart={"SPICE-SMALL": 2})
    assert world.order(cart={"SPICE-SMALL": 2}, deliver_on=date(2027, 3, 12))


def test_the_next_batch_takes_over(world):
    first = world.post_spice(pounds=5)
    second = world.post_spice(pounds=50)
    one = world.order(cart={"SPICE-SMALL": 1, "MAPLE-SMALL": 1})
    two = world.order(cart={"SPICE-SMALL": 1, "MAPLE-SMALL": 1})
    batches = [
        db.value(world.conn, "SELECT MAX(batch_id) FROM order_lines WHERE order_id = ?", order)
        for order in (one, two)
    ]
    assert batches == [first, second]


def test_bake_list_counts_pounds(world):
    world.order(cart={"MAPLE-SMALL": 2, "COCOA-LARGE": 1})
    world.order("Poppy Lane Deli", {"MAPLE-SMALL": 3})
    lists = reports.bake(world.conn, date(2027, 3, 5))
    assert dict(lists["approved"]) == {"Maple Crunch": 160, "Cocoa Coconut": 160}
    assert dict(lists["submitted"]) == {"Maple Crunch": 240}


def test_delivering_also_marks_it_packed(world):
    waiting = world.order("Poppy Lane Deli")
    with pytest.raises(Problem, match="approved"):
        orders.mark(world.conn, world.staff, waiting, "packed", True)
    order_id = world.order()
    orders.mark(world.conn, world.staff, order_id, "delivered", True)
    order = orders.get(world.conn, world.owner, order_id)
    assert order["packed_at"] and order["delivered_at"]
    assert reports.progress(order) == [True, True, True, True, False]


def test_quiet_stores_are_noticed(world):
    world.order("Marigold Market", {"MAPLE-SMALL": 2})
    for friday in (date(2027, 3, 19), date(2027, 4, 2)):
        world.clock.forward(days=14)
        world.order("Marigold Market", {"MAPLE-SMALL": 2}, deliver_on=friday)
    assert not reports.quiet_stores(world.conn, world.owner)
    world.clock.forward(days=40)
    quiet = reports.quiet_stores(world.conn, world.owner)
    assert [(q["name"], q["usual_days"], q["since_days"]) for q in quiet] == [
        ("Marigold Market", 14, 40)
    ]
