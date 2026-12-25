"""Invoices, payments, receipts, reminders and email, end to end with the practice books."""

from datetime import date, timedelta

import pytest

from app import clock, db
from app.actors import NotAllowed, Problem
from app.integrations.books import BooksBusy, BooksError
from app.integrations.mail import MailBusy, MailUnsure
from app.services import autopilot, invoices, mailer, orders, papers, payments, reports, rules


def one(world, sql, *args):
    return db.one(world.conn, sql, *args)


def daily(world):
    autopilot.daily(world.conn, world.tools)
    world.work()


def test_from_order_to_receipt(world):
    order_id = world.order()
    world.work()
    bill = world.invoice(order_id)
    assert (bill["status"], bill["total_cents"], bill["due_on"]) == ("open", 8200, "2027-03-15")
    invoice_mail = world.mail.sent[-1]
    assert invoice_mail.to == ["robin@marigold.example"]
    assert invoice_mail.attachments[0].content.startswith(b"%PDF")
    assert bill["pay_link"] in invoice_mail.html
    world.books.pay(bill["books_id"], 8200, "Card", clock.today())
    world.sync()
    assert world.invoice(order_id)["status"] == "paid"
    assert "eceipt" in world.mail.sent[-1].subject
    count = len(world.mail.sent)
    world.sync()
    world.sync()
    assert len(world.mail.sent) == count


def test_a_retry_never_makes_a_second_invoice(world):
    order_id = world.order()
    make = world.books.create_invoice

    def made_but_no_answer(bill):
        make(bill)
        raise BooksBusy("No answer")

    world.books.create_invoice = made_but_no_answer
    world.work()
    assert world.invoice(order_id)["status"] == "queued"
    world.books.create_invoice = make
    world.clock.forward(minutes=5)
    world.work()
    assert world.invoice(order_id)["status"] == "open"
    assert len(world.books._data["invoices"]) == 1
    assert len(world.mail.sent) == 1


def test_a_refusal_is_shown_and_can_be_retried(world):
    world.order()
    make = world.books.create_invoice

    def refuse(bill):
        raise BooksError("No product has that code")

    world.books.create_invoice = refuse
    world.work()
    needs = reports.needs_you(world.conn, world.owner)
    assert [need.detail for need in needs] == ["No product has that code"]
    world.books.create_invoice = make
    from app.services import jobs

    jobs.retry(world.conn, jobs.troubled(world.conn)[0]["id"])
    world.work()
    assert not reports.needs_you(world.conn, world.owner)


def test_a_wrong_total_in_the_books_is_not_emailed(world):
    make = world.books.create_invoice

    def rounding(bill):
        from dataclasses import replace

        return replace(make(bill), total_cents=8300)

    world.books.create_invoice = rounding
    order_id = world.order()
    world.work()
    assert "$83.00" in world.invoice(order_id)["problem"]
    assert not world.mail.sent


def test_no_pay_link_waits_for_the_owner(world):
    link = world.books.pay_link
    world.books.pay_link = lambda books_id: ""
    order_id = world.order()
    world.work()
    bill = world.invoice(order_id)
    assert bill["problem"] and not world.mail.sent
    invoices.look_again(world.conn, world.owner, bill["id"])
    world.work()
    assert world.invoice(order_id)["problem"] and not world.mail.sent
    invoices.send_without_link(world.conn, world.owner, bill["id"])
    world.work()
    assert len(world.mail.sent) == 1
    assert link(bill["books_id"]) not in world.mail.sent[0].html


def test_two_part_payments_get_two_receipts(world):
    bill = world.billed()
    for cents in (3000, 5200):
        world.books.pay(bill["books_id"], cents, "Card", clock.today())
        world.sync()
    rows = db.rows(world.conn, "SELECT cents, balance_after FROM payments ORDER BY id")
    assert [tuple(row) for row in rows] == [(3000, 5200), (5200, 0)]
    assert sum("eceipt" in subject for subject in world.mail.subjects()) == 2


def record(world, bill, cents, key="k" * 20, method="Check", paid_on=date(2027, 3, 1), who=None):
    payments.record(world.conn, who or world.owner, bill["id"], cents, method, "1234", paid_on, key)


def test_recording_a_check(world):
    bill = world.billed()
    record(world, bill, 8200)
    record(world, bill, 8200)  # the same form, sent twice
    world.work()
    world.sync()
    assert world.invoice(bill["order_id"])["status"] == "paid"
    assert db.value(world.conn, "SELECT COUNT(*) FROM payments") == 1
    assert len(world.books._data["invoices"][bill["books_id"]]["payments"]) == 1
    assert sum("eceipt" in subject for subject in world.mail.subjects()) == 1


def test_checks_are_checked(world):
    bill = world.billed()
    for bad in ({"cents": 0}, {"cents": 8201}, {"cents": 1, "method": "Card"},
                {"cents": 1, "paid_on": date(2027, 3, 2)}):  # fmt: skip
        with pytest.raises(Problem):
            record(world, bill, **bad)
    record(world, bill, 8000)
    with pytest.raises(Problem, match=r"\$2\.00"):
        record(world, bill, 300, key="z" * 20)
    for who in (world.staff, world.operator):
        with pytest.raises(NotAllowed):
            record(world, bill, 100, key="y" * 20, who=who)


def test_a_bounced_payment_reopens_the_invoice(world):
    bill = world.billed()
    paid = world.books.pay(bill["books_id"], 8200, "Bank transfer", clock.today())
    world.sync()
    world.books.reverse(bill["books_id"], paid)
    world.sync()
    now = world.invoice(bill["order_id"])
    assert (now["status"], now["balance_cents"], now["paid_at"]) == ("open", 8200, None)
    assert "taken back" in now["problem"]


def test_canceling_voids_the_invoice(world):
    bill = world.billed()
    orders.cancel(world.conn, world.owner, bill["order_id"])
    world.work()
    assert world.invoice(bill["order_id"])["status"] == "void"
    assert world.books._data["invoices"][bill["books_id"]]["void"]


def test_canceling_before_the_books_have_it(world):
    order_id = world.order()
    orders.cancel(world.conn, world.owner, order_id)
    world.work()
    assert not world.books._data["invoices"] and not world.mail.sent


def test_money_received_blocks_canceling(world):
    bill = world.billed()
    record(world, bill, 100)
    with pytest.raises(Problem, match="Money"):
        orders.cancel(world.conn, world.owner, bill["order_id"])
    assert orders.get(world.conn, world.owner, bill["order_id"])["status"] == "approved"


def test_a_void_made_in_quickbooks_is_noticed(world):
    bill = world.billed()
    world.books.void_invoice(bill["books_id"], "x")
    world.sync()
    assert world.invoice(bill["order_id"])["status"] == "void"


def test_reminders_go_out_once_then_ask(world):
    bill = world.billed("Poppy Lane Deli")
    world.clock.forward(days=14 + 6)
    daily(world)
    assert not any("eminder" in subject for subject in world.mail.subjects())
    world.clock.forward(days=1)
    daily(world)
    daily(world)
    assert sum("eminder" in subject for subject in world.mail.subjects()) == 1
    world.clock.forward(days=7)
    daily(world)
    held = one(world, "SELECT * FROM emails WHERE state = 'held'")
    assert (held["kind"], held["invoice_id"]) == ("reminder2", bill["id"])
    assert sum("eminder" in subject for subject in world.mail.subjects()) == 1


def test_a_paid_invoice_is_never_chased(world):
    bill = world.billed("Poppy Lane Deli")
    world.clock.forward(days=21)
    autopilot.daily(world.conn, world.tools)  # the reminder is queued, and then the money lands
    world.books.pay(bill["books_id"], bill["total_cents"], "Card", clock.today())
    world.work()
    assert not any("eminder" in subject for subject in world.mail.subjects())


def test_both_reminders_never_go_together(world):
    world.billed("Poppy Lane Deli")
    world.clock.forward(days=60)
    daily(world)
    kinds = [row["kind"] for row in db.rows(world.conn, "SELECT kind FROM emails")]
    assert "reminder1" in kinds and "reminder2" not in kinds


def test_statements_and_certificates(world):
    rules.save(world.conn, world.owner, {"auto_statement": "auto"})
    world.billed("Poppy Lane Deli")
    daily(world)
    daily(world)
    assert db.value(world.conn, "SELECT COUNT(*) FROM emails WHERE kind = 'statement'") == 1
    world.clock.now = world.clock.now.replace(year=2028, month=1, day=5)
    daily(world)
    assert db.value(world.conn, "SELECT COUNT(*) FROM emails WHERE kind = 'certificate'") == 5


def test_turned_off_means_off(world):
    rules.save(
        world.conn, world.owner,
        {f"auto_{step}": "off" for step in rules.AUTOPILOT if step != "approve"},
    )  # fmt: skip
    bill = world.billed("Poppy Lane Deli")
    world.clock.forward(days=60)
    daily(world)
    world.books.pay(bill["books_id"], bill["total_cents"], "Card", clock.today())
    world.sync()
    autopilot.delivered(world.conn, bill["order_id"])
    assert not world.mail.sent and not db.rows(world.conn, "SELECT 1 FROM emails")


def test_ask_first_holds_everything(world):
    rules.save(world.conn, world.owner, {"auto_invoice": "ask"})
    world.billed()
    assert not world.mail.sent
    email = one(world, "SELECT * FROM emails")
    for who in (world.staff, world.operator):
        with pytest.raises(NotAllowed):
            mailer.release(world.conn, who, email["id"])
    mailer.release(world.conn, world.owner, email["id"])
    world.work()
    assert len(world.mail.sent) == 1


def test_mail_that_could_not_be_sent_tries_again(world):
    world.mail.error = MailBusy("Down")
    world.billed()
    world.mail.error = None
    world.clock.forward(minutes=5)
    world.work()
    assert len(world.mail.sent) == 1


def test_mail_that_may_have_been_sent_waits_for_a_person(world):
    world.mail.error = MailUnsure("No answer.")
    world.billed()
    world.mail.error = None
    world.clock.forward(days=1)
    world.work()
    assert not world.mail.sent
    assert "Sent mail" in one(world, "SELECT * FROM emails")["error"]


def test_a_crash_while_sending_is_not_repeated(world):
    world.billed()
    email = one(world, "SELECT * FROM emails")
    db.update(world.conn, "emails", email["id"], state="sending")
    db.update(world.conn, "jobs", one(world, "SELECT id FROM jobs WHERE kind = 'send_email'")["id"],
              state="running", run_after=clock.stamp(-timedelta(minutes=1)))  # fmt: skip
    world.work()
    assert len(world.mail.sent) == 1
    assert one(world, "SELECT * FROM emails")["state"] == "failed"


def test_morning_summary_once_a_day(world):
    daily(world)
    daily(world)
    assert db.value(world.conn, "SELECT COUNT(*) FROM emails WHERE kind = 'summary'") == 1
    assert world.mail.sent[0].to == ["owner@wildflower.example"]


def test_pdfs_handle_any_name(world):
    world.conn.execute("UPDATE companies SET name = 'Zoë’s “Café” – 東京' WHERE id = 1")
    order_id = world.order("Zoë’s “Café” – 東京")
    world.work()
    assert papers.invoice_pdf(world.conn, world.invoice(order_id)["id"]).startswith(b"%PDF")


def test_owed_and_sales_add_up(world):
    world.billed("Marigold Market")
    world.billed("Bluebell Café")
    world.clock.forward(days=16)
    owed = reports.owed(world.conn, world.owner)
    assert owed == {"total": 16000, "fine": 0, "late": 8200, "very_late": 7800}
    assert reports.sales_by_month(world.conn, world.owner)[-1] == ("2027-03", 16000)
    with pytest.raises(NotAllowed):
        reports.owed(world.conn, world.staff)
