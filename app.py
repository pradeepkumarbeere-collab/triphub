"""TripHub: unified bus/train/flight/hotel booking (Flask + DynamoDB + SNS)."""
import logging
import os
import re
import secrets
import uuid
from datetime import date, datetime, timezone
from functools import wraps
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError
from flask import (Flask, abort, flash, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import json

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("triphub")

REGION = os.environ.get("AWS_REGION", "ap-south-1")
PREFIX = os.environ.get("TABLE_PREFIX", "tb")
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "")
TZ = os.environ.get("APP_TZ", "Asia/Kolkata")
TYPES = ("bus", "train", "flight", "hotel")
MAX_QTY = 6

USERS_T = f"{PREFIX}_users"
INVENTORY_T = f"{PREFIX}_inventory"
BOOKINGS_T = f"{PREFIX}_bookings"
INV_INDEX = f"{PREFIX}_inventory_type_date"
BOOK_INDEX = f"{PREFIX}_bookings_user"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

app = Flask(__name__)
if not os.environ.get("SECRET_KEY"):
    log.warning("SECRET_KEY not set; using a random key (sessions reset on restart)")
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE") == "1",
)

# Credentials come from the EC2 instance role (IAM); never hard-code keys.
ddb = boto3.resource("dynamodb", region_name=REGION)
ddb_client = ddb.meta.client
sns = boto3.client("sns", region_name=REGION)
users, inventory, bookings = (ddb.Table(n) for n in (USERS_T, INVENTORY_T, BOOKINGS_T))


# ---------- helpers ----------
def today() -> date:
    return datetime.now(ZoneInfo(TZ)).date()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_day(value: str):
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def protect_posts():
    if request.method == "POST":
        sent = request.form.get("csrf", "").encode()
        if not secrets.compare_digest(sent, session.get("csrf", "").encode()):
            abort(400)


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def notify(user_id: str, subject: str, message: str) -> None:
    """Publish an email alert; SNS filter policy routes it to this user only."""
    if not SNS_TOPIC_ARN:
        log.warning("SNS_TOPIC_ARN not set; skipping notification")
        return
    subject = re.sub(r"[^\x20-\x7E]", "", subject)[:100]
    try:
        sns.publish(
            TopicArn=SNS_TOPIC_ARN, Subject=subject, Message=message,
            MessageAttributes={"user_id": {"DataType": "String", "StringValue": user_id}},
        )
    except (ClientError, BotoCoreError):
        log.exception("SNS publish failed")


def subscribe_user(user_id: str, email: str) -> None:
    if not SNS_TOPIC_ARN:
        return
    try:
        sns.subscribe(
            TopicArn=SNS_TOPIC_ARN, Protocol="email", Endpoint=email,
            Attributes={"FilterPolicy": json.dumps({"user_id": [user_id]})},
            ReturnSubscriptionArn=True,
        )
    except (ClientError, BotoCoreError):
        log.exception("SNS subscribe failed")


def search_inventory(types, origin, destination, day):
    results = []
    for t in types:
        flt = Attr("seats_left").gt(0)
        if origin and t != "hotel":
            flt &= Attr("origin_key").eq(origin.lower())
        if destination:
            flt &= Attr("destination_key").eq(destination.lower())
        kwargs = {
            "IndexName": INV_INDEX,
            "KeyConditionExpression": Key("travel_type").eq(t) & Key("travel_date").eq(day),
            "FilterExpression": flt,
        }
        while True:
            resp = inventory.query(**kwargs)
            results.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return sorted(results, key=lambda r: int(r["fare"]))


# ---------- routes ----------
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def search():
    q = {k: request.args.get(k, "").strip()[:60]
         for k in ("travel_type", "origin", "destination", "travel_date")}
    q["travel_date"] = q["travel_date"] or today().isoformat()
    results = None
    if "travel_type" in request.args:
        day = parse_day(q["travel_date"])
        if q["travel_type"] not in TYPES + ("all",):
            flash("Choose a valid travel type.", "error")
        elif day is None or day < today():
            flash("Choose a valid date (today or later).", "error")
        else:
            types = TYPES if q["travel_type"] == "all" else (q["travel_type"],)
            try:
                results = search_inventory(types, q["origin"], q["destination"], day.isoformat())
            except (ClientError, BotoCoreError):
                log.exception("search failed")
                flash("Search is unavailable right now. Please try again.", "error")
    return render_template("search.html", q=q, results=results, today=today().isoformat())


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:80]
        email = request.form.get("email", "").strip().lower()[:254]
        password = request.form.get("password", "")
        if not name or not EMAIL_RE.match(email) or len(password) < 8:
            flash("Enter your name, a valid email and a password of 8+ characters.", "error")
            return render_template("auth.html", mode="register"), 400
        user_id = uuid.uuid4().hex
        try:
            users.put_item(
                Item={"email": email, "user_id": user_id, "name": name,
                      "password_hash": generate_password_hash(password), "created_at": now_iso()},
                ConditionExpression="attribute_not_exists(#e)",
                ExpressionAttributeNames={"#e": "email"},
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                flash("An account with that email already exists.", "error")
                return render_template("auth.html", mode="register"), 409
            log.exception("register failed")
            flash("Could not create the account. Please try again.", "error")
            return render_template("auth.html", mode="register"), 500
        subscribe_user(user_id, email)
        session.clear()
        session.update(user_id=user_id, email=email, name=name)
        flash("Welcome! Check your inbox and confirm the SNS email subscription to receive booking alerts.", "ok")
        return redirect(url_for("search"))
    return render_template("auth.html", mode="register")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = None
        if email:
            try:
                user = users.get_item(Key={"email": email}).get("Item")
            except (ClientError, BotoCoreError):
                log.exception("login lookup failed")
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session.update(user_id=user["user_id"], email=email, name=user["name"])
            return redirect(url_for("search"))
        flash("Invalid email or password.", "error")
        return render_template("auth.html", mode="login"), 401
    return render_template("auth.html", mode="login")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("search"))


@app.post("/book")
@login_required
def book():
    item_id = request.form.get("item_id", "")
    try:
        qty = int(request.form.get("quantity", "1"))
    except ValueError:
        qty = 0
    if not 1 <= qty <= MAX_QTY:
        flash(f"Quantity must be between 1 and {MAX_QTY}.", "error")
        return redirect(url_for("search"))
    item = inventory.get_item(Key={"item_id": item_id}).get("Item")
    if not item or item["travel_date"] < today().isoformat():
        flash("That option is no longer available.", "error")
        return redirect(url_for("search"))
    booking = {
        "booking_id": uuid.uuid4().hex[:12].upper(), "user_id": session["user_id"],
        "item_id": item_id, "travel_type": item["travel_type"], "title": item["title"],
        "origin": item["origin"], "destination": item["destination"],
        "travel_date": item["travel_date"], "quantity": qty,
        "total_amount": int(item["fare"]) * qty,
        "booking_status": "CONFIRMED", "created_at": now_iso(),
    }
    try:
        ddb_client.transact_write_items(TransactItems=[
            {"Update": {
                "TableName": INVENTORY_T, "Key": {"item_id": item_id},
                "UpdateExpression": "SET #s = #s - :n",
                "ConditionExpression": "attribute_exists(item_id) AND #s >= :n",
                "ExpressionAttributeNames": {"#s": "seats_left"},
                "ExpressionAttributeValues": {":n": qty}}},
            {"Put": {
                "TableName": BOOKINGS_T, "Item": booking,
                "ConditionExpression": "attribute_not_exists(booking_id)"}},
        ])
    except ClientError as e:
        if e.response["Error"]["Code"] == "TransactionCanceledException":
            flash("Not enough availability left for that option.", "error")
        else:
            log.exception("booking failed")
            flash("Booking failed. Please try again.", "error")
        return redirect(url_for("search"))
    route = f"{booking['origin']} -> {booking['destination']}" if booking["origin"] else booking["destination"]
    notify(session["user_id"], f"Booking confirmed: {booking['booking_id']}",
           f"Your {booking['travel_type']} booking is confirmed.\n\nBooking ID: {booking['booking_id']}\n"
           f"{booking['title']}\n{route}\nDate: {booking['travel_date']}\n"
           f"Quantity: {qty}\nTotal: INR {booking['total_amount']}")
    flash(f"Booking {booking['booking_id']} confirmed.", "ok")
    return redirect(url_for("my_bookings"))


@app.get("/bookings")
@login_required
def my_bookings():
    kwargs = {"IndexName": BOOK_INDEX, "KeyConditionExpression": Key("user_id").eq(session["user_id"]),
              "ScanIndexForward": False}
    items = []
    while True:
        resp = bookings.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return render_template("bookings.html", items=items, today=today().isoformat())


@app.post("/cancel/<booking_id>")
@login_required
def cancel(booking_id):
    b = bookings.get_item(Key={"booking_id": booking_id}).get("Item")
    if not b or b["user_id"] != session["user_id"]:
        abort(404)
    if b["booking_status"] != "CONFIRMED" or b["travel_date"] < today().isoformat():
        flash("This booking can no longer be cancelled.", "error")
        return redirect(url_for("my_bookings"))
    try:
        ddb_client.transact_write_items(TransactItems=[
            {"Update": {
                "TableName": BOOKINGS_T, "Key": {"booking_id": booking_id},
                "UpdateExpression": "SET #b = :c, cancelled_at = :t",
                "ConditionExpression": "#b = :ok AND user_id = :u",
                "ExpressionAttributeNames": {"#b": "booking_status"},
                "ExpressionAttributeValues": {":c": "CANCELLED", ":ok": "CONFIRMED",
                                              ":t": now_iso(), ":u": session["user_id"]}}},
            {"Update": {
                "TableName": INVENTORY_T, "Key": {"item_id": b["item_id"]},
                "UpdateExpression": "ADD seats_left :n",
                "ConditionExpression": "attribute_exists(item_id)",
                "ExpressionAttributeValues": {":n": int(b["quantity"])}}},
        ])
    except ClientError as e:
        if e.response["Error"]["Code"] != "TransactionCanceledException":
            log.exception("cancel failed")
        flash("Could not cancel this booking. It may already be cancelled.", "error")
        return redirect(url_for("my_bookings"))
    notify(session["user_id"], f"Booking cancelled: {booking_id}",
           f"Your booking {booking_id} ({b['title']}, {b['travel_date']}) has been cancelled.")
    flash(f"Booking {booking_id} cancelled.", "ok")
    return redirect(url_for("my_bookings"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000)
